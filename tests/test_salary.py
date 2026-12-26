from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import gander.salary as salary_mod
from gander.errors import StageFailure
from gander.llm import LLMClient
from gander.market import (
    _is_cz_location,
    _resolve_country,
    country_to_currency,
    currency_to_period,
)
from gander.obs import subscribe
from gander.salary import build_queries, estimate_salary
from gander.schemas import Anchor, Profile, ProfileItem, SalaryEstimate, Source

REPO_ROOT = Path(__file__).resolve().parent.parent
SENIOR_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "cvs" / "08_staff_ml_engineer_dvorak.txt"


@pytest.fixture(autouse=True)
def _stub_openrouter_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests mock `complete_json` but still hit the constructor. Pin the
    # provider so the constructor reads the OpenRouter key (not MINIMAX).
    # Only stub when no real key is set, so live tests keep their credentials.
    monkeypatch.setenv("GANDER_LLM_PROVIDER", "openrouter")
    if not os.environ.get("OPENROUTER_API_KEY"):
        monkeypatch.setenv("OPENROUTER_API_KEY", "test-stub")


def _cz_profile(
    *,
    role: str = "Senior Data Scientist",
    location: str | None = "Prague",
    years: int = 8,
    seniority: str | None = None,
) -> Profile:
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    return Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role=role,
        detected_location=location,
        detected_years_experience=years,
        seniority_band=seniority,
    )


def _patch_ddgs(monkeypatch: pytest.MonkeyPatch, text_mock: MagicMock) -> MagicMock:
    """Replace ``gander.salary.DDGS`` with a context-manager-shaped mock.

    ``text_mock`` becomes the ``.text(query, ...)`` callable, so tests can
    inspect ``call_count`` / ``side_effect`` directly.
    """
    fake_instance = MagicMock()
    fake_instance.__enter__.return_value.text = text_mock
    fake_instance.__exit__.return_value = False
    fake_ctor = MagicMock(return_value=fake_instance)
    monkeypatch.setattr("gander.salary.DDGS", fake_ctor)
    return fake_ctor


@pytest.mark.fast
def test_build_queries_cz_profile_targets_local_boards() -> None:
    profile = _cz_profile()
    queries = build_queries(profile)
    assert len(queries) == 4
    assert all(" OR " not in q for q in queries)
    assert any("site:platy.cz" in q for q in queries)
    assert queries[1] == "Senior Data Scientist salary Czech Republic CZK"
    assert all("site:profesia.cz" not in q for q in queries)


@pytest.mark.fast
def test_build_queries_cz_senior_keeps_eur_cross_check() -> None:
    profile = _cz_profile(years=12)
    queries = build_queries(profile)
    assert len(queries) == 5
    assert any("EUR" in q for q in queries), "senior CZ profile must keep the EUR cross-check query"


@pytest.mark.fast
@pytest.mark.parametrize(
    "country, role, query_role, market",
    [
        ("CZ", "Senior Engineer", "Senior Engineer", "EUR Europe"),
        ("DE", "Staff Engineer", "Staff Engineer", "Germany EUR"),
        ("XX", "Head of Engineering", "Head of Engineering", "USD"),
        ("DE", "Junior Engineer", "Junior Engineer", "Germany EUR"),
        ("CZ", "Engineer", "senior Engineer", "EUR Europe"),
        ("XX", "Designer", "senior Designer", "USD"),
    ],
)
def test_build_queries_adds_senior_only_to_unleveled_titles(
    country: str, role: str, query_role: str, market: str
) -> None:
    profile = _country_profile(country=country, location="", role=role, years=10)
    queries = build_queries(profile, today=date(2026, 5, 25))

    expected_query = f"{query_role} salary {market} 2026"
    assert expected_query in queries
    assert len(queries) == len(set(queries))
    assert f"senior {expected_query}" not in queries


@pytest.mark.fast
def test_build_queries_uses_current_year_for_year_bearing_queries() -> None:
    today = date(2026, 5, 25)
    cz_queries = build_queries(_cz_profile(years=12), today=today)
    de_queries = build_queries(
        _country_profile(country="DE", location="Berlin", years=12),
        today=today,
    )
    mgmt_queries = build_queries(
        _country_profile(
            country="XX",
            location="",
            role="Head of Data",
            years=12,
            seniority="head",
        ).model_copy(update={"canonical_role": "head of data", "is_management": True}),
        today=today,
    )

    joined = " || ".join([*cz_queries, *de_queries, *mgmt_queries])
    assert "2026" in joined
    assert "2025" not in joined


@pytest.mark.fast
def test_build_queries_unknown_geography_uses_broad_usd_not_cz() -> None:
    profile = _cz_profile(location=None).model_copy(update={"detected_country": None})
    queries = build_queries(profile, today=date(2026, 5, 25))
    joined = " || ".join(queries)

    assert _resolve_country(profile) == ("XX", "default")
    assert "USD 2026" in joined
    assert "Praha" not in joined
    assert "CZK" not in joined
    assert "site:platy.cz" not in joined
    assert "site:profesia.cz" not in joined


@pytest.mark.fast
async def test_estimate_salary_marks_unknown_geography_as_market_blind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ddg_results = [
        {"href": "https://example.com/a", "body": "Senior data scientist median pay USD 165k"},
        {"href": "https://example.com/b", "body": "Data science compensation USD"},
    ]
    _patch_ddgs(monkeypatch, MagicMock(return_value=ddg_results))
    estimate = SalaryEstimate(
        low=140_000,
        high=190_000,
        currency="USD",
        period="year",
        sources=[
            Source(
                url="https://example.com/a",  # type: ignore[arg-type]
                snippet="Senior data scientist median pay USD 165k",
                domain="example.com",
            )
        ],
        reasoning="Market-blind USD reference because geography is unknown.",
    )
    captured: dict[str, Any] = {}

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return estimate

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await estimate_salary(
        _cz_profile(location=None).model_copy(update={"detected_country": None})
    )

    assert isinstance(result, SalaryEstimate)
    payload = json.loads(captured["user"])
    assert payload["context"]["country"] is None
    assert "market-blind" in payload["context"]["geography_note"]


@pytest.mark.fast
def test_ddg_text_uses_configured_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    text_mock = MagicMock(return_value=[])
    fake_ctor = _patch_ddgs(monkeypatch, text_mock)
    monkeypatch.setenv("GANDER_SALARY_SEARCH_BACKENDS", " brave, yahoo ")
    monkeypatch.setenv("GANDER_SALARY_SEARCH_TIMEOUT_S", "7")

    assert salary_mod._ddg_text("salary query") == []
    fake_ctor.assert_called_once_with(timeout=7)
    text_mock.assert_called_once_with(
        "salary query",
        max_results=20,
        backend="brave,yahoo",
    )


