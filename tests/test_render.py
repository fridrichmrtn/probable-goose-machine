"""Fast unit tests for gander.report (T14).

Fixtures construct fully-valid Report instances so the schema's validators
are exercised. No I/O, no LLM, no network.
"""

from __future__ import annotations

from importlib.resources import files
from typing import Literal, cast

import pytest
from pydantic import ValidationError

from gander.errors import StageFailure
from gander.report import (
    REPORT_SECTIONS,
    _md,
    render_closing,
    render_error,
    render_markdown,
    render_tracker,
)
from gander.schemas import (
    Anchor,
    Component,
    ComponentName,
    Confidence,
    GrowthAction,
    Profile,
    ProfileItem,
    Report,
    SalaryEstimate,
    Score,
    Source,
    StageName,
    StageStatus,
)

# ---------- fixture builders ----------


def _component(name: ComponentName, score: int, *, justification: str = "ok") -> Component:
    return Component(
        name=name,
        score_0_100=score,
        justification=justification,
        anchor=Anchor(quote=f"quote for {name}", section="Work Experience"),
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


def _profile_with_band(band: str) -> Profile:
    base = _profile()
    return base.model_copy(update={"seniority_band": band})


def _score() -> Score:
    return Score(
        components=[
            _component("skills", 80),
            _component("experience", 60),
            _component("education", 40),
            _component("soft_signals", 100),
        ]
    )


def _salary() -> SalaryEstimate:
    return SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[
            Source(
                url="https://platy.cz/path",
                snippet="median CZK 95k",
                domain="platy.cz",
            ),
            Source(
                url="https://example.com/page",
                snippet="range matches",
                domain="example.com",
            ),
        ],
        reasoning="market data triangulated across two sources",
    )


def _confidence() -> Confidence:
    return Confidence(tier="High", rationale="three sources agree")


def _growth() -> list[GrowthAction]:
    return [
        GrowthAction(
            what="learn rust",
            time_horizon_months=6,
            mechanism="ship a small CLI",
            setting="capability_artifact",
            anchor=Anchor(quote="C++ background"),
        ),
        GrowthAction(
            what="lead a project",
            time_horizon_months=12,
            mechanism="volunteer for cross-team work",
            setting="capability_artifact",
            anchor=Anchor(quote="senior engineer"),
        ),
    ]


def _statuses(**overrides: StageStatus) -> dict[StageName, StageStatus]:
    base: dict[StageName, StageStatus] = {
        "profile": "done",
        "score": "done",
        "salary": "done",
        "confidence": "done",
        "growth": "done",
    }
    for k, v in overrides.items():
        base[cast(StageName, k)] = v
    return base


def _make_report(
    *,
    profile: Profile | StageFailure | None = None,
    score: Score | StageFailure | None = None,
    salary: SalaryEstimate | StageFailure | None = None,
    confidence: Confidence | StageFailure | None = None,
    growth: list[GrowthAction] | StageFailure | None = None,
    statuses: dict[StageName, StageStatus] | None = None,
) -> Report:
    return Report(
        profile=profile if profile is not None else _profile(),
        score=score if score is not None else _score(),
        salary=salary if salary is not None else _salary(),
        confidence=confidence if confidence is not None else _confidence(),
        growth=growth if growth is not None else _growth(),
        statuses=statuses if statuses is not None else _statuses(),
    )


STYLE = files("gander").joinpath("ui.css").read_text(encoding="utf-8")


def _html(report: Report) -> str:
    return "".join(render(report) for render in (*REPORT_SECTIONS, render_closing))


# ---------- render_tracker ----------


@pytest.mark.fast
def test_render_tracker_emits_five_segments_for_done_report() -> None:
    out = render_tracker(_make_report())
    assert out.count('<span class="gander-segment done"') == 5


@pytest.mark.fast
def test_render_tracker_running_first_segment_says_read_before_text() -> None:
    report = Report(
        profile=None,
        score=None,
        salary=None,
        confidence=None,
        growth=None,
        statuses=_statuses(
            profile="running",
            score="pending",
            salary="pending",
            confidence="pending",
            growth="pending",
        ),
        redacted_cv_text="",
    )

    out = render_tracker(report)

    segments = out.split('<span class="gander-segment ')
    assert len(segments) == 6
    assert segments[1].startswith('running" role="img" aria-label="Read: running"')


@pytest.mark.fast
def test_render_tracker_running_first_segment_says_read_after_text() -> None:
    report = Report(
        profile=None,
        score=None,
        salary=None,
        confidence=None,
        growth=None,
        statuses=_statuses(
            profile="running",
            score="pending",
            salary="pending",
            confidence="pending",
            growth="pending",
        ),
        redacted_cv_text="redacted cv text",
    )

    out = render_tracker(report)

    segments = out.split('<span class="gander-segment ')
    assert len(segments) == 6
    assert segments[1].startswith('running" role="img" aria-label="Read: running"')


@pytest.mark.fast
@pytest.mark.parametrize("status", ["pending", "running", "done", "failed", "skipped"])
def test_render_tracker_segment_class_matches_status(status: StageStatus) -> None:
    # Use score's status slot so we don't have to also coerce the data block
    # type for non-"failed" statuses; for "failed" the data must also be a
    # StageFailure to surface the tooltip.
    if status == "failed":
        report = _make_report(
            score=StageFailure(stage="score", user_message="scoring unavailable"),
            statuses=_statuses(score=status),
        )
    else:
        report = _make_report(statuses=_statuses(score=status))
    out = render_tracker(report)
    score = out.split('<span class="gander-segment ')[2]
    assert score.startswith(f'{status}" role="img" aria-label="Score: {status}"')


@pytest.mark.fast
def test_render_tracker_does_not_emit_style_block() -> None:
    # render_tracker returns only the bar's markup. All CSS
    # comes from the launch stylesheet.
    out = render_tracker(_make_report())
    assert "<style>" not in out


