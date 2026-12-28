from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from gander.errors import StageFailure
from gander.extract import (
    MIN_CV_SCORE,
    _cv_composite_score,
    _evidence_key,
    _is_embedded_title,
    _quote_source_index,
    extract_profile,
    load_prompt,
)
from gander.ingest import LOW_EVIDENCE_MSG, extract_text
from gander.llm import LLMClient
from gander.obs import subscribe
from gander.redact import redact
from gander.schemas import Anchor, Profile, ProfileItem, RedactedCV
from gander.verify import verify_quote

_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "cvs"

_UNIQUE_14W_QUOTE = (
    "Built dashboards in Looker covering four product categories on PostgreSQL "
    "15 across the analytics team"
)
_UNIQUE_EXP_QUOTE = (
    "Owned the weekly executive readout for sales and operations from January through June"
)


def _redacted_with_anchors() -> RedactedCV:
    text = (
        "## Experience\n"
        "Junior Data Analyst — Some Retailer, Prague\n"
        f"{_UNIQUE_EXP_QUOTE}.\n"
        "\n"
        "## Skills\n"
        f"{_UNIQUE_14W_QUOTE}.\n"
    )
    return RedactedCV(text=text, audit_log=[])


@pytest.mark.fast
def test_load_prompt_reads_extract_md() -> None:
    body = load_prompt("extract.md")
    assert body.strip()
    assert "copy the EXACT supporting substring" in body