@pytest.mark.fast
def test_ddg_text_uses_default_backends_when_env_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text_mock = MagicMock(return_value=[])
    _patch_ddgs(monkeypatch, text_mock)
    monkeypatch.setenv("GANDER_SALARY_SEARCH_BACKENDS", " , ")

    assert salary_mod._ddg_text("salary query") == []
    text_mock.assert_called_once_with(
        "salary query",
        max_results=20,
        backend="brave,duckduckgo,yahoo,mojeek",
    )


@pytest.mark.fast
def test_ddg_text_falls_back_to_auto_when_configured_backends_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback_results = [{"href": "https://www.platy.cz/en/salaryinfo", "body": "salary row"}]
    text_mock = MagicMock(side_effect=[RuntimeError("backend outage"), fallback_results])
    _patch_ddgs(monkeypatch, text_mock)
    monkeypatch.setenv("GANDER_SALARY_SEARCH_BACKENDS", "brave,duckduckgo")

    assert salary_mod._ddg_text("salary query") == fallback_results
    assert text_mock.call_args_list[0].kwargs == {
        "max_results": 20,
        "backend": "brave,duckduckgo",
    }
    assert text_mock.call_args_list[1].kwargs == {
        "max_results": 20,
        "backend": "auto",
    }


@pytest.mark.fast
def test_ddg_text_emits_only_exception_type_when_falling_back_to_auto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_ddgs(monkeypatch, MagicMock(side_effect=[RuntimeError("private query"), []]))
    monkeypatch.setenv("GANDER_SALARY_SEARCH_BACKENDS", "brave")

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        assert salary_mod._ddg_text("private query") == []

    assert events == [
        {
            "stage": "salary",
            "run_id": None,
            "event": "ddg_auto_fallback",
            "exc_type": "RuntimeError",
        }
    ]


@pytest.mark.fast
async def test_estimate_salary_returns_stage_failure_when_search_returns_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text_mock = MagicMock(return_value=[])
    _patch_ddgs(monkeypatch, text_mock)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    assert result.user_message == "Insufficient market data for this profile"

    # §4.8: search emits dedup_results=0 and `estimate_salary` catches the
    # RuntimeError raised by `search()` so PRD §4.6 copy is preserved and
    # `stage_boundary` never sees a raw exception. The structured
    # `stage_failure` event carries the reason + exc_type.
    search_evt = next(e for e in events if e["event"] == "salary_search")
    assert search_evt["stage"] == "salary"
    assert search_evt["dedup_results"] == 0
    assert search_evt["search_backends"] == "brave,duckduckgo,yahoo,mojeek"
    assert search_evt["query_max_results"] == 20
    failure_evt = next(e for e in events if e["event"] == "stage_failure")
    assert failure_evt["stage"] == "salary"
    assert failure_evt["reason"] == "search_error"
    assert failure_evt["exc_type"] == "RuntimeError"


@pytest.mark.fast
async def test_estimate_salary_rejects_llm_urls_not_in_search_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # DDG returns two real-looking results.
    ddg_results = [
        {
            "href": "https://www.platy.cz/platy/it/data-scientist",
            "body": "Median data scientist Praha 95 000 Kc/mes.",
        },
        {
            "href": "https://www.profesia.cz/prace/senior-data-scientist",
            "body": "Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
        },
    ]
    text_mock = MagicMock(return_value=ddg_results)
    _patch_ddgs(monkeypatch, text_mock)

    # Build a valid SalaryEstimate whose sources are ALL outside the DDG set.
    hallucinated = SalaryEstimate(
        low=110000,
        high=150000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://example.com/made-up-1",  # type: ignore[arg-type]
                snippet="fabricated",
                domain="example.com",
            ),
            Source(
                url="https://example.org/made-up-2",  # type: ignore[arg-type]
                snippet="also fabricated",
                domain="example.org",
            ),
        ],
        reasoning="model invented these urls",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return hallucinated

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    assert result.user_message == "Insufficient market data for this profile"

    failure_evt = next(e for e in events if e["event"] == "stage_failure")
    assert failure_evt["stage"] == "salary"
    assert failure_evt["reason"] == "no_verifiable_sources"
    assert failure_evt["returned"] == 2


@pytest.mark.fast
async def test_estimate_salary_retries_each_query_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Per-query resilience contract: one flaky query no longer aborts the whole
    # loop. Tenacity retries are intentionally gone so DDG threads do not keep
    # sleeping behind the total timeout; each query gets configured backends and
    # the local `auto` backend fallback once.
    text_mock = MagicMock(side_effect=RuntimeError("ddg rate limit"))
    _patch_ddgs(monkeypatch, text_mock)

    profile = _cz_profile(years=5)  # <10y so build_queries returns base CZ queries.
    queries = build_queries(profile)
    assert len(queries) == 4

    result = await estimate_salary(profile)

    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    # Every built query is attempted. Each one tries configured backends, then
    # the `auto` fallback.
    assert text_mock.call_count == 2 * len(queries)


@pytest.mark.fast
async def test_estimate_salary_survives_single_query_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One bad query (e.g. site:a OR site:b shape that DDG sporadically rejects)
    # must NOT nuke the whole search when other queries return sources. The
    # stage proceeds with the survivors.
    good_results = [
        {
            "href": "https://www.platy.cz/platy/it/data-scientist",
            "body": "Median data scientist Praha 95 000 Kc/mes.",
        },
        {
            "href": "https://www.profesia.cz/prace/senior-data-scientist",
            "body": "Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
        },
    ]
    queries = build_queries(_cz_profile())
    bad_query = queries[0]

    def fake_ddg_text(query: str, _timeout_s: float | None = None) -> list[dict[str, Any]]:
        if query == bad_query:
            raise RuntimeError("ddg rejects site: OR site: shape")
        return good_results

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    # Mock the LLM step so the test stays hermetic.
    salary = SalaryEstimate(
        low=110000,
        high=150000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://www.platy.cz/platy/it/data-scientist",  # type: ignore[arg-type]
                snippet="Median data scientist Praha 95 000 Kc/mes.",
                domain="www.platy.cz",
            ),
            Source(
                url="https://www.profesia.cz/prace/senior-data-scientist",  # type: ignore[arg-type]
                snippet="Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
                domain="www.profesia.cz",
            ),
        ],
        reasoning="based on two cz market snippets",
    )

    captured: dict[str, Any] = {}

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return salary

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    assert isinstance(result, SalaryEstimate), (
        f"expected SalaryEstimate, got {type(result).__name__}: {result}"
    )
    assert result.currency == "CZK"
    assert captured["max_tokens"] == 4096

    # Obs contract: search_event reports the one failed query; the dedicated
    # `query_failures` event carries the type detail.
    search_evt = next(e for e in events if e["event"] == "salary_search")
    assert search_evt["failed_queries"] == 1
    failures_evt = next(e for e in events if e["event"] == "query_failures")
    assert failures_evt["count"] == 1
    assert failures_evt["exc_types"] == ["RuntimeError"]
    assert bad_query not in json.dumps(failures_evt)