@pytest.mark.fast
def test_style_constant_includes_prefers_reduced_motion_query() -> None:
    # Reduced-motion styles come from the launch stylesheet.
    assert "prefers-reduced-motion" in STYLE


@pytest.mark.fast
def test_render_tracker_failed_segment_surfaces_user_message_in_tooltip() -> None:
    failure = StageFailure(stage="salary", user_message="Insufficient market data")
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = render_tracker(report)
    assert (
        '<span class="gander-segment failed" role="img" '
        'aria-label="Salary: failed" title="Insufficient market data">' in out
    )


@pytest.mark.fast
def test_render_tracker_escapes_user_message_in_tooltip() -> None:
    # Defence in depth: a StageFailure that somehow carries HTML must not
    # break out of the title attribute.
    failure = StageFailure(
        stage="salary",
        user_message='<script>alert("x")</script>',
    )
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = render_tracker(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


# ---------- render_tracker — a11y live region (P2.1) ----------


@pytest.mark.fast
def test_render_tracker_bar_is_not_a_live_region() -> None:
    # Keep the stage labels out of the live announcement on every yield.
    out = render_tracker(_make_report())
    tracker_div = out.split('<div class="gander-tracker"', 1)[1].split("</div>", 1)[0]
    assert "aria-live" not in tracker_div
    assert 'role="group"' in tracker_div
    assert 'aria-label="Pipeline progress"' in tracker_div


@pytest.mark.fast
def test_tracker_leaves_announcements_to_the_app_live_region() -> None:
    assert "aria-live=" not in render_tracker(_make_report())


@pytest.mark.fast
def test_style_defines_sr_only_clip_rule() -> None:
    assert ".gander-sr-only {" in STYLE
    assert "clip: rect(0, 0, 0, 0);" in STYLE


@pytest.mark.fast
def test_render_html_plan_has_labeled_native_disclosures() -> None:
    out = _html(_make_report())
    assert (
        '<section class="gander-plan"><h2>Steps toward a 30% raise</h2>'
        '<details class="gander-row"><summary><span>learn rust</span>'
        '<span class="gander-value">6 months</span></summary><div><p>' in out
    )


# ---------- render_html — populated ----------


@pytest.mark.fast
def test_render_html_populated_contains_expected_content() -> None:
    out = _html(_make_report())
    assert "80,000–120,000" in out
    assert "80,000–120,000 <small>CZK</small>" in out
    assert '<p class="gander-meta">per month · High confidence</p>' in out
    assert "69 out of 100" in out
    assert (
        'href="https://platy.cz/path" target="_blank" rel="noopener noreferrer">platy.cz</a>' in out
    )
    assert ">https://platy.cz" not in out
    assert "[platy.cz]:" not in out
    score = out.split("<h2>How the score adds up</h2>", 1)[1].split("</section>", 1)[0]
    assert score.count('<details class="gander-row">') == 4
    for label in ("Skills", "Experience", "Education", "Soft skills"):
        assert f"<summary><span>{label}</span>" in score
    assert "<blockquote>“" in score
    assert out.index("<summary><span>learn rust</span>") < out.index("6 months</span>")
    assert "**learn rust**" not in out
    assert "<strong>High confidence.</strong>" in out


@pytest.mark.fast
def test_render_html_score_disclosures_keep_full_evidence_quotes() -> None:
    """Keep long and short evidence quotes in their own closed component rows."""
    long_quote = (
        "Led end-to-end delivery of a real-time fraud detection pipeline processing "
        "over fifty million events per day, reducing the false-positive rate by 34% "
        "through careful feature engineering on transaction velocity and merchant "
        "category embeddings across several quarters of iteration."
    )
    score = Score(
        components=[
            Component(
                name="experience",
                score_0_100=80,
                justification="ok",
                anchor=Anchor(quote=long_quote, section="Work Experience"),
            ),
            Component(
                name="skills",
                score_0_100=70,
                justification="ok",
                anchor=Anchor(quote="short quote", section="Skills"),
            ),
        ]
    )
    out = _html(_make_report(score=score))

    for label, quote, section in (
        ("Experience", long_quote, "Work Experience"),
        ("Skills", "short quote", "Skills"),
    ):
        row = out.split(f'<details class="gander-row"><summary><span>{label}</span>', 1)[1]
        assert (
            f"<blockquote>“{quote}” <cite>— {section}</cite></blockquote>"
            in row.split("</details>", 1)[0]
        )


@pytest.mark.fast
def test_render_html_with_salary_failure_keeps_score_block() -> None:
    failure = StageFailure(
        stage="salary",
        user_message="Insufficient market data for this profile",
    )
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = _html(report)
    # Score block still present as the lede.
    assert 'class="gander-figure"' in out
    assert "<h2>How the score adds up</h2>" in out
    # Salary section is a callout, not a price.
    assert "Insufficient market data for this profile" in out
    assert "CZK" not in out
    assert "Confidence: Low" in out
    assert "Where the salary comes from" not in out
    assert "High confidence" not in out
    assert "<summary><span>learn rust</span>" in out


@pytest.mark.fast
def test_render_html_with_profile_failure_short_circuits() -> None:
    failure = StageFailure(
        stage="profile",
        user_message="Unable to read this file. Please upload a valid PDF or DOCX.",
    )
    # When profile fails, downstream stages won't have run — but the schema
    # requires each block to be either a value or a StageFailure. Fill the
    # rest with their own failures so we build a valid Report.
    downstream = StageFailure(stage="x", user_message="skipped")
    report = _make_report(
        profile=failure,
        score=downstream,
        salary=downstream,
        confidence=downstream,
        growth=downstream,
        statuses={
            "profile": "failed",
            "score": "skipped",
            "salary": "skipped",
            "confidence": "skipped",
            "growth": "skipped",
        },
    )
    assert _html(report) == ""
    assert "Unable to read this file" in render_error(failure.user_message)


@pytest.mark.fast
def test_render_html_includes_about_banner_on_success_path() -> None:
    out = _html(_make_report())
    assert "<summary><span>Limits and run details</span></summary>" in out
    # Grounded framing, not invented claims.
    assert "candidate hypotheses to validate" in out
    assert "not validated for fairness across protected groups" in out
    assert "PDF pages are sent unredacted to the model provider for transcription" in out


@pytest.mark.fast
def test_render_html_score_headline_is_outside_about_banner_details() -> None:
    out = _html(_make_report())
    score_idx = out.index("gander-figure")
    about_idx = out.index('<details class="gander-row"><summary><span>Limits and run details')
    assert score_idx < about_idx, "score headline must appear before the about banner"


@pytest.mark.fast
def test_render_html_score_headline_not_nested_inside_about_details() -> None:
    out = _html(_make_report())
    about_start = out.index('<details class="gander-row"><summary><span>Limits and run details')
    about_end = out.index("</details>", about_start)
    about_block = out[about_start:about_end]
    assert "gander-figure" not in about_block


@pytest.mark.fast
def test_render_html_shows_seniority_band_as_level() -> None:
    report = _make_report(profile=_profile_with_band("senior"))
    out = _html(report)
    assert '<p class="gander-meta">Senior level</p>' in out
    assert "69 out of 100" in out


@pytest.mark.fast
def test_render_html_score_omits_level_when_band_absent() -> None:
    # _profile() leaves seniority_band None; no chip should render.
    out = _make_report()
    html_out = _html(out)
    assert " level</p>" not in html_out
    # Screen-reader value phrase renders the figure without a tier suffix.
    assert '<span class="gander-sr-only">' in html_out
    assert "out of 100, " not in html_out


@pytest.mark.fast
def test_render_html_band_with_newline_collapses_whitespace() -> None:
    # D3: a band value carrying a newline must be collapsed; no second <h2>
    # may be injected into the HTML output.
    report = _make_report(profile=_profile_with_band("senior\n## Injected"))
    out = _html(report)
    assert '<p class="gander-meta">Senior ## injected level</p>' in out
    # No injected h2 element.
    assert "<h2>Injected" not in out
    assert "<h2> Injected" not in out


@pytest.mark.fast
def test_render_html_salary_caption_shows_canonical_role_and_location() -> None:
    # The caption anchors the range to a specific role + market so the number
    # never reads as a generic figure. Canonical role wins over detected_role.
    profile = _profile().model_copy(
        update={"canonical_role": "Software Engineer", "detected_location": "Prague"}
    )
    out = _html(_make_report(profile=profile))
    context = '<h2>Software Engineer</h2><p class="gander-meta">Prague</p>'
    assert out.index(context) < out.index("80,000–120,000")


@pytest.mark.fast
def test_render_html_salary_caption_falls_back_to_detected_role() -> None:
    # _profile() leaves canonical_role None; the caption uses detected_role.
    profile = _profile().model_copy(update={"detected_location": "Brno"})
    out = _html(_make_report(profile=profile))
    assert '<h2>engineer</h2><p class="gander-meta">Brno</p>' in out


@pytest.mark.fast
def test_render_html_salary_caption_falls_back_when_canonical_role_blank() -> None:
    # A whitespace-only canonical_role is not a usable role: it must fall back to
    # detected_role, not suppress the caption (it is falsy after strip()).
    profile = _profile().model_copy(update={"canonical_role": "   ", "detected_location": "Brno"})
    out = _html(_make_report(profile=profile))
    assert '<h2>engineer</h2><p class="gander-meta">Brno</p>' in out


@pytest.mark.fast
def test_render_html_salary_caption_omits_location_when_absent() -> None:
    # _profile() has detected_location None — caption shows role only, no
    # trailing separator.
    profile = _profile().model_copy(update={"canonical_role": "Data Analyst"})
    out = _html(_make_report(profile=profile))
    assert '<h2>Data Analyst</h2><div class="gander-figures">' in out


@pytest.mark.fast
def test_render_html_salary_caption_omitted_when_role_empty() -> None:
    # No role at all (canonical None, detected blank) ⇒ no caption element.
    profile = _profile().model_copy(
        update={"detected_role": "", "canonical_role": None, "detected_location": "Brno"}
    )
    out = _html(_make_report(profile=profile))
    assert 'tabindex="-1"><div class="gander-figures">' in out
    assert "Brno" not in out


@pytest.mark.fast
def test_render_html_salary_caption_escapes_injection_in_role() -> None:
    # Role is LLM-derived → must be HTML-escaped and whitespace-collapsed so it
    # cannot break out of the caption paragraph or inject markup.
    profile = _profile().model_copy(
        update={"canonical_role": "<script>alert(1)</script>", "detected_location": None}
    )
    out = _html(_make_report(profile=profile))
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.fast
def test_render_html_escapes_html_in_user_content() -> None:
    malicious = '<script>alert("xss")</script>'
    bad_score = Score(
        components=[
            _component("skills", 80, justification=malicious),
            Component(
                name="experience",
                score_0_100=60,
                justification="ok",
                anchor=Anchor(quote=malicious, section="Work Experience"),
            ),
            _component("education", 40),
            _component("soft_signals", 100),
        ]
    )
    report = _make_report(score=bad_score)
    out = _html(report)
    assert "<script>" not in out
    assert 'alert("xss")' not in out
    assert "&lt;script&gt;" in out


@pytest.mark.fast
def test_render_html_escapes_html_in_source_snippet() -> None:
    bad_source = Source(
        url="https://example.com",
        snippet="<img src=x onerror=alert(1)>",
        domain="example.com",
    )
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[bad_source],
        reasoning="ok",
    )
    report = _make_report(salary=salary)
    out = _html(report)
    # The brackets being escaped is sufficient: without `<` the markup cannot
    # execute even though the literal text "onerror=" survives inside the
    # escaped string.
    assert "<img" not in out
    assert "&lt;img" in out


