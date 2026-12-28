"""Render the on-screen report sections and the Markdown download."""

from __future__ import annotations

from html import escape

from gander.errors import StageFailure
from gander.schemas import (
    COMPONENT_WEIGHTS,
    REPORT_STAGE_NAMES,
    Component,
    Confidence,
    GrowthAction,
    Profile,
    Report,
    SalaryEstimate,
    Score,
    Source,
    StageName,
    StageStatus,
)

# Display label for each schema stage. Reviewer-facing copy lives here, not in
# the data layer. Order mirrors REPORT_STAGE_NAMES so the tracker reads
# left-to-right in pipeline order.
_LABEL_BY_STAGE: dict[StageName, str] = {
    "profile": "Read",
    "score": "Score",
    "salary": "Salary",
    "confidence": "Confidence",
    "growth": "Plan",
}

# Order matters: the component rows render in this stable reading order.
_COMPONENT_ORDER: tuple[str, ...] = ("skills", "experience", "education", "soft_signals")
_COMPONENT_DISPLAY: dict[str, str] = {
    "skills": "Skills",
    "experience": "Experience",
    "education": "Education",
    "soft_signals": "Soft",
}

_CONFIDENCE_BADGE = {"High": "High", "Medium": "Medium", "Low": "Low"}

_MD_ESCAPE = str.maketrans(
    {
        "\\": "\\\\",
        "`": "\\`",
        "*": "\\*",
        "_": "\\_",
        "[": "\\[",
        "]": "\\]",
        "(": "\\(",
        ")": "\\)",
        "!": "\\!",
    }
)


def _esc(text: str) -> str:
    """HTML-escape only. Safe for interpolation inside HTML element bodies/attrs."""
    return escape(text, quote=True)


def _html_inline(text: str) -> str:
    """HTML-escape and collapse whitespace for content inside inline HTML blocks."""
    escaped = _esc(" ".join(text.split()))
    return (
        escaped.replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace("(", "&#40;")
        .replace(")", "&#41;")
    )


def _md(text: str) -> str:
    """Escape for markdown interpolation: HTML-escape, neutralise md metacharacters,
    and collapse whitespace so block-level tokens cannot appear at line-start.

    Use for any user-controllable string flowing into the markdown download
    (callouts, source lines, salary reasoning, confidence rationale, growth
    actions). The HTML display path never calls this — it uses `_esc` /
    `_html_inline`.

    Newlines (and runs of whitespace) collapse to a single space so an
    LLM-controlled value like ``"ok\\n# Pwned"`` cannot inject a heading,
    list, table, or fenced code block. ``_failure_callout_md`` splits its
    input on newlines BEFORE calling ``_md`` per line, so multi-line failure
    messages are preserved through that path.
    """
    escaped = escape(text, quote=True).translate(_MD_ESCAPE)
    return " ".join(escaped.split())


def _segment_html(label: str, status: StageStatus, tooltip: str | None) -> str:
    title_attr = f' title="{_esc(tooltip)}"' if tooltip else ""
    return (
        f'<span class="gander-segment {status}" role="img" '
        f'aria-label="{_esc(label)}: {status}"{title_attr}></span>'
    )


def render_tracker(report: Report) -> str:
    """Render one progress bar with a screen-reader label for each step."""
    segments: list[str] = []
    for stage in REPORT_STAGE_NAMES:
        status = report.statuses[stage]
        tooltip: str | None = None
        if status == "failed":
            block = getattr(report, stage)
            if isinstance(block, StageFailure):
                tooltip = block.user_message
            else:
                # Schema doesn't enforce status<->block consistency: a "failed"
                # status with a populated block is legal but uninformative.
                # Surface the inconsistency even without a failure message.
                tooltip = "Stage marked failed but no failure message available."
        segments.append(_segment_html(_LABEL_BY_STAGE[stage], status, tooltip))
    return (
        '<div class="gander-tracker" role="group" aria-label="Pipeline progress">'
        f"{''.join(segments)}</div>"
    )


_LIMITS_HTML = (
    "<p>CV screening is classified as high-risk AI under the EU AI Act and is "
    "well documented to encode demographic bias. Read these results as "
    "<strong>candidate hypotheses to validate, not authoritative judgments.</strong></p>"
    "<ul>"
    "<li>PDF pages are sent unredacted to the model provider for transcription. "
    "Identifying details are redacted from the text before scoring.</li>"
    "<li>Some bias-encoding signals — school names, language patterns, employer "
    "prestige — cannot be fully removed without discarding legitimate signal, "
    "so they may still influence the result.</li>"
    "<li>This system is <strong>not validated for fairness across protected groups.</strong></li>"
    "</ul>"
)