@pytest.mark.fast
async def test_estimate_salary_total_search_timeout_returns_stage_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GANDER_SALARY_SEARCH_TOTAL_TIMEOUT_S", "0.01")

    def slow_ddg_text(_query: str, _timeout_s: float | None = None) -> list[dict[str, Any]]:
        time.sleep(0.2)
        return [{"href": "https://example.com/slow", "body": "slow result"}]

    monkeypatch.setattr(salary_mod, "_ddg_text", slow_ddg_text)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    assert result.user_message == "Insufficient market data for this profile"
    search_evt = next(e for e in events if e["event"] == "salary_search")
    assert search_evt["reason"] == "total_timeout"
    assert search_evt["timeout_s"] == 0.1


@pytest.mark.fast
@pytest.mark.parametrize("cancel_search", [False, True])
async def test_search_keeps_completed_queries_and_cancels_pending(
    monkeypatch: pytest.MonkeyPatch, cancel_search: bool
) -> None:
    monkeypatch.setenv("GANDER_SALARY_SEARCH_TOTAL_TIMEOUT_S", "0.1")
    slow_started = asyncio.Event()
    slow_cancelled = asyncio.Event()

    async def fake_to_thread(func: Any, query: str, timeout_s: float) -> list[dict[str, str]]:
        if query == "slow":
            slow_started.set()
            try:
                await asyncio.Future[None]()
            finally:
                slow_cancelled.set()
        return [{"href": f"https://example.com/{query}", "body": "Median salary 95k"}]

    monkeypatch.setattr(salary_mod.asyncio, "to_thread", fake_to_thread)
    task = asyncio.create_task(
        salary_mod.search(["first", "slow", "last"], country="US", currency_hint="USD")
    )
    await slow_started.wait()
    if cancel_search:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        sources = await task
        assert [source.url.path for source in sources] == ["/first", "/last"]
    assert slow_cancelled.is_set()


@pytest.mark.fast
async def test_salary_search_bounds_ddgs_timeout_by_total_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text_mock = MagicMock(
        return_value=[
            {"href": "https://example.com/a", "body": "salary row a"},
            {"href": "https://example.com/b", "body": "salary row b"},
        ]
    )
    fake_ctor = _patch_ddgs(monkeypatch, text_mock)
    monkeypatch.setenv("GANDER_SALARY_SEARCH_TIMEOUT_S", "99")
    monkeypatch.setenv("GANDER_SALARY_SEARCH_TOTAL_TIMEOUT_S", "0.5")

    sources = await salary_mod.search(["salary query"], country="XX", currency_hint="USD")

    assert len(sources) == 2
    timeout = fake_ctor.call_args.kwargs["timeout"]
    assert 0 < timeout <= 0.5


@pytest.mark.fast
async def test_search_runs_queries_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_ddg_text(query: str, _timeout_s: float | None = None) -> list[dict[str, Any]]:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        slug = query.replace(" ", "-")
        return [{"href": f"https://example.com/{slug}", "body": f"{query} salary"}]

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    sources = await salary_mod.search(
        ["data scientist prague", "data engineer prague", "ml engineer prague"],
        country="CZ",
        currency_hint="CZK",
    )

    assert len(sources) == 3
    assert max_active > 1


@pytest.mark.fast
async def test_estimate_salary_caps_inflated_junior_czk_month_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ddg_results = [
        {
            "href": "https://www.platy.cz/platy/ekonomika-finance-ucetnictvi/analytik-dat",
            "body": "Analytik dat salary survey data starts at 65,000 CZK/month.",
        },
        {
            "href": "https://www.profesia.cz/prace/junior-data-analyst",
            "body": "Junior Data Analyst Prague salary entry-level role.",
        },
    ]
    text_mock = MagicMock(return_value=ddg_results)
    _patch_ddgs(monkeypatch, text_mock)

    inflated = SalaryEstimate(
        low=100000,
        high=130000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://www.platy.cz/platy/ekonomika-finance-ucetnictvi/analytik-dat",  # type: ignore[arg-type]
                snippet="Analytik dat salary survey data starts at 65,000 CZK/month.",
                domain="www.platy.cz",
            )
        ],
        reasoning="Weak snippets led to an inflated junior range.",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return inflated

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(
            _cz_profile(role="Junior Data Analyst", years=1, seniority="junior")
        )

    assert isinstance(result, SalaryEstimate)
    assert result.low == 80000
    assert result.high == 90000
    assert "sanity cap" in result.reasoning
    cap_evt = next(e for e in events if e["event"] == "salary_sanity_cap")
    assert cap_evt["original_high"] == 130000
    assert cap_evt["capped_high"] == 90000
    done_evt = next(e for e in events if e["event"] == "done" and e["stage"] == "salary")
    assert isinstance(done_evt["duration_ms"], int)
    assert done_evt["duration_ms"] >= 0
    assert "currency" not in done_evt
    assert done_evt["period"] == "month"