# ---------- render_html — inline stage failures ----------


@pytest.mark.fast
@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("profile", "Unable to read this file. Please upload a valid PDF or DOCX."),
        ("score", "Could not generate this section reliably"),
        ("salary", "Insufficient market data for this profile"),
        ("confidence", "Could not generate this section reliably"),
        ("growth", "Could not generate this section reliably"),
    ],
)
def test_render_html_renders_failure_copy_for_each_stage(
    stage: StageName,
    message: str,
) -> None:
    failure = StageFailure(stage=stage, user_message=message)

    if stage == "profile":
        downstream = StageFailure(stage="x", user_message="skipped")
        report = _make_report(
            profile=failure,
            score=downstream,
            salary=downstream,
            confidence=downstream,
            growth=downstream,
            statuses=_statuses(
                profile="failed",
                score="skipped",
                salary="skipped",
                confidence="skipped",
                growth="skipped",
            ),
        )
    elif stage == "score":
        report = _make_report(score=failure, statuses=_statuses(score="failed"))
    elif stage == "salary":
        report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    elif stage == "confidence":
        report = _make_report(confidence=failure, statuses=_statuses(confidence="failed"))
    else:
        report = _make_report(growth=failure, statuses=_statuses(growth="failed"))

    out = render_error(failure.user_message) if stage == "profile" else _html(report)

    assert message in out
    assert "Traceback" not in out