_ABOUT_BANNER_MD = (
    "## About this report\n\n"
    "CV screening is classified as high-risk AI under the EU AI Act and is "
    "well documented to encode demographic bias. Read these results as "
    "**candidate hypotheses to validate, not authoritative judgments.**\n\n"
    "- PDF pages are sent unredacted to the model provider for transcription. "
    "Identifying details are redacted from the text before scoring.\n"
    "- Some bias-encoding signals — school names, language patterns, employer "
    "prestige — cannot be fully removed without discarding legitimate signal, "
    "so they may still influence the result.\n"
    "- This system is **not validated for fairness across protected groups.**"
)


def _failure_callout_md(failure: StageFailure) -> str:
    # Markdown blockquote; the warning glyph is literal U+26A0 per spec.
    # Every line of user_message is prefixed with `> ` so a multi-line message
    # cannot break out of the callout and inject headings/lists below it.
    lines = failure.user_message.splitlines() or [""]
    quoted = [f"> ⚠ {_md(lines[0])}"] + [f"> {_md(line)}" for line in lines[1:]]
    return "\n".join(quoted)


def _format_money(n: int) -> str:
    return f"{n:,}"


def _source_line(src: Source) -> str:
    snippet = _md(src.snippet)
    domain = _md(src.domain)
    url = _md(str(src.url))
    return f'- [{domain}]({url}): "{snippet}"'


def render_error(message: str) -> str:
    return f'<p class="gander-error" role="alert">{_esc(message)}</p>'


_HTML_COMPONENT_DISPLAY = {**_COMPONENT_DISPLAY, "soft_signals": "Soft skills"}


def _summary_score(report: Report, profile: Profile) -> str:
    score = report.score
    if isinstance(score, StageFailure):
        return render_error(score.user_message)
    if score is None:
        return '<p class="gander-meta">Scoring…</p>'

    band = " ".join((profile.seniority_band or "").split()).capitalize()
    level = f'<p class="gander-meta">{_esc(band)} level</p>' if band else ""
    dropped = "".join(
        f'<p class="gander-meta">{_HTML_COMPONENT_DISPLAY[name]} counted as 0</p>'
        for name in _COMPONENT_ORDER
        if name in score.dropped
    )
    return (
        '<p class="gander-figure">'
        f'<span class="gander-sr-only">{score.total} out of 100</span>'
        f'<span aria-hidden="true"><span class="gander-score">{score.total}</span> '
        "<small>of 100</small></span></p>"
        f"{level}{dropped}"
    )


def _row(label: str, value: int | str, body: str) -> str:
    """One line that opens to show its detail. `label` and `body` are already escaped."""
    value_html = f'<span class="gander-value">{_esc(str(value))}</span>' if value != "" else ""
    return (
        f'<details class="gander-row"><summary><span>{label}</span>{value_html}</summary>'
        f"<div>{body}</div></details>"
    )


def _summary_salary(report: Report) -> str:
    salary = report.salary
    if isinstance(salary, StageFailure):
        message = "Insufficient market data for this profile"
        detail = render_error(salary.user_message) if salary.user_message != message else ""
        return render_error(message) + '<p class="gander-meta">Confidence: Low</p>' + detail
    if salary is None:
        return '<p class="gander-meta">Searching for salaries…</p>'

    confidence = report.confidence
    tier = f" · {confidence.tier} confidence" if isinstance(confidence, Confidence) else ""
    return (
        '<p class="gander-figure">'
        f"{_format_money(salary.low)}–{_format_money(salary.high)} "
        f"<small>{_html_inline(salary.currency)}</small></p>"
        f'<p class="gander-meta">per {salary.period}{tier}</p>'
    )


def render_summary(report: Report) -> str:
    profile = report.profile
    if not isinstance(profile, Profile):
        return ""

    role = (profile.canonical_role or "").strip() or profile.detected_role.strip()
    location = (profile.detected_location or "").strip()
    heading = f"<h2>{_html_inline(role)}</h2>" if role else ""
    if role and location:
        heading += f'<p class="gander-meta">{_html_inline(location)}</p>'
    notices = "".join(
        f'<p class="gander-meta">{_html_inline(notice)}</p>' for notice in report.notices
    )
    return (
        '<section id="gander-summary" aria-label="CV summary" tabindex="-1">'
        f'{heading}<div class="gander-figures">'
        f"<div><h3>Score</h3>{_summary_score(report, profile)}</div>"
        f"<div><h3>Market salary</h3>{_summary_salary(report)}</div></div>"
        '<p class="gander-meta">These are estimates to check, not a verdict on the person.</p>'
        f"{notices}</section>"
    )