@pytest.mark.fast
@pytest.mark.parametrize(
    "annual_pay, monthly_pay",
    [("900 000 CZK", "100 000 Kč"), ("CZK95,000", "56 000Kč")],
)
async def test_estimate_salary_prioritizes_cz_role_pay_before_trimming(
    monkeypatch: pytest.MonkeyPatch, annual_pay: str, monthly_pay: str
) -> None:
    profesia = {
        "href": "https://www.profesia.cz/engineer",
        "body": f"QA Engineer earns {annual_pay} per year.",
    }
    generic_results = [
        {"href": f"https://example.com/generic-{i}", "body": "Generic salary article"}
        for i in range(8)
    ]
    raw_results = [
        *generic_results,
        {"href": "https://www.platy.cz/categories", "body": "QA Engineer salaries in CZK monthly."},
        {"href": "https://example.com/z", "body": "QA Engineer 95 000 Kc."},
        {"href": "https://example.com/a", "body": "Engineer, engineer: 90k czk monthly."},
        profesia,
        {"href": "https://example.com/top", "body": f"QA ENGINEER earns {monthly_pay} monthly."},
        {
            "href": "https://www.platy.cz/foreign",
            "body": "QA Engineer monthly pay $8k, code xczk, 2 000 Kcal.",
        },
    ]
    _patch_ddgs(monkeypatch, MagicMock(return_value=raw_results))
    estimate = SalaryEstimate.model_validate(
        {
            "low": 70_000,
            "high": 90_000,
            "currency": "CZK",
            "period": "month",
            "sources": [
                {"url": profesia["href"], "snippet": profesia["body"], "domain": "www.profesia.cz"}
            ],
            "reasoning": "Based on the listed salary.",
        }
    )
    complete_json = AsyncMock(return_value=estimate)
    monkeypatch.setattr(LLMClient, "complete_json", complete_json)
    profile = _cz_profile(role="Developer").model_copy(update={"canonical_role": "QA Engineer"})

    assert isinstance(await estimate_salary(profile), SalaryEstimate)

    payload = json.loads(complete_json.call_args.kwargs["user"])
    assert [row["url"] for row in payload["results"]] == [
        "https://example.com/top",
        profesia["href"],
        "https://example.com/z",
        "https://example.com/a",
        "https://www.platy.cz/categories",
        "https://www.platy.cz/foreign",
        generic_results[0]["href"],
        generic_results[1]["href"],
    ]


@pytest.mark.fast
@pytest.mark.parametrize(
    "location, expected_cz",
    [
        ("Prague", True),
        ("Praha 5", True),
        ("Brno", True),
        ("Czech Republic", True),
        ("CZ", True),
        ("Berlin", False),
        ("Aczland", False),  # substring "cz" inside an unrelated city — must NOT match
        ("Czeladz", False),  # Polish city; "cz" is a substring of "czeladz" — must NOT match
        ("Krakow, Poland", False),
        ("New Prague, Minnesota", True),  # "prague" as a standalone word, accepted
    ],
)
def test_is_cz_location_uses_word_boundaries(location: str, expected_cz: bool) -> None:
    assert _is_cz_location(location) is expected_cz


@pytest.mark.fast
def test_is_cz_location_treats_missing_location_as_unknown() -> None:
    assert _is_cz_location(None) is False
    assert _is_cz_location("") is False


@pytest.mark.fast
async def test_estimate_salary_maps_llm_transport_error_to_prd_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Sufficient DDG results so we reach the `complete_json` call.
    ddg_results = [
        {
            "href": "https://www.platy.cz/platy/it/data-scientist",
            "body": "Median data scientist Praha 95 000 Kc/mes.",
        },
        {
            "href": "https://www.profesia.cz/prace/senior-data-scientist",
            "body": "Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
        },
    ]
    text_mock = MagicMock(return_value=ddg_results)
    _patch_ddgs(monkeypatch, text_mock)

    async def raising_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        raise RuntimeError("provider 429 throttled")

    monkeypatch.setattr(LLMClient, "complete_json", raising_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    # PRD §4.6 user copy must survive every transport-error path; stage_boundary
    # must never get to fall back to its `str(exc)` default and leak `provider 429
    # throttled` to the UI.
    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    assert result.user_message == "Insufficient market data for this profile"

    failure_evt = next(e for e in events if e["event"] == "stage_failure")
    assert failure_evt["reason"] == "llm_error"
    assert failure_evt["exc_type"] == "RuntimeError"


@pytest.mark.fast
async def test_estimate_salary_replaces_llm_snippets_with_input_snippets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real-looking DDG results — the test asserts that ONLY the input snippet text
    # survives to the final SalaryEstimate, even if the LLM emits a different
    # snippet body alongside the matching URL. This closes the fabrication channel
    # codex P1 flagged: model keeps a real URL but invents the snippet text.
    real_snippet_a = "Median data scientist Praha 95 000 Kc/mes per platy.cz."
    real_snippet_b = "Senior Data Scientist 110 000 - 150 000 Kc gross monthly."
    ddg_results = [
        {"href": "https://www.platy.cz/platy/it/data-scientist", "body": real_snippet_a},
        {"href": "https://www.profesia.cz/prace/senior-data-scientist", "body": real_snippet_b},
    ]
    text_mock = MagicMock(return_value=ddg_results)
    _patch_ddgs(monkeypatch, text_mock)

    estimate = SalaryEstimate(
        low=110000,
        high=150000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://www.platy.cz/platy/it/data-scientist",  # type: ignore[arg-type]
                snippet="FAKE SNIPPET — model invented this text",
                domain="malicious-impostor.example",
            ),
            Source(
                url="https://www.profesia.cz/prace/senior-data-scientist",  # type: ignore[arg-type]
                snippet="ANOTHER FAKE SNIPPET",
                domain="another-impostor.example",
            ),
        ],
        reasoning="midpoint 130000",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return estimate

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await estimate_salary(_cz_profile())
    assert isinstance(result, SalaryEstimate)

    # URL is the join key; snippet + domain must come from the inputs, not the LLM.
    surviving_snippets = {s.snippet for s in result.sources}
    surviving_domains = {s.domain for s in result.sources}
    assert surviving_snippets == {real_snippet_a, real_snippet_b}
    assert surviving_domains == {"www.platy.cz", "www.profesia.cz"}
    assert "FAKE SNIPPET — model invented this text" not in surviving_snippets
    assert "malicious-impostor.example" not in surviving_domains