@pytest.mark.fast
def test_render_html_partial_score_shows_dropped_in_summary_and_row() -> None:
    partial_score = Score(
        components=[
            _component("soft_signals", 40),
            _component("experience", 80),
            _component("skills", 60),
        ],
        dropped=["education"],
    )
    out = _html(_make_report(score=partial_score))

    # Unchanged weighted total: 60*0.35 + 80*0.30 + 40*0.15 = 51.
    assert "51 out of 100" in out
    assert "Education counted as 0" in out
    education_row = out.split("<summary><span>Education</span>", 1)[1].split("</details>", 1)[0]
    assert education_row.startswith('<span class="gander-value">0</span></summary>')
    assert "Counted as 0, because no quote in the CV could be matched to it." in education_row
    assert '<p class="gander-meta">Counts for 20% of the score.</p>' in education_row
    labels = ("Skills", "Experience", "Education", "Soft skills")
    positions = [out.index(f"<summary><span>{label}</span>") for label in labels]
    assert positions == sorted(positions)


@pytest.mark.fast
def test_render_html_score_failure_keeps_other_sections() -> None:
    failure = StageFailure(
        stage="score",
        user_message="Could not generate this section reliably",
    )
    report = _make_report(score=failure, statuses=_statuses(score="failed"))
    out = _html(report)
    assert "<h3>Score</h3>" in out
    assert "out of 100" not in out
    assert 'class="gander-score"' not in out
    assert "Could not generate this section reliably" in out
    # Salary, confidence, growth still render.
    assert "CZK" in out
    assert "80,000" in out
    assert "High confidence" in out
    assert "<summary><span>learn rust</span>" in out


@pytest.mark.fast
def test_render_html_confidence_failure_keeps_other_sections() -> None:
    failure = StageFailure(
        stage="confidence",
        user_message="Could not generate this section reliably",
    )
    report = _make_report(confidence=failure, statuses=_statuses(confidence="failed"))
    out = _html(report)
    assert "80,000–120,000" in out
    assert "confidence</p>" not in out
    assert (
        '<h3>Confidence</h3><p class="gander-error" role="alert">'
        "Could not generate this section reliably</p>"
    ) in out
    # Score, salary, growth still render.
    assert 'class="gander-figure"' in out
    assert "CZK" in out
    assert "<summary><span>learn rust</span>" in out


@pytest.mark.fast
def test_render_html_growth_failure_keeps_other_sections() -> None:
    failure = StageFailure(
        stage="growth",
        user_message="Plan generation failed",
    )
    report = _make_report(growth=failure, statuses=_statuses(growth="failed"))
    out = _html(report)
    assert "<h2>Steps toward a 30% raise</h2>" in out
    assert "Plan generation failed" in out
    # Score, salary, confidence still render.
    assert 'class="gander-figure"' in out
    assert "CZK" in out
    assert "High confidence" in out


# ---------- render_html — confidence badge tiers ----------


_ConfidenceTier = Literal["High", "Medium", "Low"]


@pytest.mark.fast
@pytest.mark.parametrize("tier", ["High", "Medium", "Low"])
def test_render_html_confidence_copy_matches_tier(tier: _ConfidenceTier) -> None:
    conf = Confidence(tier=tier, rationale="ok")
    report = _make_report(confidence=conf)
    out = _html(report)
    assert "80,000–120,000 <small>CZK</small>" in out
    assert f'<p class="gander-meta">per month · {tier} confidence</p>' in out
    assert f"<strong>{tier} confidence.</strong>" in out


# ---------- render_html — closing ----------


@pytest.mark.fast
def test_render_html_score_rows_contain_component_weights() -> None:
    out = _html(_make_report())
    for label, pct in (("Skills", 35), ("Experience", 30), ("Education", 20), ("Soft skills", 15)):
        row = out.split(f"<summary><span>{label}</span>", 1)[1].split("</details>", 1)[0]
        assert f"Counts for {pct}% of the score." in row
    assert "Component weights:" not in out


@pytest.mark.fast
def test_render_html_footer_interpolates_cost_and_latency_totals() -> None:
    # Pipeline (T15) populates total_cost_usd / total_latency_ms; footer must
    # reflect them rather than the legacy "populated by T15" placeholder.
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=_salary(),
        confidence=_confidence(),
        growth=_growth(),
        statuses=_statuses(),
        total_cost_usd=0.0234,
        total_latency_ms=12_345,
        wall_clock_ms=6_789,
    )
    out = _html(report)
    assert "$0.0234" in out
    assert "LLM time (sum)" in out
    assert "12,345 ms" in out
    assert "Total elapsed" in out
    assert "6,789 ms" in out
    assert "LLM time can exceed total elapsed" in out
    # Legacy placeholder gone.
    assert "populated by T15" not in out