@pytest.mark.fast
async def test_paraphrased_anchor_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    redacted = _redacted_with_anchors()

    synthetic = Profile(
        skills=[
            ProfileItem(
                text="dashboards in Looker",
                anchor=Anchor(quote=_UNIQUE_14W_QUOTE, section=None),
            ),
            ProfileItem(
                text="paraphrased item",
                anchor=Anchor(
                    quote=("Wrote some Python scripts for various ad-hoc analyses on retail data"),
                    section=None,
                ),
            ),
        ],
        experience=[
            ProfileItem(
                text="executive readout owner",
                anchor=Anchor(quote=_UNIQUE_EXP_QUOTE, section=None),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Junior Data Analyst",
        detected_location="Prague",
        detected_years_experience=1,
    )

    captured: dict[str, Any] = {}

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        captured.update(kwargs)
        return synthetic

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert len(result.skills) == 1
    assert result.skills[0].anchor.quote == _UNIQUE_14W_QUOTE
    assert len(result.experience) == 1
    assert result.detected_role == "Junior Data Analyst"
    assert result.detected_location == "Prague"
    assert result.detected_years_experience == 1
    assert captured["max_tokens"] == 3000

    verify_events = [e for e in events if e["event"] == "verify" and e["stage"] == "extract"]
    assert len(verify_events) == 1
    assert verify_events[0]["dropped"] == 1
    assert verify_events[0]["kept"] == 2


@pytest.mark.fast
async def test_extract_profile_allows_second_validation_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    redacted = _redacted_with_anchors()
    seen_max_retries: int | None = None
    seen_model: str | None = None

    synthetic = Profile(
        skills=[ProfileItem(text="dashboards in Looker", anchor=Anchor(quote=_UNIQUE_14W_QUOTE))],
        experience=[
            ProfileItem(text="executive readout owner", anchor=Anchor(quote=_UNIQUE_EXP_QUOTE))
        ],
        education=[],
        soft_signals=[],
        detected_role="Junior Data Analyst",
        detected_location="Prague",
        detected_years_experience=1,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        nonlocal seen_max_retries, seen_model
        seen_model = model
        seen_max_retries = kwargs.get("max_retries")
        return synthetic

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert seen_model == "extract"
    assert seen_max_retries == 2


@pytest.mark.fast
async def test_extract_salvages_skills_and_soft_signals_from_long_cv_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    skills_quote = (
        "Built forecasting automation in Python SQL and Kubernetes for weekly revenue "
        "planning across the commercial analytics team"
    )
    soft_quote = (
        "Mentored four analysts and presented findings to executive stakeholders during "
        "quarterly planning rituals"
    )
    experience_quote = (
        "Owned churn model delivery for the retention squad and reduced manual review "
        "work by twelve hours weekly"
    )
    redacted = RedactedCV(
        text=(
            "## Skills\n"
            "Python, SQL, Kubernetes.\n"
            "## Work Experience\n"
            f"{skills_quote}.\n"
            f"{soft_quote}.\n"
            f"{experience_quote}.\n"
        ),
        audit_log=[],
    )
    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="churn model delivery owner",
                anchor=Anchor(quote=experience_quote, section="Work Experience"),
            )
        ],
        education=[],
        soft_signals=[],
        detected_role="Data Scientist",
        detected_location="Prague",
        detected_years_experience=5,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert len(result.skills) == 1
    assert result.skills[0].anchor.quote == skills_quote
    assert "Python" in result.skills[0].text
    assert len(result.soft_signals) == 1
    assert result.soft_signals[0].anchor.quote == soft_quote
    assert "stakeholder" in result.soft_signals[0].text
    assert verify_quote(result.skills[0].anchor.quote, redacted.text, section="Work Experience")
    assert verify_quote(
        result.soft_signals[0].anchor.quote,
        redacted.text,
        section="Work Experience",
    )

    salvaged = [e for e in events if e["event"] == "evidence_salvaged"]
    assert [e["field"] for e in salvaged] == ["skills", "soft_signals"]
    assert all("section" not in event for event in salvaged)
    verify_events = [e for e in events if e["event"] == "verify" and e["stage"] == "extract"]
    assert verify_events[0]["kept"] == 3


@pytest.mark.fast
async def test_extract_salvage_ignores_substring_false_positives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PR #28 review (Codex P1 / Copilot): short skill cues like `aws`, `rag`,
    # `llm` must match on word boundaries, not raw substrings. Without this,
    # "draws"/"ragged"/"fulfillment" trigger AWS/RAG/LLM salvage, and
    # "represented" triggers a stakeholder-communication salvage.
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    decoy_soft = (
        "represented quarterly results to senior partners across two timezones daily routine"
    )
    decoy_skill = (
        "draws ragged fulfillment patterns across teams and supports cross-quarter reviews"
    )
    experience_quote = (
        "Owned churn model delivery for the retention squad and reduced manual review work"
    )
    redacted = RedactedCV(
        text=(f"## Work Experience\n{experience_quote}.\n{decoy_soft}.\n{decoy_skill}.\n"),
        audit_log=[],
    )
    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="churn model delivery owner",
                anchor=Anchor(quote=experience_quote, section="Work Experience"),
            )
        ],
        education=[],
        soft_signals=[],
        detected_role="Data Scientist",
        detected_location="Prague",
        detected_years_experience=5,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert result.skills == []
    assert result.soft_signals == []
    assert not any(e["event"] == "evidence_salvaged" for e in events)