@pytest.mark.fast
@pytest.mark.parametrize(
    ("snippet", "low", "high", "accepted"),
    [
        ("€3,500 per month", 80_000, 120_000, True),
        ("PLN 8 500 brutto miesięcznie", 80_000, 120_000, True),
        ("$25 per hour", 80_000, 120_000, True),
        ("£13.50 an hour", 80_000, 120_000, True),
        ("CZK95,000 per month", 80_000, 120_000, True),
        ("$82,000.", 80_000, 120_000, True),
        ("£32,000.", 80_000, 120_000, True),
        ("3.500–4.500 €", 80_000, 120_000, True),
        ("45 000 Kč", 80_000, 120_000, True),
        ("95 000 Kc/mes", 80_000, 120_000, True),
        ("35 000,- Kč", 80_000, 120_000, True),
        ("1.2 mil. Kč", 80_000, 120_000, True),
        ("50-70 tis. Kč", 80_000, 120_000, True),
        ("月給25万円", 80_000, 120_000, True),
        ("$120k - $150k", 80_000, 120_000, True),
        ("90k-110k", 80_000, 120_000, True),
        ("8M-12M JPY", 80_000, 120_000, True),
        ("₡950", 80_000, 120_000, True),
        ("PHP 80 per hour", 80_000, 120_000, True),
        ("Market report without a pay figure", 80_000, 120_000, False),
        ("15,000 jobs available", 80_000, 120_000, False),
        ("12,345 company reviews", 80_000, 120_000, False),
        ("50,000 respondents", 80_000, 120_000, False),
        ("Browse 2m job listings", 80_000, 120_000, False),
        ("Salary guide 2025", 80_000, 120_000, False),
        ("PHP 8 developer", 80_000, 120_000, False),
        ("Median pay 95k", -100, -50, False),
        ("Median pay 95k", 0, 120_000, False),
    ],
)
async def test_estimate_salary_requires_pay_evidence_and_positive_range(
    monkeypatch: pytest.MonkeyPatch, snippet: str, low: int, high: int, accepted: bool
) -> None:
    _patch_ddgs(
        monkeypatch,
        MagicMock(
            return_value=[
                {"href": "https://example.com/cited", "body": snippet},
                {"href": "https://example.org/uncited", "body": "Median pay 95k"},
            ]
        ),
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return SalaryEstimate(
            low=low,
            high=high,
            currency="CZK",
            period="month",
            sources=[
                Source(
                    url="https://example.com/cited",
                    snippet="Model says pay is 95k",
                    domain="example.com",
                )
            ],
            reasoning="estimated range",
        )

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await estimate_salary(_cz_profile())

    if accepted:
        assert isinstance(result, SalaryEstimate)
        assert result.sources[0].snippet == snippet
    else:
        assert isinstance(result, StageFailure)
        assert result.user_message == "Insufficient market data for this profile"


@pytest.mark.fast
async def test_estimate_salary_allows_second_validation_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ddg_results = [
        {
            "href": "https://www.platy.cz/platy/it/data-scientist",
            "body": "Median data scientist Praha 95 000 Kc/mes per platy.cz.",
        },
        {
            "href": "https://www.profesia.cz/prace/senior-data-scientist",
            "body": "Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
        },
    ]
    text_mock = MagicMock(return_value=ddg_results)
    _patch_ddgs(monkeypatch, text_mock)
    seen_max_retries: int | None = None

    estimate = SalaryEstimate(
        low=110000,
        high=150000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://www.profesia.cz/prace/senior-data-scientist",  # type: ignore[arg-type]
                snippet="Senior Data Scientist 110 000 - 150 000 Kc gross monthly.",
                domain="www.profesia.cz",
            ),
        ],
        reasoning="based on one cited salary row",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        nonlocal seen_max_retries
        seen_max_retries = kwargs.get("max_retries")
        return estimate

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await estimate_salary(_cz_profile())

    assert isinstance(result, SalaryEstimate)
    assert seen_max_retries == 2


@pytest.mark.fast
def test_build_queries_drops_non_market_headline() -> None:
    """T27 R4: when normalize rewrites the headline, queries use the canonical role.

    Member-of-Staff style: the verbatim headline must NOT appear; the canonical
    role MUST appear; at least one query carries a management-anchor token.
    """
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    profile = Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="Member of Staff",
        detected_location="Prague",
        detected_years_experience=12,
        canonical_role="head of data science",
        seniority_band="head",
        is_management=True,
    )
    queries = build_queries(profile)
    joined = " || ".join(queries).lower()
    assert "member of staff" not in joined
    assert any("head of data science" in q.lower() for q in queries)
    assert any("manager" in q.lower() for q in queries), (
        "management profile must surface a management-anchor query"
    )


@pytest.mark.fast
def test_build_queries_management_non_cz_uses_eur_token() -> None:
    """T27 fix: management anchor must NOT inject CZK for non-CZ locations.

    A Berlin/Vienna management profile should target EUR sources; hardcoding
    CZK biases DDG toward Czech salary boards and contradicts the non-CZ
    locality queries.
    """
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    profile = Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="Head of Engineering",
        detected_location="Berlin",
        detected_country="DE",
        detected_years_experience=8,
        canonical_role="head of engineering",
        seniority_band="head",
        is_management=True,
    )
    queries = build_queries(profile)
    # P1: no query may inject CZK on a non-CZ location.
    for q in queries:
        assert "CZK" not in q, f"non-CZ profile must never carry CZK token: {q}"
    # The management anchor is the query containing the literal " manager " token
    # injected by the template (`{canonical} manager salary ...`).
    mgmt_anchor = next(q for q in queries if " manager " in q.lower())
    assert "EUR" in mgmt_anchor, f"management anchor must target EUR on non-CZ: {mgmt_anchor}"


@pytest.mark.fast
def test_build_queries_cz_management_senior_keeps_both_signals() -> None:
    """T27 fix: CZ + management + senior must keep BOTH management and senior EUR.

    Previously the queries[:4] cap dropped the senior EUR cross-check when
    management prepended a query: 3 locality + 1 mgmt = 4, then senior appends
    to index 4 and gets sliced off. The cap is now 5 to fit all attached signals.
    """
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    profile = Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="Head of Data",
        detected_location="Prague",
        detected_years_experience=14,
        canonical_role="head of data",
        seniority_band="head",
        is_management=True,
    )
    queries = build_queries(profile)
    assert len(queries) <= 5
    assert any("manager" in q.lower() for q in queries), "management anchor must survive"
    assert any("EUR" in q and "Europe" in q for q in queries), (
        "senior EUR cross-check must survive next to the management anchor"
    )
    assert not any("glassdoor.com" in q.lower() for q in queries), (
        "CZ management+senior should drop lower-priority Glassdoor under the 5-query cap"
    )


@pytest.mark.fast
def test_build_queries_handles_tagline_shape() -> None:
    """T27 R4: tagline-shape headlines (`|`, `@`) are dropped in favor of canonical."""
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    profile = Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="Data Gardener | AI @Stealth",
        detected_location="Prague",
        detected_years_experience=8,
        canonical_role="senior data scientist",
        seniority_band="senior",
        is_management=False,
    )
    queries = build_queries(profile)
    assert any("senior data scientist" in q.lower() for q in queries)
    for q in queries:
        assert "|" not in q
        assert "@" not in q


@pytest.mark.fast
def test_salary_prompt_3shot_present() -> None:
    """T27 R5: salary prompt must carry all three example types (junior / senior / mgmt)."""
    prompt_path = (
        Path(__file__).resolve().parent.parent / "src" / "gander" / "prompts" / "salary.md"
    )
    body = prompt_path.read_text(encoding="utf-8")
    lower = body.lower()
    assert "example 1" in lower and "junior" in lower
    assert "example 2" in lower and "senior" in lower
    assert "example 3" in lower
    assert "is_management" in body
    assert "head" in lower
    assert "carve-out" in lower, "Rule 4 carve-out language must be present"
    assert "anchor" in lower, "seniority anchoring instruction must be present"
    assert "geography_note" in body
    assert "market-blind USD reference" in body