@pytest.mark.fast
def test_render_html_places_notices_directly_below_summary() -> None:
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=_salary(),
        confidence=_confidence(),
        growth=_growth(),
        statuses=_statuses(),
        notices=["Vision skipped: PDF over budget; used text extraction."],
    )

    out = _html(report)

    assert (
        '<p class="gander-meta">These are estimates to check, not a verdict on the person.</p>'
        '<p class="gander-meta">Vision skipped: PDF over budget; used text extraction.</p>'
        "</section>" in out
    )


# ---------- render_html — None = pending (T15 streaming) ----------


@pytest.mark.fast
def test_render_html_profile_none_returns_empty_string() -> None:
    # Initial pipeline yield carries profile=None; tracker drives the UI,
    # body has nothing to show yet.
    report = Report(
        statuses={
            "profile": "pending",
            "score": "pending",
            "salary": "pending",
            "confidence": "pending",
            "growth": "pending",
        },
    )
    assert _html(report) == ""


@pytest.mark.fast
def test_render_html_skips_none_blocks_but_renders_completed_ones() -> None:
    # Mid-pipeline: profile done, score done, downstream still pending.
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=None,
        confidence=None,
        growth=None,
        statuses={
            "profile": "done",
            "score": "done",
            "salary": "running",
            "confidence": "pending",
            "growth": "pending",
        },
    )
    out = _html(report)
    # Score section rendered as the lede.
    assert 'class="gander-figure"' in out
    assert "Searching for salaries…" in out
    assert "Where the salary comes from" not in out
    assert "Steps toward a 30% raise" not in out
    assert "Limits and run details" not in out


# ---------- render_html — empty growth ----------


@pytest.mark.fast
def test_render_html_empty_growth_renders_no_actions_marker() -> None:
    report = _make_report(growth=[])
    out = _html(report)
    assert '<p class="gander-meta">No actions.</p>' in out
    # Markdown form must not appear in HTML output.
    assert "_(no actions)_" not in out


# ---------- render_html — Czech diacritics ----------


@pytest.mark.fast
def test_render_html_handles_czech_diacritics() -> None:
    # Cover the full diacritic alphabet across the three fields.
    czech_quote = "Tomáš Dvořák — pět let zkušeností (áčďéěíňóřšťúůýž)"
    czech_section = "Pracovní zkušenosti"
    czech_just = "Silné dovednosti v Pythonu, učí se rychle"
    score = Score(
        components=[
            Component(
                name="skills",
                score_0_100=80,
                justification=czech_just,
                anchor=Anchor(quote=czech_quote, section=czech_section),
            ),
            _component("experience", 60),
            _component("education", 40),
            _component("soft_signals", 100),
        ]
    )
    report = _make_report(score=score)
    out = _html(report)
    # Diacritics survive html.escape and end up in the rendered body.
    assert "Tomáš Dvořák" in out
    assert "Pracovní zkušenosti" in out
    assert "Silné dovednosti v Pythonu" in out
    # Sanity: the full diacritic alphabet is not mangled.
    for ch in "áčďéěíňóřšťúůýž":
        assert ch in out


# ---------- render_html — escape coverage for additional fields ----------


