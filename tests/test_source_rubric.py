from __future__ import annotations

import pytest

from gander.schemas import Source
from gander.source_rubric import evaluate_source_rubric


def _source(domain: str, snippet: str, path: str = "salary") -> Source:
    return Source(url=f"https://{domain}/{path}", snippet=snippet, domain=domain)  # type: ignore[arg-type]


@pytest.mark.fast
def test_source_rubric_one_domain_with_numbers_caps_low() -> None:
    # Deliberate policy: a single domain — even one that contributes a clean
    # numeric value — is too weak to support High/Medium, so the rubric caps
    # the source tier at Low. See T48 outcome notes.
    result = evaluate_source_rubric(
        [_source("platy.cz", "Analysts earn around 100000 CZK per month.")]
    )

    assert result.tier == "Low"
    assert result.reason == "fewer_than_two_domains"
    assert result.distinct_domains == 1
    assert result.comparable_values == 1


@pytest.mark.fast
def test_source_rubric_zero_sources_do_not_cap() -> None:
    result = evaluate_source_rubric([])

    assert result.tier is None
    assert result.reason == "insufficient_numeric_evidence"
    assert result.distinct_domains == 0
    assert result.comparable_values == 0


@pytest.mark.fast
def test_source_rubric_one_domain_without_numbers_does_not_cap() -> None:
    # Single domain that contributes zero parseable salary values is not a
    # "weak source" — it is "no source." Returning tier=None keeps the cap
    # off rather than treating absence as evidence.
    result = evaluate_source_rubric([_source("platy.cz", "Analyst pay in Prague is competitive.")])

    assert result.tier is None
    assert result.reason == "insufficient_numeric_evidence"
    assert result.distinct_domains == 1
    assert result.comparable_values == 0


@pytest.mark.fast
def test_source_rubric_two_domains_caps_at_medium() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts earn around 100000 CZK per month."),
            _source("profesia.cz", "Analyst compensation is about 105000 CZK per month."),
        ]
    )

    assert result.tier == "Medium"
    assert result.reason == "two_domains"
    assert result.comparable_values == 2


@pytest.mark.fast
def test_source_rubric_three_domains_tight_spread_is_high() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts earn around 100000 CZK per month."),
            _source("profesia.cz", "Analyst compensation is about 105000 CZK per month."),
            _source("glassdoor.com", "Prague analysts average 110000 CZK per month."),
        ]
    )

    assert result.tier == "High"
    assert result.reason == "three_plus_domains_agree"
    assert result.spread is not None
    assert result.spread <= 0.25


@pytest.mark.fast
def test_source_rubric_ignores_millions_of_survey_responses() -> None:
    result = evaluate_source_rubric(
        [
            _source("payscale.com", "Based on 1.2M salaries, pay is $85,000"),
            _source("levels.fyi", "Median pay is $80,000"),
            _source("glassdoor.com", "Median pay is $90,000"),
        ]
    )

    assert result.tier == "High"


@pytest.mark.fast
def test_source_rubric_three_domains_disagreement_is_low() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Junior analysts earn around 50000 CZK per month."),
            _source("profesia.cz", "Mid-level analysts earn 100000 CZK per month."),
            _source("glassdoor.com", "Lead analyst compensation reaches 200000 CZK per month."),
        ]
    )

    assert result.tier == "Low"
    assert result.reason == "source_disagreement"
    assert result.spread is not None
    assert result.spread > 0.50


@pytest.mark.fast
def test_source_rubric_duplicate_domains_use_one_domain_median() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts earn around 90000 CZK per month.", "a"),
            _source("www.platy.cz", "Analysts earn around 110000 CZK per month.", "b"),
            _source("profesia.cz", "Analyst compensation is about 100000 CZK per month."),
        ]
    )

    assert result.tier == "Medium"
    assert result.distinct_domains == 2
    assert result.comparable_values == 2
    assert result.spread == 0.0


@pytest.mark.fast
def test_source_rubric_range_snippets_use_per_domain_medians() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts usually land in the 90-110k CZK monthly range."),
            _source("profesia.cz", "Analyst roles pay 100k to 120k CZK per month."),
            _source("glassdoor.com", "Analyst compensation averages 105000 CZK per month."),
        ]
    )

    assert result.tier == "High"
    assert result.comparable_values == 3
    assert result.spread is not None
    assert result.spread < 0.25


@pytest.mark.fast
def test_source_rubric_mixed_periods_are_ambiguous() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts earn around 100000 CZK per month."),
            _source("levels.fyi", "Analyst compensation is about 1200000 CZK per year."),
            _source("glassdoor.com", "Prague analysts average 105000 CZK per month."),
        ]
    )

    assert result.tier is None
    assert result.reason == "mixed_period"


@pytest.mark.fast
def test_source_rubric_mixed_known_and_unknown_periods_still_cap() -> None:
    # F2: an unlabeled snippet must be treated as conforming to the known
    # period. The rubric used to refuse to cap whenever any domain lacked a
    # "month"/"year" keyword, which silently disabled the cap in the common
    # production case (one labeled snippet, one unlabeled).
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analysts earn around 100000 CZK per month."),
            _source("profesia.cz", "Average analyst compensation is around 105000 CZK."),
        ]
    )

    assert result.tier == "Medium"
    assert result.reason == "two_domains"
    assert result.comparable_values == 2


@pytest.mark.fast
def test_source_rubric_nonnumeric_multi_domain_sources_do_not_cap() -> None:
    result = evaluate_source_rubric(
        [
            _source("platy.cz", "Analyst pay in Prague is competitive."),
            _source("profesia.cz", "Analyst compensation in the Czech market is solid."),
        ]
    )

    assert result.tier is None
    assert result.reason == "insufficient_numeric_evidence"
    assert result.comparable_values == 0