@pytest.mark.fast
def test_salary_prompt_market_neutral_general_rules() -> None:
    """De-Czeching guard: the general rules (everything before the few-shots) must
    carry no absolute CZK constants or CZ board names. CZ may appear only inside
    the few-shot examples (Example 1 is the deliberate CZK/month case)."""
    prompt_path = (
        Path(__file__).resolve().parent.parent / "src" / "gander" / "prompts" / "salary.md"
    )
    body = prompt_path.read_text(encoding="utf-8")
    rules = body.split("## 3-shot examples", 1)[0]
    for banned in ("230000", "230 000", "90000", "platy.cz", "profesia.cz", "CZ data leadership"):
        assert banned not in rules, f"market-specific token leaked into general rules: {banned!r}"
    assert "senior-IC top" in rules, "relative anchoring reference point must be defined"


@pytest.mark.fast
def test_salary_prompt_fewshots_obey_hard_rules() -> None:
    """Every shipped few-shot must model the HARD RULES it teaches: each output
    `sources[i]` cites a verbatim input URL, its snippet is a contiguous substring
    of that input snippet, and `low < high` as integers. Guards against an edited
    example silently demonstrating a rule violation to the model."""
    prompt_path = (
        Path(__file__).resolve().parent.parent / "src" / "gander" / "prompts" / "salary.md"
    )
    body = prompt_path.read_text(encoding="utf-8")
    examples = re.split(r"^### Example", body, flags=re.M)[1:]
    assert len(examples) == 3, "expected exactly three few-shot examples"

    for i, ex in enumerate(examples, start=1):
        blocks = re.findall(r"```(?:json)?\n(.*?)```", ex, flags=re.S)
        results: list[dict[str, Any]] | None = None
        output: dict[str, Any] | None = None
        for block in blocks:
            try:
                parsed = json.loads(block.strip())
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, list):
                results = parsed
            elif isinstance(parsed, dict) and "sources" in parsed:
                output = parsed
        assert results is not None, f"Example {i}: input results block not parseable"
        assert output is not None, f"Example {i}: output block not parseable"

        snippet_by_url = {r["url"]: r["snippet"] for r in results}
        assert isinstance(output["low"], int) and isinstance(output["high"], int)
        assert output["low"] < output["high"], f"Example {i}: low must be < high"
        assert output["sources"], f"Example {i}: sources must be non-empty"
        for src in output["sources"]:
            assert src["url"] in snippet_by_url, f"Example {i}: url not verbatim in results"
            assert src["snippet"] in snippet_by_url[src["url"]], (
                f"Example {i}: snippet is not a contiguous substring of its input"
            )


def _country_profile(
    *,
    country: str,
    location: str,
    role: str = "Senior Data Scientist",
    years: int = 7,
    seniority: str | None = "senior",
) -> Profile:
    item = ProfileItem(text="placeholder", anchor=Anchor(quote="placeholder"))
    return Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role=role,
        detected_location=location,
        detected_country=country,
        detected_years_experience=years,
        seniority_band=seniority,
    )


@pytest.mark.fast
@pytest.mark.parametrize(
    "country, location, currency, country_name",
    [
        ("DE", "Berlin", "EUR", "Germany"),
        ("JP", "Tokyo", "JPY", "Japan"),
        ("US", "San Francisco", "USD", "United States"),
        ("GB", "London", "GBP", "United Kingdom"),
    ],
)
def test_build_queries_non_cz_is_country_aware(
    country: str, location: str, currency: str, country_name: str
) -> None:
    """Non-CZ profiles emit country + local-currency tokens, no `site:` lock."""
    profile = _country_profile(country=country, location=location)
    today = date(2026, 5, 25)
    queries = build_queries(profile, today=today)
    joined = " || ".join(queries)

    assert any(currency in q for q in queries), (
        f"{country} queries must carry the local currency token {currency!r}: {queries!r}"
    )
    assert any(country_name in q for q in queries), (
        f"{country} queries must carry the country name {country_name!r}: {queries!r}"
    )
    # No CZ-only domain locks anywhere outside CZ.
    assert "site:platy.cz" not in joined
    assert "site:profesia.cz" not in joined
    # The pre-T46 hardcoded "site:glassdoor.com OR site:levels.fyi" lock is gone.
    assert "site:glassdoor.com OR site:levels.fyi" not in joined
    # No hardcoded EUR current-year cross-check unless the local currency genuinely IS EUR.
    if currency != "EUR":
        assert f"EUR {today.year}" not in joined, (
            f"{country} must not carry a hardcoded EUR token: {queries!r}"
        )
    # No CZK token outside CZ.
    assert "CZK" not in joined


@pytest.mark.fast
def test_build_queries_cz_unchanged_with_explicit_country() -> None:
    """Explicit detected_country='CZ' produces the same queries as the legacy regex path."""
    profile = _cz_profile()
    explicit = profile.model_copy(update={"detected_country": "CZ"})
    assert build_queries(profile) == build_queries(explicit)


@pytest.mark.fast
def test_country_to_currency_table() -> None:
    assert country_to_currency("CZ") == "CZK"
    assert country_to_currency("DE") == "EUR"
    assert country_to_currency("JP") == "JPY"
    assert country_to_currency("US") == "USD"
    assert country_to_currency("GB") == "GBP"
    assert country_to_currency("CH") == "CHF"
    assert country_to_currency("PL") == "PLN"
    # Unknown ISO codes fall back to USD (live-search-friendly default).
    assert country_to_currency("ZZ") == "USD"
    assert country_to_currency(None) == "USD"
    assert country_to_currency("") == "USD"


@pytest.mark.fast
def test_detected_country_normalizes_case_and_whitespace() -> None:
    item = ProfileItem(text="x", anchor=Anchor(quote="x"))
    base = dict(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="Engineer",
        detected_location="Berlin",
        detected_years_experience=3,
    )
    assert Profile(**base, detected_country="de").detected_country == "DE"
    assert Profile(**base, detected_country=" us ").detected_country == "US"
    # Empty / whitespace-only collapses to None rather than raising.
    assert Profile(**base, detected_country="").detected_country is None
    assert Profile(**base, detected_country="   ").detected_country is None


@pytest.mark.fast
def test_resolve_country_aliases_uk_to_gb() -> None:
    profile = _cz_profile(location="London").model_copy(update={"detected_country": "UK"})
    assert _resolve_country(profile) == ("GB", "cv_explicit")