@pytest.mark.fast
def test_render_html_escapes_html_in_confidence_rationale() -> None:
    bad = Confidence(tier="Medium", rationale='<script>alert("c")</script>')
    report = _make_report(confidence=bad)
    out = _html(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.fast
def test_render_html_escapes_html_in_salary_reasoning() -> None:
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[Source(url="https://example.com", snippet="ok", domain="example.com")],
        reasoning='<script>alert("r")</script>',
    )
    report = _make_report(salary=salary)
    out = _html(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.fast
def test_render_html_escapes_html_in_growth_action_fields() -> None:
    bad_what = '<script>alert("w")</script>'
    bad_mech = "<img src=x onerror=alert(1)>"
    growth = [
        GrowthAction(
            what=bad_what,
            time_horizon_months=6,
            mechanism=bad_mech,
            setting="capability_artifact",
            anchor=Anchor(quote="C++ background"),
        )
    ]
    report = _make_report(growth=growth)
    out = _html(report)
    assert "<script>" not in out
    assert "<img" not in out
    assert "&lt;script&gt;" in out
    assert "&lt;img" in out


# ---------- render_html — failure callout HTML escaping ----------


@pytest.mark.fast
def test_render_html_failure_callout_escapes_html() -> None:
    # A failure message containing HTML must not inject raw markup.
    failure = StageFailure(
        stage="salary",
        user_message='<script>alert("f")</script>',
    )
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = _html(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert 'class="gander-error"' in out


@pytest.mark.fast
def test_render_html_salary_source_links_to_search_result() -> None:
    report = _make_report()
    out = _html(report)
    assert 'href="https://platy.cz/path"' in out
    assert 'target="_blank" rel="noopener noreferrer">platy.cz</a>' in out
    assert "[platy.cz]:" not in out


# ---------- render_markdown — core structure ----------


@pytest.mark.fast
def test_render_markdown_score_heading_format() -> None:
    out = render_markdown(_make_report())
    # Score is rendered as `## Score: {total}/100`.
    assert "## Score: 69/100" in out


@pytest.mark.fast
def test_render_markdown_shows_seniority_band_in_score_heading() -> None:
    report = _make_report(profile=_profile_with_band("senior"))
    out = render_markdown(report)
    assert "## Score: 69/100 (senior)" in out


@pytest.mark.fast
def test_render_markdown_score_heading_omits_band_when_absent() -> None:
    # _profile() leaves seniority_band None; heading must stay clean.
    out = render_markdown(_make_report())
    assert "## Score: 69/100\n" in out
    assert "## Score: 69/100 (" not in out


@pytest.mark.fast
def test_render_markdown_band_with_newline_does_not_split_heading() -> None:
    # D3: a band value carrying a newline + `##` must not break out of the
    # `## Score` heading line and inject a sibling heading.
    report = _make_report(profile=_profile_with_band("senior\n## Injected"))
    out = render_markdown(report)
    assert "## Score: 69/100 (senior ## Injected)" in out
    assert "\n## Injected" not in out


@pytest.mark.fast
def test_render_markdown_source_line_links_to_search_result() -> None:
    out = render_markdown(_make_report())
    assert '[platy.cz](https://platy.cz/path): "median CZK 95k"' in out


@pytest.mark.fast
def test_render_salary_source_url_is_escaped_in_both_formats() -> None:
    source = Source(url="http://example.com/a(b)?x=1&y=2", snippet="pay", domain="example.com")
    report = _make_report(salary=_salary().model_copy(update={"sources": [source]}))

    assert 'href="http://example.com/a(b)?x=1&amp;y=2"' in _html(report)
    assert r"[example.com](http://example.com/a\(b\)?x=1&amp;y=2)" in render_markdown(report)


@pytest.mark.fast
@pytest.mark.parametrize("url", ["javascript:alert(1)", "//example.com/salary", ""])
def test_source_schema_rejects_unusable_urls(url: str) -> None:
    with pytest.raises(ValidationError, match="url"):
        Source.model_validate({"url": url, "snippet": "pay", "domain": "example.com"})


@pytest.mark.fast
def test_render_markdown_salary_section_format() -> None:
    out = render_markdown(_make_report())
    assert "## Salary" in out
    assert "**80,000 – 120,000 CZK / month**" in out
    assert "### Sources" in out


@pytest.mark.fast
def test_render_markdown_salary_caption_shows_role_and_location() -> None:
    # Download parity with render_html (P2.2): the markdown archive carries the
    # same role · market caption, as an italic line above the range.
    profile = _profile().model_copy(
        update={"canonical_role": "Software Engineer", "detected_location": "Prague"}
    )
    out = render_markdown(_make_report(profile=profile))
    assert "_Software Engineer · Prague_" in out
    # Caption sits above the range line.
    assert out.index("_Software Engineer · Prague_") < out.index("**80,000")


@pytest.mark.fast
def test_render_markdown_salary_caption_falls_back_to_detected_role() -> None:
    # canonical_role None ⇒ detected_role; no location ⇒ role only, no separator.
    out = render_markdown(_make_report())
    assert "_engineer_" in out
    assert "engineer ·" not in out


@pytest.mark.fast
def test_render_markdown_salary_caption_omitted_when_role_empty() -> None:
    profile = _profile().model_copy(update={"detected_role": "", "canonical_role": None})
    out = render_markdown(_make_report(profile=profile))
    # No italic role caption emitted; the range line is still present.
    assert "**80,000 – 120,000 CZK / month**" in out
    assert "_engineer_" not in out


@pytest.mark.fast
def test_render_markdown_empty_growth_renders_no_actions() -> None:
    report = _make_report(growth=[])
    out = render_markdown(report)
    assert "_(no actions)_" in out


@pytest.mark.fast
def test_render_markdown_growth_section_format() -> None:
    out = render_markdown(_make_report())
    assert "## Plan" in out
    # Numbered list with bold action and horizon in parens.
    assert "**learn rust**" in out
    assert "_(6 months)_" in out


@pytest.mark.fast
def test_render_markdown_confidence_section_format() -> None:
    out = render_markdown(_make_report())
    assert "## Confidence" in out
    assert "**High**" in out


@pytest.mark.fast
def test_render_markdown_about_section_present() -> None:
    out = render_markdown(_make_report())
    assert "## About this report" in out
    assert "candidate hypotheses to validate" in out
    assert "not validated for fairness across protected groups" in out
    assert "PDF pages are sent unredacted to the model provider for transcription" in out


@pytest.mark.fast
def test_render_markdown_footer_shows_component_weights() -> None:
    out = render_markdown(_make_report())
    for pct in ("35%", "30%", "20%", "15%"):
        assert pct in out


@pytest.mark.fast
def test_render_markdown_footer_interpolates_cost_and_latency_totals() -> None:
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=_salary(),
        confidence=_confidence(),
        growth=_growth(),
        statuses=_statuses(),
        total_cost_usd=0.0234,
        total_latency_ms=12_345,
        wall_clock_ms=6_789,
    )
    out = render_markdown(report)
    assert "$0.0234" in out
    assert "LLM time (sum)" in out
    assert "12,345 ms" in out
    assert "Total elapsed" in out
    assert "6,789 ms" in out
    assert "LLM time can exceed total elapsed" in out
    assert "populated by T15" not in out


@pytest.mark.fast
def test_render_markdown_footer_surfaces_notices() -> None:
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=_salary(),
        confidence=_confidence(),
        growth=_growth(),
        statuses=_statuses(),
        notices=["Vision skipped: PDF over budget; used text extraction."],
    )
    out = render_markdown(report)
    assert "Vision skipped: PDF over budget; used text extraction." in out


@pytest.mark.fast
def test_render_markdown_profile_none_returns_empty_string() -> None:
    report = Report(
        statuses={
            "profile": "pending",
            "score": "pending",
            "salary": "pending",
            "confidence": "pending",
            "growth": "pending",
        },
    )
    assert render_markdown(report) == ""


@pytest.mark.fast
def test_render_markdown_with_profile_failure_short_circuits() -> None:
    failure = StageFailure(
        stage="profile",
        user_message="Unable to read this file. Please upload a valid PDF or DOCX.",
    )
    downstream = StageFailure(stage="x", user_message="skipped")
    report = _make_report(
        profile=failure,
        score=downstream,
        salary=downstream,
        confidence=downstream,
        growth=downstream,
        statuses={
            "profile": "failed",
            "score": "skipped",
            "salary": "skipped",
            "confidence": "skipped",
            "growth": "skipped",
        },
    )
    out = render_markdown(report)
    # Profile failure renders as markdown blockquote callout.
    assert "> ⚠" in out
    assert "Unable to read this file" in out
    # No downstream content.
    assert "## Score" not in out
    assert "## Salary" not in out