def render_score(report: Report) -> str:
    score = report.score
    if not isinstance(report.profile, Profile) or not isinstance(score, Score):
        return ""

    components: dict[str, Component] = {component.name: component for component in score.components}
    rows: list[str] = []
    for name in _COMPONENT_ORDER:
        component = components.get(name)
        if name in score.dropped:
            value = 0
            body = "<p>Counted as 0, because no quote in the CV could be matched to it.</p>"
        elif component is not None:
            value = component.score_0_100
            anchor = component.anchor
            cite = f" <cite>— {_html_inline(anchor.section)}</cite>" if anchor.section else ""
            body = (
                f"<p>{_html_inline(component.justification)}</p>"
                f"<blockquote>“{_html_inline(anchor.quote)}”{cite}</blockquote>"
            )
        else:
            continue
        weight = int(COMPONENT_WEIGHTS[name] * 100)
        body += f'<p class="gander-meta">Counts for {weight}% of the score.</p>'
        rows.append(_row(_HTML_COMPONENT_DISPLAY[name], value, body))
    return f"<section><h2>How the score adds up</h2>{''.join(rows)}</section>"


def render_salary(report: Report) -> str:
    salary = report.salary
    if not isinstance(report.profile, Profile) or not isinstance(salary, SalaryEstimate):
        return ""

    confidence = report.confidence
    error = ""
    why = f"<p>{_html_inline(salary.reasoning)}</p>"
    if isinstance(confidence, Confidence):
        why += (
            f"<p><strong>{confidence.tier} confidence.</strong> "
            f"{_html_inline(confidence.rationale)}</p>"
        )
    elif isinstance(confidence, StageFailure):
        error = render_error(confidence.user_message)
    else:
        why += '<p class="gander-meta">Checking how reliable this range is…</p>'
    sources = "".join(
        f'<p><a href="{_esc(str(source.url))}" target="_blank" rel="noopener noreferrer">'
        f"{_html_inline(source.domain)}</a><br>{_html_inline(source.snippet)}</p>"
        for source in salary.sources
    )
    return (
        "<section><h2>Where the salary comes from</h2>"
        f"<div>{error}</div>{_row('How it was estimated', '', why)}"
        f"{_row('Sources', len(salary.sources), sources)}</section>"
    )


def render_plan(report: Report) -> str:
    growth = report.growth
    if not isinstance(report.profile, Profile) or growth is None:
        return ""

    if isinstance(growth, StageFailure):
        body = render_error(growth.user_message)
    else:
        body = (
            "".join(
                _row(
                    _html_inline(action.what),
                    f"{action.time_horizon_months} months",
                    f"<p>{_html_inline(action.mechanism)}</p>",
                )
                for action in growth
            )
            or '<p class="gander-meta">No actions.</p>'
        )
    return f'<section class="gander-plan"><h2>Steps toward a 30% raise</h2>{body}</section>'


def render_closing(report: Report) -> str:
    if not isinstance(report.profile, Profile) or any(
        status in ("pending", "running") for status in report.statuses.values()
    ):
        return ""

    return _row(
        "Limits and run details",
        "",
        f"{_LIMITS_HTML}"
        f"<p>Total cost: ${report.total_cost_usd:.4f} · "
        f"LLM time (sum): {report.total_latency_ms:,} ms · "
        f"Total elapsed: {report.wall_clock_ms:,} ms</p>"
        "<p>LLM time can exceed total elapsed when provider calls run in parallel.</p>",
    )


REPORT_SECTIONS = (render_summary, render_score, render_salary, render_plan)


# --------------------------------------------------------------------------- #
# Markdown serializer (portable text archive for the download button).
# --------------------------------------------------------------------------- #


def _score_section_md(score: Score | StageFailure | None, seniority_band: str | None = None) -> str:
    if score is None:
        return ""
    if isinstance(score, StageFailure):
        return "## Score\n\n" + _failure_callout_md(score)

    by_name: dict[str, Component] = {c.name: c for c in score.components}
    surviving = [n for n in _COMPONENT_ORDER if n in by_name]

    band_text = " ".join(seniority_band.split()) if seniority_band else ""
    band = f" ({_md(band_text)})" if band_text else ""
    parts = [f"## Score: {score.total}/100{band}"]
    for name in surviving:
        comp = by_name[name]
        cite = f" — {_md(comp.anchor.section)}" if comp.anchor.section else ""
        parts.append(
            f"### {_COMPONENT_DISPLAY[name]} — {comp.score_0_100}/100\n\n"
            f"{_md(comp.justification)}\n\n"
            f'> "{_md(comp.anchor.quote)}"{cite}'
        )
    body = "\n\n".join(parts)
    if score.dropped:
        names = ", ".join(_COMPONENT_DISPLAY[n] for n in score.dropped)
        body += (
            f"\n\n_Note: {len(score.dropped)} component(s) dropped ({names}): "
            "no anchor verified against CV text._"
        )
    return body