@pytest.mark.fast
def test_resolve_country_falls_back_when_unsupported() -> None:
    # An ISO-shaped but unsupported code (e.g. Antarctica) must not silently
    # bias the salary stage into a USD default — fall back to location-based
    # resolution so CZ-leaning candidates still go to CZ.
    profile = _cz_profile(location="Prague").model_copy(update={"detected_country": "AQ"})
    assert _resolve_country(profile) == ("CZ", "inferred")
    # Non-CZ location with unsupported country -> XX (downstream USD default).
    profile = _cz_profile(location="Berlin").model_copy(update={"detected_country": "AQ"})
    assert _resolve_country(profile) == ("XX", "default")


@pytest.mark.fast
def test_currency_to_period_table() -> None:
    # Monthly markets: CZK, PLN, HUF, RON, BGN.
    assert currency_to_period("CZK") == "month"
    assert currency_to_period("PLN") == "month"
    assert currency_to_period("HUF") == "month"
    assert currency_to_period("RON") == "month"
    assert currency_to_period("BGN") == "month"
    # Everything else defaults to annual.
    assert currency_to_period("EUR") == "year"
    assert currency_to_period("USD") == "year"
    assert currency_to_period("JPY") == "year"
    assert currency_to_period("GBP") == "year"
    assert currency_to_period("CHF") == "year"


@pytest.mark.fast
async def test_estimate_salary_rejects_malformed_iso_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISO-4217 shape gate: 'EURO' (4 letters) rejected, fail-closed to PRD copy."""
    ddg_results = [
        {"href": "https://example.de/a", "body": "DE DS salary"},
        {"href": "https://example.de/b", "body": "DE DS salary"},
    ]
    _patch_ddgs(monkeypatch, MagicMock(return_value=ddg_results))

    malformed = SalaryEstimate(
        low=60000,
        high=90000,
        currency="EURO",  # 4 letters — fails ISO-4217 shape check
        period="year",
        sources=[
            Source(
                url="https://example.de/a",  # type: ignore[arg-type]
                snippet="DE DS salary",
                domain="example.de",
            )
        ],
        reasoning="malformed currency code",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return malformed

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_country_profile(country="DE", location="Berlin"))

    assert isinstance(result, StageFailure)
    failure_evt = next(e for e in events if e["event"] == "stage_failure")
    assert failure_evt["reason"] == "invalid_currency_shape"
    assert failure_evt["currency_len"] == 4
    assert "EURO" not in json.dumps(failure_evt)


@pytest.mark.fast
async def test_estimate_salary_accepts_jpy_for_japan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """JPY round-trip — the pre-T46 `{CZK,EUR,USD}` whitelist would have rejected this."""
    ddg_results = [
        {"href": "https://doda.jp/career/ds", "body": "Tokyo DS 8M-12M JPY annual"},
        {"href": "https://en.indeed.jp/data-scientist", "body": "Senior DS Tokyo annual"},
    ]
    _patch_ddgs(monkeypatch, MagicMock(return_value=ddg_results))

    estimate = SalaryEstimate(
        low=8_000_000,
        high=12_000_000,
        currency="JPY",
        period="year",
        sources=[
            Source(
                url="https://doda.jp/career/ds",  # type: ignore[arg-type]
                snippet="Tokyo DS 8M-12M JPY annual",
                domain="doda.jp",
            ),
        ],
        reasoning="based on jp board",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return estimate

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await estimate_salary(_country_profile(country="JP", location="Tokyo"))

    assert isinstance(result, SalaryEstimate), result
    assert result.currency == "JPY"
    assert result.period == "year"


@pytest.mark.fast
async def test_estimate_salary_emits_period_mismatch_warning_without_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Period hint disagreement is a soft signal, not a stage failure (T46)."""
    ddg_results = [
        {"href": "https://levels.fyi/x", "body": "SF DS comp 15k-25k USD monthly"},
        {"href": "https://glassdoor.com/y", "body": "SF DS comp"},
    ]
    _patch_ddgs(monkeypatch, MagicMock(return_value=ddg_results))

    # US hint = USD / year. LLM returns USD / month — warn but accept.
    estimate = SalaryEstimate(
        low=15000,
        high=25000,
        currency="USD",
        period="month",
        sources=[
            Source(
                url="https://levels.fyi/x",  # type: ignore[arg-type]
                snippet="SF DS comp 15k-25k USD monthly",
                domain="levels.fyi",
            ),
        ],
        reasoning="snippets quoted monthly",
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Any:
        return estimate

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_country_profile(country="US", location="San Francisco"))

    assert isinstance(result, SalaryEstimate), result
    mismatch = next(e for e in events if e["event"] == "period_mismatch")
    assert "currency" not in mismatch
    assert mismatch["period"] == "month"
    assert mismatch["expected_period"] == "year"
    assert "country" not in mismatch


@pytest.mark.fast
async def test_search_preserves_live_order_outside_cz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-CZ profiles must NOT apply the CZ-curated _SALARY_DOMAIN_PRIORITY (T46)."""
    raw_results = [
        {"href": "https://example.com/result-1", "body": "Generic salary article 1"},
        {"href": "https://example.com/result-2", "body": "Generic salary article 2"},
        # Pre-T46 these would have been re-ranked to the top by _SALARY_DOMAIN_PRIORITY.
        {"href": "https://www.glassdoor.com/Salaries/data-scientist", "body": "Glassdoor DS"},
        {"href": "https://www.levels.fyi/data-scientist", "body": "levels.fyi DS"},
    ]

    def fake_ddg_text(_query: str, _timeout_s: float | None = None) -> list[dict[str, Any]]:
        return raw_results

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    sources = await salary_mod.search(
        ["senior data scientist salary Berlin Germany EUR"],
        country="DE",
        currency_hint="EUR",
    )

    # Live-search order preserved: generic results first as DDG returned them.
    assert sources[0].domain == "example.com"
    # Glassdoor / levels.fyi are NOT promoted to the front for a DE profile.
    assert [s.domain for s in sources[:2]] != ["www.glassdoor.com", "www.levels.fyi"]


@pytest.mark.fast
async def test_salary_search_event_keeps_tld_histogram_without_country(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the aggregate source counts without logging the candidate's country."""
    raw_results = [
        {"href": "https://doda.jp/career/ds", "body": "Tokyo DS"},
        {"href": "https://en.indeed.jp/x", "body": "Tokyo DS"},
        {"href": "https://www.glassdoor.com/x", "body": "Tokyo DS"},
    ]

    def fake_ddg_text(_query: str, _timeout_s: float | None = None) -> list[dict[str, Any]]:
        return raw_results

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        await salary_mod.search(
            [f"senior data scientist Tokyo Japan JPY {salary_mod._salary_query_year()}"],
            country="JP",
            currency_hint="JPY",
        )

    search_evt = next(e for e in events if e["event"] == "salary_search")
    assert "country" not in search_evt
    assert search_evt["currency_hint"] == "JPY"
    assert search_evt["sources_per_tld"] == {".jp": 2, ".com": 1}