@pytest.mark.fast
def test_render_markdown_with_salary_failure_keeps_score_block() -> None:
    failure = StageFailure(
        stage="salary",
        user_message="Insufficient market data for this profile",
    )
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = render_markdown(report)
    # Score block still present.
    assert "## Score: 69/100" in out
    # Salary section has failure callout.
    assert "## Salary" in out
    assert "Insufficient market data for this profile" in out
    assert "CZK" not in out


@pytest.mark.fast
def test_render_markdown_skips_none_blocks_but_renders_completed_ones() -> None:
    # Mid-pipeline: profile done, score done, downstream still pending.
    report = Report(
        profile=_profile(),
        score=_score(),
        salary=None,
        confidence=None,
        growth=None,
        statuses={
            "profile": "done",
            "score": "done",
            "salary": "running",
            "confidence": "pending",
            "growth": "pending",
        },
    )
    out = render_markdown(report)
    assert "## Score: 69/100" in out
    assert "## Salary" not in out
    assert "## Confidence" not in out
    assert "## Plan" not in out
    assert "How is this scored?" in out


# ---------- render_markdown — stage failure callouts ----------


@pytest.mark.fast
@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("profile", "Unable to read this file. Please upload a valid PDF or DOCX."),
        ("score", "Could not generate this section reliably"),
        ("salary", "Insufficient market data for this profile"),
        ("confidence", "Could not generate this section reliably"),
        ("growth", "Could not generate this section reliably"),
    ],
)
def test_render_markdown_renders_failure_copy_for_each_stage(
    stage: StageName,
    message: str,
) -> None:
    failure = StageFailure(stage=stage, user_message=message)

    if stage == "profile":
        downstream = StageFailure(stage="x", user_message="skipped")
        report = _make_report(
            profile=failure,
            score=downstream,
            salary=downstream,
            confidence=downstream,
            growth=downstream,
            statuses=_statuses(
                profile="failed",
                score="skipped",
                salary="skipped",
                confidence="skipped",
                growth="skipped",
            ),
        )
    elif stage == "score":
        report = _make_report(score=failure, statuses=_statuses(score="failed"))
    elif stage == "salary":
        report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    elif stage == "confidence":
        report = _make_report(confidence=failure, statuses=_statuses(confidence="failed"))
    else:
        report = _make_report(growth=failure, statuses=_statuses(growth="failed"))

    out = render_markdown(report)

    assert message in out
    assert "Traceback" not in out


@pytest.mark.fast
def test_render_markdown_partial_score_shows_dropped_note() -> None:
    # T25: partial Score shows surviving components and a dropped-note in markdown.
    partial_score = Score(
        components=[
            _component("experience", 80),
            _component("education", 60),
            _component("soft_signals", 40),
        ],
        dropped=["skills"],
    )
    report = _make_report(score=partial_score)
    out = render_markdown(report)

    # Total: 80*0.30 + 60*0.20 + 40*0.15 = 42.
    assert "## Score: 42/100" in out
    # Surviving components as ### headings.
    for label in ("Experience", "Education", "Soft"):
        assert f"### {label}" in out
    # Skills dropped note in italic markdown.
    assert "_Note: 1 component(s) dropped (Skills):" in out
    assert "no anchor verified against CV text._" in out


# ---------- render_markdown — markdown-injection defence ----------


@pytest.mark.fast
def test_render_markdown_escapes_link_in_source_domain() -> None:
    # A domain containing `]` would otherwise close the visual `[domain]`
    # label and let `](javascript:alert(1))` forge a link target.
    bad = Source(
        url="https://example.com",
        snippet="ok",
        domain="evil](javascript:alert(1))",
    )
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[bad],
        reasoning="ok",
    )
    report = _make_report(salary=salary)
    out = render_markdown(report)
    # The escaped bracket sequence survives; the unescaped `](javascript:` form
    # is gone, so no link target can be forged in the rendered markdown.
    assert "](javascript:" not in out
    assert "\\]\\(javascript:alert\\(1\\)\\)" in out


@pytest.mark.fast
def test_render_markdown_escapes_link_in_source_snippet() -> None:
    bad = Source(
        url="https://example.com",
        snippet="see [docs](javascript:alert(1)) here",
        domain="example.com",
    )
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[bad],
        reasoning="ok",
    )
    report = _make_report(salary=salary)
    out = render_markdown(report)
    assert "](javascript:" not in out
    assert "\\[docs\\]\\(javascript:alert\\(1\\)\\)" in out


@pytest.mark.fast
@pytest.mark.parametrize(
    "field",
    ["reasoning", "rationale", "growth_what", "growth_mechanism"],
)
def test_render_markdown_escapes_link_payload_in_body_fields(field: str) -> None:
    payload = "click [here](javascript:alert(1))"
    kwargs: dict[str, object] = {}
    if field == "reasoning":
        kwargs["salary"] = SalaryEstimate(
            low=80_000,
            high=120_000,
            currency="CZK",
            period="month",
            sources=[Source(url="https://example.com", snippet="ok", domain="example.com")],
            reasoning=payload,
        )
    elif field == "rationale":
        kwargs["confidence"] = Confidence(tier="High", rationale=payload)
    elif field == "growth_what":
        kwargs["growth"] = [
            GrowthAction(
                what=payload,
                time_horizon_months=6,
                mechanism="ok",
                setting="capability_artifact",
                anchor=Anchor(quote="C++ background"),
            )
        ]
    elif field == "growth_mechanism":
        kwargs["growth"] = [
            GrowthAction(
                what="learn rust",
                time_horizon_months=6,
                mechanism=payload,
                setting="capability_artifact",
                anchor=Anchor(quote="C++ background"),
            )
        ]
    report = _make_report(**kwargs)  # type: ignore[arg-type]
    out = render_markdown(report)
    assert "](javascript:" not in out
    assert "[here]" not in out