def _salary_context_line_md(role: str | None, location: str | None) -> str:
    """Markdown analogue of `_salary_context_line` (P2.2 download parity).

    Emits an italic `_role · market_` caption above the range so the portable
    archive names the role/market the estimate is anchored to, matching the HTML
    display. Both values are LLM-derived → `_md`. Degrades gracefully: no role →
    no caption; role but no location → role only.
    """
    role_text = _md(role) if role and role.strip() else ""
    if not role_text:
        return ""
    location_text = _md(location) if location and location.strip() else ""
    body = f"{role_text} · {location_text}" if location_text else role_text
    return f"_{body}_"


def _salary_section_md(
    salary: SalaryEstimate | StageFailure | None,
    role: str | None = None,
    location: str | None = None,
) -> str:
    if salary is None:
        return ""
    if isinstance(salary, StageFailure):
        return "## Salary\n\n" + _failure_callout_md(salary)

    context_line = _salary_context_line_md(role, location)
    caption = f"{context_line}\n\n" if context_line else ""
    range_line = (
        f"**{_format_money(salary.low)} – {_format_money(salary.high)} "
        f"{_md(salary.currency)} / {salary.period}**"
    )
    sources_md = "\n".join(_source_line(s) for s in salary.sources) or "_(no sources)_"
    return (
        f"## Salary\n\n{caption}{range_line}\n\n{_md(salary.reasoning)}\n\n"
        f"### Sources\n\n{sources_md}"
    )


def _confidence_section_md(conf: Confidence | StageFailure | None) -> str:
    if conf is None:
        return ""
    if isinstance(conf, StageFailure):
        return "## Confidence\n\n" + _failure_callout_md(conf)
    badge = _CONFIDENCE_BADGE[conf.tier]
    return f"## Confidence\n\n**{badge}**\n\n{_md(conf.rationale)}"


def _growth_section_md(growth: list[GrowthAction] | StageFailure | None) -> str:
    if growth is None:
        return ""
    if isinstance(growth, StageFailure):
        return "## Plan\n\n" + _failure_callout_md(growth)
    if not growth:
        return "## Plan\n\n_(no actions)_"
    items: list[str] = []
    for i, action in enumerate(growth, 1):
        items.append(
            f"{i}. **{_md(action.what)}** _({action.time_horizon_months} months)_\n\n"
            f"   {_md(action.mechanism)}"
        )
    return "## Plan\n\n" + "\n\n".join(items)


def _footer_md(report: Report) -> str:
    weight_rows = "\n".join(
        f"- **{_COMPONENT_DISPLAY[name]}**: {int(weight * 100)}%"
        for name, weight in COMPONENT_WEIGHTS.items()
    )
    totals_line = (
        f"_Total cost: ${report.total_cost_usd:.4f} · "
        f"LLM time (sum): {report.total_latency_ms:,} ms · "
        f"Total elapsed: {report.wall_clock_ms:,} ms_"
    )
    notices = "".join(f"{_md(notice)}\n\n" for notice in report.notices)
    return (
        notices + "## How is this scored?\n\n"
        "Component weights:\n\n"
        f"{weight_rows}\n\n"
        f"{totals_line}\n\n"
        "_LLM time can exceed total elapsed when provider calls run in parallel._"
    )


def render_markdown(report: Report) -> str:
    """Render the report as a clean, portable markdown archive (download button).

    Shares the on-screen report's source data, but emits plain
    markdown (headings, `**bold**`, `-` lists, `>` blockquotes) with every
    user-controllable string routed through `_md`. No grid/cards — this is the
    text archive, independent of the on-screen HTML.
    """
    if report.profile is None:
        return ""
    if isinstance(report.profile, StageFailure):
        return _failure_callout_md(report.profile)

    # Use the summary's caption anchor: blank canonical_role falls back to
    # detected_role so the markdown salary caption matches the HTML display.
    salary_role = (report.profile.canonical_role or "").strip() or report.profile.detected_role
    sections = [
        _score_section_md(report.score, report.profile.seniority_band),
        _salary_section_md(
            report.salary,
            role=salary_role,
            location=report.profile.detected_location,
        ),
        _confidence_section_md(report.confidence),
        _growth_section_md(report.growth),
        _ABOUT_BANNER_MD,
        _footer_md(report),
    ]
    return "\n\n".join(s for s in sections if s)
