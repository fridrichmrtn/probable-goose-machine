"""T30 Phase 1 — renderer contract test: stage failures degrade gracefully.

PRD §4.6 promises "rest-of-report-renders" when a single downstream stage
fails. `tests/test_render.py` covers each-stage-fails-alone permutations;
this file owns the multi-failure case (every non-profile stage fails) and
asserts the renderer still emits the other sections' callouts rather than
short-circuiting on the first failure.
"""

from __future__ import annotations

import pytest

from gander.errors import StageFailure
from gander.report import (
    render_closing,
    render_markdown,
    render_plan,
    render_salary,
    render_summary,
)
from gander.salary import _INSUFFICIENT_DATA_MSG, _RATELIMIT_MSG
from gander.schemas import (
    Anchor,
    Profile,
    ProfileItem,
    Report,
    StageName,
    StageStatus,
)


def _profile() -> Profile:
    item = ProfileItem(text="python", anchor=Anchor(quote="Python"))
    return Profile(
        skills=[item],
        experience=[item],
        education=[item],
        soft_signals=[item],
        detected_role="engineer",
        detected_location=None,
        detected_years_experience=5,
    )


def _failed_statuses() -> dict[StageName, StageStatus]:
    return {
        "profile": "done",
        "score": "failed",
        "salary": "failed",
        "confidence": "failed",
        "growth": "failed",
    }


@pytest.mark.fast
@pytest.mark.parametrize("salary_message", [_INSUFFICIENT_DATA_MSG, _RATELIMIT_MSG])
def test_stage_failure_does_not_block_other_stages_html(salary_message: str) -> None:
    """Keep the plan and run details even when the score and salary fail."""
    report = Report(
        profile=_profile(),
        score=StageFailure(stage="score", user_message="Score stage hit a wall"),
        salary=StageFailure(stage="salary", user_message=salary_message),
        confidence=StageFailure(stage="confidence", user_message="Confidence judge offline"),
        growth=StageFailure(stage="growth", user_message="Plan generation failed"),
        statuses=_failed_statuses(),
    )
    summary = render_summary(report)
    assert "<h3>Score</h3>" in summary
    assert "Score stage hit a wall" in summary
    assert "out of 100" not in summary
    assert "<h3>Market salary</h3>" in summary
    salary_summary = summary.split("<h3>Market salary</h3>", 1)[1]
    assert salary_summary.count('role="alert"') == 1
    assert f'{salary_message}</p><p class="gander-meta">Confidence: Low</p>' in salary_summary
    if salary_message == _RATELIMIT_MSG:
        assert "Insufficient market data" not in salary_summary
    assert "Confidence judge offline" not in summary
    assert render_salary(report) == ""

    plan = render_plan(report)
    assert '<section class="gander-plan"><h2>Steps toward a 30% raise</h2>' in plan
    assert "Plan generation failed" in plan

    assert "<summary><span>Limits and run details</span></summary>" in render_closing(report)


@pytest.mark.fast
def test_stage_failure_does_not_block_other_stages_markdown() -> None:
    """Every downstream stage fails; render_markdown surfaces each callout."""
    report = Report(
        profile=_profile(),
        score=StageFailure(stage="score", user_message="Score stage hit a wall"),
        salary=StageFailure(stage="salary", user_message="Insufficient market data"),
        confidence=StageFailure(stage="confidence", user_message="Confidence judge offline"),
        growth=StageFailure(stage="growth", user_message="Plan generation failed"),
        statuses=_failed_statuses(),
    )
    out = render_markdown(report)

    # All four sections render their failure callouts.
    assert "## Score" in out
    assert "Score stage hit a wall" in out

    assert "## Salary" in out
    assert "Insufficient market data" in out

    assert "## Confidence" in out
    assert "Confidence judge offline" in out

    assert "## Plan" in out
    assert "Plan generation failed" in out

    # Footer still renders.
    assert "How is this scored?" in out