@pytest.mark.fast
def test_render_markdown_multiline_failure_message_stays_quoted() -> None:
    # Every line of a multi-line user_message must remain inside the
    # blockquote, otherwise lines starting with `#`, `-`, `*` etc. would break
    # the callout and render as headings/lists below it.
    failure = StageFailure(
        stage="salary",
        user_message="first line\n# rogue heading\n- rogue bullet",
    )
    report = _make_report(salary=failure, statuses=_statuses(salary="failed"))
    out = render_markdown(report)
    # All three lines are inside the blockquote.
    assert "> ⚠ first line" in out
    assert "> # rogue heading" in out
    assert "> - rogue bullet" in out
    # Lines do NOT appear unquoted (which would render as a real heading).
    assert "\n# rogue heading" not in out
    assert "\n- rogue bullet" not in out


@pytest.mark.fast
def test_render_markdown_salary_reasoning_cannot_inject_heading() -> None:
    # `salary.reasoning` newlines must be collapsed so an LLM-controlled
    # `"ok\n# Pwned"` cannot render as an H1.
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[Source(url="https://example.com", snippet="ok", domain="example.com")],
        reasoning="market data ok\n# Injected heading",
    )
    report = _make_report(salary=salary)
    out = render_markdown(report)
    assert "\n# Injected heading" not in out
    assert "market data ok" in out


@pytest.mark.fast
def test_render_markdown_confidence_rationale_cannot_inject_heading() -> None:
    bad = Confidence(tier="Medium", rationale="three sources agree\n# Pwned")
    report = _make_report(confidence=bad)
    out = render_markdown(report)
    assert "\n# Pwned" not in out
    assert "three sources agree" in out


@pytest.mark.fast
def test_render_markdown_growth_action_what_cannot_inject_list() -> None:
    growth = [
        GrowthAction(
            what="learn rust\n- rogue bullet",
            time_horizon_months=6,
            mechanism="ship a small CLI",
            setting="capability_artifact",
            anchor=Anchor(quote="C++ background"),
        )
    ]
    report = _make_report(growth=growth)
    out = render_markdown(report)
    assert "\n- rogue bullet" not in out
    assert "learn rust" in out


@pytest.mark.fast
def test_render_markdown_growth_action_mechanism_cannot_inject_table() -> None:
    growth = [
        GrowthAction(
            what="learn rust",
            time_horizon_months=6,
            mechanism="ship a CLI\n| col | col |\n| --- | --- |",
            setting="capability_artifact",
            anchor=Anchor(quote="C++ background"),
        )
    ]
    report = _make_report(growth=growth)
    out = render_markdown(report)
    assert "\n|" not in out
    assert "ship a CLI" in out


@pytest.mark.fast
def test_render_markdown_source_snippet_cannot_inject_heading() -> None:
    bad = Source(
        url="https://example.com",
        snippet="legit excerpt\n# Pwned",
        domain="example.com",
    )
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[bad],
        reasoning="ok",
    )
    report = _make_report(salary=salary)
    out = render_markdown(report)
    assert "\n# Pwned" not in out
    assert "legit excerpt" in out


# ---------- render_html — inline injection defence ----------


@pytest.mark.fast
def test_render_html_salary_reasoning_does_not_inject_script() -> None:
    # HTML path uses _html_inline; injected <script> must be escaped.
    salary = SalaryEstimate(
        low=80_000,
        high=120_000,
        currency="CZK",
        period="month",
        sources=[Source(url="https://example.com", snippet="ok", domain="example.com")],
        reasoning="ok\n<script>alert(1)</script>",
    )
    report = _make_report(salary=salary)
    out = _html(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


@pytest.mark.fast
def test_render_html_confidence_rationale_does_not_inject_script() -> None:
    bad = Confidence(tier="Medium", rationale="three sources\n<script>alert(1)</script>")
    report = _make_report(confidence=bad)
    out = _html(report)
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


# ---------- _md — block-level markdown injection defence ----------


@pytest.mark.fast
def test_md_collapses_newlines_to_single_space() -> None:
    # Direct unit test on the chokepoint helper. Any newline in an LLM-
    # controlled string must collapse so block-level tokens (`#`, `-`, `+`,
    # `|`, fenced code, table pipes) cannot appear at line-start.
    out = _md("hello\n# Pwned")
    assert "\n" not in out
    assert "\n# Pwned" not in out
    # The escaped text still contains the safe substring and the (now mid-line)
    # `#` character — but it's no longer at line-start, so markdown won't
    # promote it to a heading.
    assert "hello" in out
    assert "# Pwned" in out


@pytest.mark.fast
def test_md_collapses_runs_of_whitespace() -> None:
    # `_md` uses str.split() / " ".join() which also collapses interior
    # whitespace runs. Acceptable because markdown collapses them on render
    # anyway and the inputs are conceptually inline.
    assert _md("a\t\tb") == "a b"
    assert _md("a  \n  b") == "a b"
    assert _md("  leading and trailing  ") == "leading and trailing"


# ---------- render_tracker — failed-segment fallback tooltip ----------


@pytest.mark.fast
def test_render_tracker_failed_status_without_stage_failure_block() -> None:
    # Schema doesn't enforce status<->block consistency: status="failed" with
    # a populated Score is legal. The tracker must still surface a diagnostic
    # tooltip even though the score data has no failure message.
    report = _make_report(statuses=_statuses(score="failed"))
    out = render_tracker(report)
    assert (
        '<span class="gander-segment failed" role="img" aria-label="Score: failed" '
        'title="Stage marked failed but no failure message available.">' in out
    )