@pytest.mark.fast
async def test_stage_failure_returned_when_llm_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    async def _boom(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        raise RuntimeError("synthetic extract failure")

    monkeypatch.setattr(LLMClient, "complete_json", _boom)

    pii_email = "jan.novotny@example.com"
    pii_name = "Jan Novotný"
    redacted = RedactedCV(
        text=f"{pii_name}\n{pii_email}\nJunior Data Analyst",
        audit_log=[],
    )

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    # Generic boundary copy must stay curated; raw exception text belongs only
    # in debug_detail and must not reach user-facing report copy or obs logs.
    assert isinstance(result, StageFailure)
    assert result.stage == "extract"
    assert result.user_message == "Could not generate this section reliably"
    assert result.debug_detail is not None
    assert result.debug_detail.startswith("RuntimeError(")

    errors = [e for e in events if e["event"] == "error" and e["stage"] == "extract"]
    assert errors, f"expected error event for extract stage, got {events!r}"
    assert errors[0]["exc_type"] == "RuntimeError"
    assert "exc_message" not in errors[0]

    verify_events = [e for e in events if e["event"] == "verify" and e["stage"] == "extract"]
    assert not verify_events, "verify event must not fire on the failure path"


@pytest.mark.fast
async def test_validation_error_from_llm_becomes_stage_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PRD §4.6 model-output parse failure: bad-shape JSON → StageFailure, not crash."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    try:
        Profile.model_validate({})
    except ValidationError as e:
        captured_validation_error = e

    async def _bad_shape(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        raise captured_validation_error

    monkeypatch.setattr(LLMClient, "complete_json", _bad_shape)

    redacted = RedactedCV(text="Junior Data Analyst", audit_log=[])

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, StageFailure)
    assert result.stage == "extract"
    assert result.debug_detail is not None
    assert "validation error" in result.debug_detail

    errors = [e for e in events if e["event"] == "error" and e["stage"] == "extract"]
    assert errors, f"expected error event for extract stage, got {events!r}"
    assert errors[0]["exc_type"] == "ValidationError"

    verify_events = [e for e in events if e["event"] == "verify" and e["stage"] == "extract"]
    assert not verify_events, "verify event must not fire on the failure path"


@pytest.mark.fast
async def test_tenure_override_event_emitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """T28 R7: when L2 produced a deterministic tenure that differs from the
    LLM's `detected_years_experience` by >=1, the extract stage emits a
    `tenure_override` event with the year-count delta and
    overrides the value on the returned Profile (so salary's years>=10 gate
    cannot be misled by LLM variance on `[YEAR] - [YEAR]` patterns).

    Required per PRD §4.8 — the override is the load-bearing behaviour, the
    event is the load-bearing observable. Together they close the silent-
    override class identified in lessons.md (2026-05-14)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    llm_profile = Profile(
        skills=[],
        # One verified experience entry → composite=3, clears the T38
        # low-evidence gate. Anchor matches the redacted text below.
        experience=[
            ProfileItem(
                text="executive readout owner",
                anchor=Anchor(quote=_UNIQUE_EXP_QUOTE, section=None),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Senior Engineer",
        detected_location="Prague",
        detected_years_experience=7,  # LLM says 7
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    redacted = RedactedCV(
        text=f"Senior Engineer\n[YEAR] - Present\n{_UNIQUE_EXP_QUOTE}.\n",
        audit_log=[],
        years_experience_deterministic=10,  # L2 says 10
    )

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    # Override applied on the returned Profile.
    assert result.detected_years_experience == 10
    # Override event fired with documented payload.
    override = [e for e in events if e["event"] == "tenure_override" and e["stage"] == "extract"]
    assert override, f"expected tenure_override event, got {events!r}"
    assert "llm" not in override[0]
    assert "deterministic" not in override[0]
    assert override[0]["delta"] == 3


@pytest.mark.fast
async def test_tenure_override_silent_when_delta_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No event when |delta| < 1 — only decision-changing deltas are surfaced.
    The override still applies (deterministic always wins when present), but
    we don't want noise in the obs stream from rounding-error-class deltas."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="executive readout owner",
                anchor=Anchor(quote=_UNIQUE_EXP_QUOTE, section=None),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Senior Engineer",
        detected_location="Prague",
        detected_years_experience=10,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    redacted = RedactedCV(
        text=f"Senior Engineer\n{_UNIQUE_EXP_QUOTE}.\n",
        audit_log=[],
        years_experience_deterministic=10,
    )

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert result.detected_years_experience == 10
    override = [e for e in events if e["event"] == "tenure_override"]
    assert not override, f"unexpected tenure_override event, got {events!r}"


@pytest.mark.fast
async def test_tenure_override_skipped_when_no_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When L2 found no parseable date range (`years_experience_deterministic
    is None`), the LLM's value survives untouched — there's nothing to
    override and we don't synthesise a 0."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="executive readout owner",
                anchor=Anchor(quote=_UNIQUE_EXP_QUOTE, section=None),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Senior Engineer",
        detected_location="Prague",
        detected_years_experience=7,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    redacted = redact(
        f"Work Experience\nSenior Engineer\n2020 - 2023\n{_UNIQUE_EXP_QUOTE}.\n"
        "Engineer\n2017-01 - 2018-06\n"
    )
    assert isinstance(redacted, RedactedCV)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert result.detected_years_experience == 7  # LLM value preserved
    override = [e for e in events if e["event"] == "tenure_override"]
    assert not override


@pytest.mark.fast
async def test_extract_normalizes_valid_but_wrong_side_entry_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A market-token-valid side-entry title must not beat current/top
    work-experience title evidence."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    senior_quote = (
        "Senior Manager AI and Data Science led the enterprise model portfolio "
        "and managed two analytics squads"
    )
    research_quote = (
        "Research Engineer prototype explored embeddings for a personal "
        "recommendation project outside the core role"
    )
    redacted = RedactedCV(
        text=(f"## Work Experience\n{senior_quote}.\n{research_quote}.\n"),
        audit_log=[],
    )
    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="Research Engineer",
                anchor=Anchor(quote=research_quote, section="Work Experience"),
            ),
            ProfileItem(
                text="Senior Manager AI and Data Science",
                anchor=Anchor(quote=senior_quote, section="Work Experience"),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Research Engineer",
        detected_location="Prague",
        detected_years_experience=10,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert result.canonical_role == "senior manager ai and data science"
    assert result.seniority_band == "senior"
    assert result.is_management is True
    assert result.role_normalization_source == "experience_recovery"
    normalized = [e for e in events if e["event"] == "role_normalized"]
    assert normalized[0]["source"] == "experience_recovery"


@pytest.mark.fast
def test_quote_source_index_sorts_missing_after_casefold_expanded_match() -> None:
    source = "Straße " * 20 + "\nData\n    Scientist"

    assert _quote_source_index(source, "Data Scientist") < _quote_source_index(
        source, "Missing quote"
    )


@pytest.mark.fast
@pytest.mark.parametrize("separator", [" ", "\n    "], ids=["single-line", "wrapped"])
async def test_extract_role_recovery_preserves_cv_order_over_peak_seniority(
    monkeypatch: pytest.MonkeyPatch,
    separator: str,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    current_quote = (
        "Data Scientist built retention models for the product analytics team "
        "and owned weekly experimentation readouts"
    )
    prior_quote = (
        "Head of Data Science led a historical analytics group before returning "
        "to individual contributor delivery"
    )
    # The model flattens line breaks when quoting the current job.
    current_source = current_quote.replace("models for", f"models{separator}for")
    redacted = RedactedCV(
        text=f"## Work Experience\n{current_source}.\n{prior_quote}.\n",
        audit_log=[],
    )
    llm_profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                text="Head of Data Science",
                anchor=Anchor(quote=prior_quote, section="Work Experience"),
            ),
            ProfileItem(
                text="Data Scientist",
                anchor=Anchor(quote=current_quote, section="Work Experience"),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Data Scientist",
        detected_location="Prague",
        detected_years_experience=8,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return llm_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    # Canonical role and management flag preserve the current IC role over the
    # peak Head title; the band floor lifts the 8y IC-with-management-history to
    # staff (top IC band) so the salary anchor reflects the prior leadership.
    assert result.canonical_role == "data scientist"
    assert result.seniority_band == "staff"
    assert result.is_management is False
    assert result.role_normalization_source == "market_token"


@pytest.mark.fast
@pytest.mark.parametrize(
    ("title", "source", "is_embedded"),
    [
        ("Senior Data Scientist", "2018 - 2024 Senior Data Scientist, Acme", False),
        ("Head of Data", "Acme, Head of Data, 2018 - 2024", False),
        ("Head of Data", "• Head of Data, ACME", False),
        ("Head of Data", "Position: Head of Data", False),
        ("Head of Data", "Jan Novák – Head of Data", False),
        ("Data Scientist", "[NAME] | Data Scientist | Prague", False),
        ("Data Scientist", "Worked as a Data Scientist at Acme since 2020", False),
        ("Engineering Manager", "ACME | Engineering Manager | 2018 - present", False),
        ("Head of Data", "Reported to the Head of Data", True),
        ("Head of Data", "Reporting directly to the Head of Data on weekly results", True),
        ("Head of Data", "Head of Data, Acme\nReported to the Head of Data", False),
        ("Head of Data", "Reported to the Head of Data; promoted to Head of Data", False),
        ("Reported to the Head of Data", "Head of Data, Acme", True),
    ],
)
def test_embedded_title_requires_reporting_context(
    title: str, source: str, is_embedded: bool
) -> None:
    source_lines = [_evidence_key(line) for line in source.splitlines()]
    assert _is_embedded_title(title, source_lines) is is_embedded


@pytest.mark.fast
@pytest.mark.parametrize(
    ("detected_role", "reported_role"),
    [
        ("Head of Data", "Head of Data"),
        ("Reported to the Head of Data", "Reported to the Head of Data"),
        ("Data Scientist", "Head of Data"),
    ],
)
async def test_extract_does_not_promote_reporting_line_to_title(
    monkeypatch: pytest.MonkeyPatch, detected_role: str, reported_role: str
) -> None:
    reporting_quote = "Reported to the Head of Data during weekly planning meetings"
    current_quote = "Data Scientist built retention models for a product team"
    redacted = RedactedCV(
        text=f"## Experience\n- {reporting_quote}\n{current_quote}\n",
        audit_log=[],
    )
    profile = Profile(
        skills=[],
        experience=[
            ProfileItem(text=reported_role, anchor=Anchor(quote=reporting_quote)),
            ProfileItem(text="Data Scientist", anchor=Anchor(quote=current_quote)),
        ],
        education=[],
        soft_signals=[],
        detected_role=detected_role,
        detected_location="Prague",
        detected_years_experience=8,
    )

    async def fake_complete_json(self: LLMClient, **kwargs: Any) -> Profile:
        return profile

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(LLMClient, "complete_json", fake_complete_json)

    result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert result.canonical_role == "data scientist"
    assert result.seniority_band == "senior"
    assert result.is_management is False


# ---------- T38 low-evidence gate -------------------------------------------


@pytest.mark.fast
def test_cv_composite_score_weights() -> None:
    """Composite weighs experience>education>skills=soft_signals; empty lists
    score 0 and admit nothing. Threshold of 3 is the document-level guard
    against fabricated salary on a sparse profile."""
    skill = ProfileItem(text="skill", anchor=Anchor(quote="skill evidence quote"))
    experience = ProfileItem(text="experience", anchor=Anchor(quote="experience evidence quote"))
    education = ProfileItem(text="education", anchor=Anchor(quote="education evidence quote"))
    soft_signal = ProfileItem(text="soft", anchor=Anchor(quote="soft evidence quote"))
    empty = {"skills": [], "experience": [], "education": [], "soft_signals": []}
    assert _cv_composite_score(empty) == 0

    one_skill = {**empty, "skills": [skill]}
    assert _cv_composite_score(one_skill) == 1  # below threshold

    one_education = {**empty, "education": [education]}
    assert _cv_composite_score(one_education) == 2  # below threshold

    one_experience = {**empty, "experience": [experience]}
    assert _cv_composite_score(one_experience) == 3  # meets threshold

    mixed = {
        "skills": [skill],
        "experience": [],
        "education": [education],
        "soft_signals": [soft_signal],
    }
    assert _cv_composite_score(mixed) == 4  # 1 + 0 + 2 + 1

    assert MIN_CV_SCORE == 3


@pytest.mark.fast
def test_cv_composite_score_counts_duplicate_evidence_once() -> None:
    duplicate_skill = ProfileItem(text="skill", anchor=Anchor(quote="same evidence quote"))
    duplicate_skill_case = ProfileItem(
        text="skill again",
        anchor=Anchor(quote="Same  evidence quote"),
    )
    duplicate_experience = ProfileItem(
        text="experience",
        anchor=Anchor(quote="same evidence quote"),
    )
    empty = {"skills": [], "experience": [], "education": [], "soft_signals": []}

    repeated_skills = {**empty, "skills": [duplicate_skill, duplicate_skill_case, duplicate_skill]}
    assert _cv_composite_score(repeated_skills) == 1

    repeated_across_fields = {
        **empty,
        "skills": [duplicate_skill],
        "experience": [duplicate_experience],
    }
    assert _cv_composite_score(repeated_across_fields) == 3


@pytest.mark.fast
async def test_low_evidence_gate_fires_on_empty_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the LLM returns an empty profile (all four lists empty), the
    document-level gate returns StageFailure(LOW_EVIDENCE_MSG) and emits a
    `low_evidence` event with the composite score and threshold so the
    cascade in pipeline.py marks score/salary/confidence/growth failed."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    empty_profile = Profile(
        skills=[],
        experience=[],
        education=[],
        soft_signals=[],
        detected_role="Random Role",
        detected_location=None,
        detected_years_experience=0,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return empty_profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    redacted = RedactedCV(text="Once upon a time there was a goose.", audit_log=[])

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, StageFailure)
    assert result.stage == "profile"
    assert result.user_message == LOW_EVIDENCE_MSG
    assert result.debug_detail is not None
    assert "composite=0" in result.debug_detail
    assert "threshold=3" in result.debug_detail

    low_evidence = [e for e in events if e["event"] == "low_evidence" and e["stage"] == "extract"]
    assert len(low_evidence) == 1
    assert low_evidence[0]["composite"] == 0
    assert low_evidence[0]["threshold"] == MIN_CV_SCORE


@pytest.mark.fast
async def test_low_evidence_gate_fires_when_anchors_all_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM returns items but none anchor-verify → post-verification composite
    is 0 → gate fires. This is the common path for a non-CV upload where the
    LLM hallucinates plausible-looking entries that fail substring check."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    hallucinated = Profile(
        skills=[
            ProfileItem(
                text="Python",
                anchor=Anchor(quote="Built scalable Python pipelines for ETL workloads"),
            ),
        ],
        experience=[
            ProfileItem(
                text="Senior Engineer at Acme",
                anchor=Anchor(quote="Led the team to deliver quarterly product milestones"),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Senior Engineer",
        detected_location=None,
        detected_years_experience=5,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return hallucinated

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    # Source text contains none of the anchor quotes — all items will drop.
    redacted = RedactedCV(text="This is not actually a CV at all, just prose.", audit_log=[])

    result = await extract_profile(redacted)
    assert isinstance(result, StageFailure)
    assert result.user_message == LOW_EVIDENCE_MSG
    assert result.debug_detail is not None
    assert "composite=0" in result.debug_detail


@pytest.mark.fast
async def test_low_evidence_gate_passes_with_one_verified_experience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One anchor-verified experience entry (weight=3) meets the threshold
    exactly and the function returns a Profile, not a StageFailure."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    profile = Profile(
        skills=[],
        experience=[
            ProfileItem(
                # Claim restates the quote (real extractor output does too), so the
                # claim-quote compatibility gate keeps it; see test_verify.py.
                text="Owned the weekly executive readout for sales and operations",
                anchor=Anchor(quote=_UNIQUE_EXP_QUOTE, section=None),
            ),
        ],
        education=[],
        soft_signals=[],
        detected_role="Junior Data Analyst",
        detected_location="Prague",
        detected_years_experience=1,
    )

    async def _fake_complete_json(
        self: LLMClient,
        *,
        system: str,
        user: str,
        schema: type[BaseModel],
        model: str = "reasoning",
        **kwargs: Any,
    ) -> BaseModel:
        return profile

    monkeypatch.setattr(LLMClient, "complete_json", _fake_complete_json)

    redacted = RedactedCV(text=f"Experience\n{_UNIQUE_EXP_QUOTE}.\n", audit_log=[])

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    assert isinstance(result, Profile)
    assert len(result.experience) == 1
    low_evidence = [e for e in events if e["event"] == "low_evidence"]
    assert not low_evidence


_LIVE_FIXTURES = sorted(list(_FIXTURE_DIR.glob("*.pdf")) + list(_FIXTURE_DIR.glob("*.docx")))


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("OPENROUTER_API_KEY") is None,
    reason="live tests require OPENROUTER_API_KEY",
)
def test_live_corpus_is_present() -> None:
    """Surface a missing fixture corpus or unresolved LFS pointer."""
    fixtures = sorted(list(_FIXTURE_DIR.glob("*.pdf")) + list(_FIXTURE_DIR.glob("*.docx")))
    assert fixtures, f"No .pdf/.docx fixtures in {_FIXTURE_DIR}. Run `git lfs pull`."
    for path in fixtures:
        assert not path.read_bytes().startswith(b"version https://git-lfs.github.com/"), (
            f"{path.name} is an unresolved LFS pointer. Run `git lfs pull`."
        )


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("OPENROUTER_API_KEY") is None,
    reason="live tests require OPENROUTER_API_KEY",
)
@pytest.mark.parametrize(
    "fixture_path",
    _LIVE_FIXTURES,
    ids=lambda p: p.name,
)
async def test_extract_profile_on_fixtures(
    fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GANDER_INGEST_MODE", "text")
    data = fixture_path.read_bytes()
    if data.startswith(b"version https://git-lfs.github.com/"):
        pytest.fail(f"{fixture_path.name} is an unresolved LFS pointer. Run `git lfs pull`.")
    ingested = await extract_text(data, fixture_path.name)
    if isinstance(ingested, StageFailure):
        pytest.fail(f"ingest failed on {fixture_path.name}: {ingested.user_message}")

    redacted = redact(ingested)
    if isinstance(redacted, StageFailure):
        pytest.fail(f"redact failed on {fixture_path.name}: {redacted.user_message}")

    cv_text = redacted.text

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = await extract_profile(redacted)

    if isinstance(result, StageFailure):
        pytest.fail(f"L3 failed on {fixture_path.name}: {result.user_message}")

    assert isinstance(result, Profile)
    assert result.detected_role.strip() != "", f"{fixture_path.name}: detected_role is empty"
    assert 0 < result.detected_years_experience < 50, (
        f"{fixture_path.name}: detected_years_experience "
        f"{result.detected_years_experience} outside (0, 50)"
    )

    total_items = (
        len(result.skills)
        + len(result.experience)
        + len(result.education)
        + len(result.soft_signals)
    )
    assert total_items > 0, f"L3 returned an empty profile on {fixture_path.name}"

    verified = 0
    for item_list in (
        result.skills,
        result.experience,
        result.education,
        result.soft_signals,
    ):
        for item in item_list:
            if verify_quote(item.anchor.quote, cv_text, section=item.anchor.section):
                verified += 1
    assert verified == total_items, (
        f"{fixture_path.name}: extract_profile returned {total_items - verified} unverified items"
    )

    verify_events = [e for e in events if e["event"] == "verify" and e["stage"] == "extract"]
    assert len(verify_events) == 1
    ve = verify_events[0]
    # Existence-survival (hallucination guard, PRD §4.6): of every item the model
    # returned, the fraction whose anchor quote actually EXISTS in the CV. The
    # claim/quote *compatibility* gate (`compat_dropped`) is an orthogonal axis —
    # a quote can exist verbatim yet not support its claim — so it is deliberately
    # NOT folded into this denominator; conflating it would let a stricter compat
    # gate fail a hallucination test. Compat-gate coverage lives in the
    # mocked-judge unit tests in test_verify.py. Returned = kept + existence-drops
    # + compat-drops.
    returned_total = ve["kept"] + ve["dropped"] + ve["compat_dropped"]
    assert returned_total > 0, f"model returned zero items on {fixture_path.name}"
    existence_survivors = returned_total - ve["dropped"]
    existence_survival = existence_survivors / returned_total
    assert existence_survival >= 0.80, (
        f"{fixture_path.name}: anchor existence-survival "
        f"{existence_survivors}/{returned_total} = {existence_survival:.0%} "
        f"below 80% gate (hallucinated anchors; compat_dropped={ve['compat_dropped']})"
    )