@pytest.mark.live
@pytest.mark.slow
@pytest.mark.xdist_group("ddg")
@pytest.mark.skipif(not os.environ.get("OPENROUTER_API_KEY"), reason="needs OPENROUTER_API_KEY")
async def test_senior_fixture_estimate_returns_czk_range() -> None:
    # Ensures the live path actually calls DDG + OpenRouter. Skips elsewhere.
    cv_text = SENIOR_FIXTURE.read_text(encoding="utf-8")
    assert cv_text  # fixture present
    profile = _cz_profile(
        role="Staff Machine Learning Engineer",
        location="Prague",
        years=13,
    )

    result = await estimate_salary(profile)

    assert isinstance(result, SalaryEstimate), (
        f"expected SalaryEstimate, got {type(result).__name__}: {result}"
    )
    assert result.low < result.high
    assert result.currency == "CZK"
    assert len(result.sources) >= 1
    for s in result.sources:
        assert str(s.url).startswith("http")


def _fake_rows(n: int = 3) -> list[dict[str, Any]]:
    return [
        {
            "href": f"https://www.platy.cz/platy/it/row-{i}",
            "body": f"Data role {i}: 90 000 - 130 000 Kč gross monthly.",
        }
        for i in range(n)
    ]


@pytest.mark.fast
def test_ddg_cache_returns_cached_result_on_second_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_ddg_text(query: str, timeout_s: float | None = None) -> list[dict[str, Any]]:
        calls.append(query)
        return _fake_rows()

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    first = salary_mod._cached_ddg_text("data scientist salary Praha", 5.0)
    second = salary_mod._cached_ddg_text("data scientist salary Praha", 5.0)

    assert len(calls) == 1
    assert second == first
    # Cache hits serve copies so a caller mutation can't poison later requests.
    second[0]["body"] = "mutated"
    third = salary_mod._cached_ddg_text("data scientist salary Praha", 5.0)
    assert third[0]["body"] != "mutated"


@pytest.mark.fast
def test_ddg_cache_misses_after_ttl_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GANDER_DDG_CACHE_TTL_S", "0")
    calls: list[str] = []

    def fake_ddg_text(query: str, timeout_s: float | None = None) -> list[dict[str, Any]]:
        calls.append(query)
        return _fake_rows()

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    salary_mod._cached_ddg_text("data scientist salary Praha", 5.0)
    salary_mod._cached_ddg_text("data scientist salary Praha", 5.0)

    assert len(calls) == 2


@pytest.mark.fast
def test_ddg_cache_ttl_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GANDER_DDG_CACHE_TTL_S", "3600")
    assert salary_mod._ddg_cache_ttl_s() == 3600


@pytest.mark.fast
def test_ddg_cache_evicts_oldest_at_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(salary_mod, "_DDG_CACHE_MAX_ENTRIES", 2)

    def fake_ddg_text(query: str, timeout_s: float | None = None) -> list[dict[str, Any]]:
        return _fake_rows(1)

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    salary_mod._cached_ddg_text("query one", 5.0)
    salary_mod._cached_ddg_text("query two", 5.0)
    salary_mod._cached_ddg_text("query three", 5.0)

    assert len(salary_mod._DDG_CACHE) == 2
    assert "query one" not in salary_mod._DDG_CACHE


@pytest.mark.fast
def test_cached_ddg_text_concurrent_eviction_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The eviction + insert critical section must be serialized by
    `_DDG_CACHE_LOCK`.

    Deterministically forces the race the lock closes: a `_DDG_CACHE` whose
    iterator deliberately yields the GIL mid-iteration (via a sleeping
    `_SlowIterCache`). A background thread hammers the same cache. Without the
    lock around the `next(iter(...))`/`pop`/insert region, the concurrent insert
    raises `RuntimeError: dictionary changed size during iteration`; with it, the
    run is clean. (Verified fail-before by removing the lock.)
    """

    class _SlowIterCache(dict):
        def __iter__(self):  # type: ignore[no-untyped-def]
            for i, k in enumerate(list(super().__iter__())):
                if i == 0:
                    time.sleep(0.001)  # widen the eviction window for the racer
                yield k

    monkeypatch.setattr(salary_mod, "_DDG_CACHE", _SlowIterCache())
    monkeypatch.setattr(salary_mod, "_DDG_CACHE_MAX_ENTRIES", 4)

    def fake_ddg_text(query: str, timeout_s: float | None = None) -> list[dict[str, Any]]:
        return _fake_rows(1)

    monkeypatch.setattr(salary_mod, "_ddg_text", fake_ddg_text)

    errors: list[BaseException] = []
    stop = threading.Event()

    def hammer() -> None:
        i = 0
        try:
            while not stop.is_set():
                salary_mod._cached_ddg_text(f"bg-{i}", 5.0)
                i += 1
        except BaseException as exc:  # noqa: BLE001 - surfaced via errors below
            errors.append(exc)

    bg = threading.Thread(target=hammer)
    bg.start()
    try:
        for i in range(400):
            salary_mod._cached_ddg_text(f"main-{i}", 5.0)
    except BaseException as exc:  # noqa: BLE001
        errors.append(exc)
    finally:
        stop.set()
        bg.join()

    assert not errors, f"concurrent cache access raised: {errors!r}"
    assert len(salary_mod._DDG_CACHE) <= 4


@pytest.mark.fast
async def test_ratelimit_exception_gives_specific_user_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ddgs.exceptions import RatelimitException

    def ratelimited_ddg_text(query: str, timeout_s: float | None = None) -> list[dict[str, Any]]:
        raise RatelimitException("202 rate limit")

    monkeypatch.setattr(salary_mod, "_ddg_text", ratelimited_ddg_text)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await estimate_salary(_cz_profile())

    assert isinstance(result, StageFailure)
    assert result.stage == "salary"
    assert "rate-limited" in result.user_message
    # §4.8: the obs trail must distinguish a rate-limited search from any other
    # search failure, not just the user-facing copy.
    failure_evt = next(e for e in events if e["event"] == "stage_failure")
    assert failure_evt["reason"] == "ratelimited"
    assert failure_evt["exc_type"] == "_RateLimitError"
