"""Gradio upload, analysis states, and streaming report."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import tempfile
import traceback
from collections.abc import AsyncIterator
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import quote

import gradio as gr
from gradio.routes import templates
from jinja2 import ChoiceLoader, DictLoader

from gander.errors import StageFailure
from gander.ingest import CORRUPT_MSG, PROVIDER_ERROR_MSG, UNKNOWN_MSG
from gander.llm import check_env
from gander.pipeline import run as pipeline_run
from gander.report import (
    REPORT_SECTIONS,
    _esc,
    render_closing,
    render_error,
    render_markdown,
    render_tracker,
)
from gander.schemas import REPORT_STAGE_NAMES, Profile, Report, StageName

_THEME = gr.themes.Default(
    font=[gr.themes.Font("Instrument Sans"), "Helvetica Neue", "Arial", "sans-serif"]
).set(
    body_background_fill="var(--g-page)",
    body_background_fill_dark="var(--g-page)",
    body_text_color="var(--g-fg)",
    body_text_color_dark="var(--g-fg)",
    button_primary_background_fill="var(--g-fg)",
    button_primary_background_fill_dark="var(--g-fg)",
    button_primary_background_fill_hover="var(--g-fg-muted)",
    button_primary_background_fill_hover_dark="var(--g-fg-muted)",
    button_primary_border_color="var(--g-fg)",
    button_primary_border_color_dark="var(--g-fg)",
    button_primary_border_color_hover="var(--g-fg-muted)",
    button_primary_border_color_hover_dark="var(--g-fg-muted)",
    button_primary_text_color="var(--g-page)",
    button_primary_text_color_dark="var(--g-page)",
    button_secondary_text_color="var(--g-fg)",
    button_secondary_text_color_dark="var(--g-fg)",
    error_background_fill="var(--g-raised)",
    error_background_fill_dark="var(--g-raised)",
    error_border_color="var(--g-signal)",
    error_border_color_dark="var(--g-signal)",
    error_text_color="var(--g-fg)",
    error_text_color_dark="var(--g-fg)",
    error_icon_color="var(--g-fg)",
    error_icon_color_dark="var(--g-fg)",
)
_FONT_DIR = Path(str(files("gander").joinpath("fonts")))
gr.set_static_paths([_FONT_DIR])
_FONT_URL = f"/gradio_api/file={quote(_FONT_DIR.as_posix())}"
_LATIN = "U+0000-00FF,U+0131,U+0152-0153,U+2000-206F,U+20AC,U+2122"
_LATIN_EXT = "U+0100-02BA,U+1E00-1E9F"
_FONT_CSS = "".join(
    f'@font-face{{font-family:"{family}";{traits};font-display:swap;unicode-range:{chars};'
    f'src:url("{_FONT_URL}/{family.replace(" ", "")}-{subset}.woff2") format("woff2")}}'
    for family, traits in (
        ("Instrument Sans", "font-weight:400 700;font-stretch:75% 100%"),
        ("Instrument Serif", "font-style:italic;font-weight:400"),
    )
    for subset, chars in (("latin", _LATIN), ("latin-ext", _LATIN_EXT))
)
LAUNCH_KWARGS: dict[str, Any] = {
    "theme": _THEME,
    "css": _FONT_CSS + files("gander").joinpath("ui.css").read_text(encoding="utf-8"),
    "favicon_path": str(files("gander").joinpath("favicon.png")),
    "footer_links": [],
    "max_file_size": "10mb",
}

# Gradio 6.14's page templates add Google Fonts preconnects and a CDN script
# for iframe resizing independently of the theme. Keep the standalone page local.
_EXTERNAL_TAGS = re.compile(
    r'<link\s+rel="preconnect"\s+href="https://fonts\.(?:googleapis|gstatic)\.com"[^>]*>\s*'
    r'|<script\s+src="https://cdnjs\.cloudflare\.com/ajax/libs/iframe-resizer/'
    r'[^"]+"[^>]*></script>\s*'
)
_TEMPLATE_LOADER = templates.env.loader
if _TEMPLATE_LOADER is not None:
    templates.env.loader = ChoiceLoader(
        [
            DictLoader(
                {
                    name: _EXTERNAL_TAGS.sub(
                        "", _TEMPLATE_LOADER.get_source(templates.env, name)[0]
                    )
                    for name in ("frontend/index.html", "frontend/share.html")
                }
            ),
            _TEMPLATE_LOADER,
        ]
    )


# Best-effort handle to the previous run's download artifact. Each completed run
# writes a temp .md that must outlive `_write_report_md` (Gradio streams it from
# disk on the download click), so it can't be auto-deleted; without cleanup /tmp
# would grow one file per run on a long-lived server. We unlink the PRIOR path
# when writing a new one — the file for the run that just finished is always
# intact. This is process-wide state: on the rare concurrent-session path a
# second run can unlink a file the first user hasn't downloaded yet, which is
# acceptable for a no-persistence prototype.
_last_report_path: str | None = None


def _write_report_md(body: str) -> str:
    """Materialize the already-rendered report `body` to a temp .md file.

    Takes the completed run's Markdown, generated once from the final report.
    `delete=False` because Gradio's DownloadButton streams the file from disk
    after this returns. May raise OSError (disk full, read-only temp dir); the
    caller degrades to no-download rather than letting it break completion.
    """
    global _last_report_path
    previous = _last_report_path
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".md", prefix="gander-report-", delete=False, encoding="utf-8"
    ) as handle:
        handle.write(body)
        path = handle.name
    _last_report_path = path
    if previous is not None:
        # Best-effort reap of the prior run's temp file — already gone / a
        # read-only temp dir is not worth failing the new download over.
        with contextlib.suppress(OSError):
            os.unlink(previous)
    return path


_BRAND_HTML = """
<div class="gander-brand">
  <svg xmlns="http://www.w3.org/2000/svg" viewBox="9 3 53 58" fill="currentColor"
       aria-hidden="true">
    <path fill="var(--g-signal)" d="M38 11H44Q54 11.5 62 18.5Q54 24.5 38 24Z"/>
    <path fill-rule="evenodd"
          d="M45 20V42C45 54 37 61 26 61C18.5 61 13 58.5 9 54L15 47.5C18 50.5 21.5 52 26 52
             C32 52 36 48.5 36 42V35.5C33 37.3 30 38 27 38A17 17 0 1 1 45 20Z
             M29 23A4 4 0 1 0 29 15A4 4 0 0 0 29 23Z"/>
  </svg>
  <span>Gander</span>
</div>
"""
_INTRO_HTML = """
<h1>Check a CV</h1>
<p class="gander-lead">A score, a salary range and a growth plan, usually in under a minute.</p>
"""


_PRIVACY_HTML = (
    "<p>Choosing a file uploads it. PDF pages go to OpenRouter unredacted. "
    "Uploads are deleted within an hour.</p>"
    "<details><summary>Where the CV goes</summary><ul>"
    "<li>PDF pages go to OpenRouter as unredacted images, to be transcribed.</li>"
    "<li>The CV text is redacted, then goes to OpenRouter for analysis.</li>"
    "<li>Web search engines receive the detected role and market to find salaries. "
    "Queries may also include the detected city.</li>"
    "<li>Choosing a file uploads it to Gander. Uploads are deleted within an hour.</li></ul>"
    "</details>"
)

_STARTING = "Starting. This can take longer when Gander is busy."
_READING = "Reading the CV"
_CANCELLED = "Analysis cancelled. The partial report was discarded."
_PROGRESS_TEXT: dict[tuple[StageName, ...], str] = {
    ("score", "salary"): "Scoring the CV and searching for salaries",
    ("score",): "Scoring the CV",
    ("salary",): "Searching for salaries",
    ("confidence", "growth"): "Checking the salary data and writing the plan",
    ("confidence",): "Checking the salary data",
    ("growth",): "Writing the plan",
}

# The state marker stays mounted across updates. Remember focus before the
# state change and move it only if that control has disappeared.
_STATE_JS = """
let focused = document.activeElement;
document.addEventListener("focusin", (event) => { focused = event.target; });
document.addEventListener("pointerdown", (event) => {
    if (!focused?.contains(event.target)) focused = null;
});
watch("value", () => {
    const next = element.querySelector("[data-state]")?.dataset.state;
    const source = focused;
    const upload = '#gander-file button[aria-label^="Click to upload"]';
    const target = {
        running: { "gander-analyze": "#gander-cancel", "gander-retry": "#gander-cancel" },
        ready: { "gander-cancel": "#gander-analyze" },
        start: { "gander-again": upload, "gander-cancel": upload },
        done: { "gander-cancel": "#gander-summary" },
    }[next]?.[source?.id];
    if (!target) return;
    requestAnimationFrame(() => {
        if (source.getClientRects().length === 0 &&
            [document.body, source].includes(document.activeElement)) {
            document.querySelector(target)?.focus({ preventScroll: true });
        }
    });
});
"""


# Gradio patches attributes on incoming HTML, including the native open state.
# Remember it on the existing nodes, so a reset starts with closed rows again.
_ROWS_JS = """
const openRows = new WeakSet();
element.addEventListener("toggle", ({ target }) => {
    if (!(target instanceof HTMLDetailsElement)) return;
    if (target.open) openRows.add(target);
    else openRows.delete(target);
}, true);
watch("value", () => {
    for (const row of element.querySelectorAll("details")) {
        if (openRows.has(row)) row.open = true;
    }
});
"""


def _state(name: str, *, retry: bool = False, download: bool = False) -> str:
    report = " data-report" if name in ("running", "done") else ""
    controls = (" data-retry" if retry else "") + (" data-download" if download else "")
    return f'<i hidden data-state="{name}"{report}{controls}></i>'


def progress_text(report: Report) -> str | None:
    if report.statuses["profile"] == "running":
        return "Finding role and location" if report.redacted_cv_text else _READING
    running = tuple(stage for stage in REPORT_STAGE_NAMES if report.statuses[stage] == "running")
    if any(status == "pending" for status in report.statuses.values()) and not running:
        # The pipeline yields between the end of one phase and the start of the next.
        return None
    return _PROGRESS_TEXT.get(running, "Finishing the report")


def _render_progress(filename: str, message: str, report: Report) -> str:
    timing = "" if message == _STARTING else ". Usually takes under a minute."
    return (
        f"<section><h2>Analyzing {_esc(filename)}</h2>{render_tracker(report)}"
        f'<p class="gander-meta">{message}{timing}</p></section>'
    )


# Keyless test and tooling imports opt out of the module-level deploy check.
if os.environ.get("GANDER_SKIP_ENV_CHECK") != "1":
    check_env()


# Sweep every 10 min and drop files older than 50 min, as promised on the page.
with gr.Blocks(title="Gander · CV analysis", delete_cache=(600, 3000)) as demo:
    with gr.Column(elem_id="gander-app"):
        gr.HTML(_BRAND_HTML, elem_classes="gander-copy")
        state = gr.HTML(_state("start"), elem_id="gander-state", js_on_load=_STATE_JS)
        # Keep the live node mounted while its text changes.
        gr.HTML(
            '<p id="gander-live" role="status" aria-live="polite" aria-atomic="true"></p>',
            elem_classes="gander-sr-only",
        )
        announcement = gr.HTML(
            "",
            elem_id="gander-announcement",
            html_template="",
            js_on_load="""
                watch("value", () => {
                    document.querySelector("#gander-live").textContent = props.value;
                });
            """,
        )
        gr.HTML(_INTRO_HTML, elem_classes=["gander-copy", "on-setup"])
        notice = gr.HTML(
            "", elem_id="gander-notice", elem_classes=["gander-copy", "on-setup", "gander-optional"]
        )
        file_in = gr.File(
            file_types=[".pdf", ".docx"],
            label="CV file",
            show_label=False,
            type="filepath",
            height=176,
            elem_id="gander-file",
            elem_classes="on-setup",
        )
        run_btn = gr.Button(
            "Analyze CV", variant="primary", elem_id="gander-analyze", elem_classes="gander-button"
        )
        gr.HTML(_PRIVACY_HTML, elem_classes=["gander-copy", "on-setup", "gander-privacy"])
        progress = gr.HTML(
            "", elem_id="gander-progress", elem_classes=["gander-copy", "on-running"]
        )
        cancel_btn = gr.Button(
            "Cancel", elem_id="gander-cancel", elem_classes=["gander-button", "on-running"]
        )

        gr.HTML("<h1>CV report</h1>", elem_classes=["gander-sr-only", "on-done"])
        summary = gr.HTML("", elem_classes=["gander-copy", "on-report", "gander-optional"])
        with gr.Row(elem_classes=["gander-actions", "on-done"]):
            download_btn = gr.DownloadButton(
                "Download report",
                variant="primary",
                elem_id="gander-download",
                elem_classes="gander-button",
            )
            again_btn = gr.Button(
                "Analyze another CV", elem_id="gander-again", elem_classes="gander-button"
            )
            retry_btn = gr.Button("Try again", elem_id="gander-retry", elem_classes="gander-button")

        sections = {summary: REPORT_SECTIONS[0]} | {
            gr.HTML(
                "",
                elem_classes=["gander-copy", "on-report", "gander-optional"],
                js_on_load=_ROWS_JS,
            ): render
            for render in REPORT_SECTIONS[1:]
        }
        closing = gr.HTML("", elem_classes=["gander-copy", "on-done"])
    outputs = [state, notice, progress, announcement, download_btn, *sections, closing, file_in]

    def _reset(name: str) -> dict[Any, Any]:
        return {
            state: _state(name),
            notice: "",
            progress: "",
            announcement: "",
            download_btn: None,
            closing: "",
            **dict.fromkeys(sections, ""),
        }

    def _on_start(file_path: str | None) -> dict[Any, Any]:
        if not file_path:
            return _reset("start")
        pending = Report(statuses={stage: "pending" for stage in REPORT_STAGE_NAMES})
        return {
            **_reset("running"),
            progress: _render_progress(Path(file_path).name, _STARTING, pending),
            announcement: _STARTING,
        }

    async def handle(file_path: str | None) -> AsyncIterator[dict[Any, Any]]:
        if not file_path:
            yield {**_reset("start"), notice: render_error("Select a CV first.")}
            return

        filename = Path(file_path).name
        reading = Report(statuses={stage: "pending" for stage in REPORT_STAGE_NAMES})
        reading.statuses["profile"] = "running"
        message = _READING
        previous = {
            progress: _render_progress(filename, message, reading),
            announcement: message,
            **dict.fromkeys(sections, ""),
        }
        yield previous
        try:
            file_bytes = await asyncio.to_thread(Path(file_path).read_bytes)
        except OSError:
            yield {
                **_reset("start"),
                notice: render_error(UNKNOWN_MSG),
                file_in: None,
            }
            return

        last_report: Report | None = None
        try:
            async for report in pipeline_run(file_bytes, filename):
                last_report = report
                if (
                    isinstance(report.profile, StageFailure)
                    or report.statuses["profile"] == "pending"
                ):
                    continue

                message = progress_text(report) or message
                current = {
                    progress: _render_progress(filename, message, report),
                    announcement: message,
                    **{block: render(report) for block, render in sections.items()},
                }
                # Gradio skips outputs absent from a component-keyed dict.
                updates = {
                    block: html for block, html in current.items() if html != previous[block]
                }
                if updates:
                    yield updates
                previous = current

            if last_report is None or not isinstance(last_report.profile, (Profile, StageFailure)):
                raise RuntimeError("The pipeline ended before producing a profile.")
        except Exception:
            yield {
                **_reset("ready"),
                notice: render_error(
                    "Something went wrong. Your file is still here, so you can try again."
                ),
            }
            traceback.print_exc()
            # Gradio only clears a generator's diff state when it finishes normally.
            return

        if isinstance(last_report.profile, StageFailure):
            error = last_report.profile.user_message
            keep_file = bool(last_report.redacted_cv_text) or error == PROVIDER_ERROR_MSG
            yield {
                **_reset("ready" if keep_file else "start"),
                notice: render_error(UNKNOWN_MSG if error == CORRUPT_MSG else error),
                file_in: gr.skip() if keep_file else None,
            }
            return

        download: str | None = None
        with contextlib.suppress(OSError):
            download = _write_report_md(render_markdown(last_report))
        yield {
            state: _state(
                "done",
                retry="failed" in last_report.statuses.values(),
                download=download is not None,
            ),
            announcement: "Report ready",
            progress: "",
            download_btn: download,
            closing: render_closing(last_report),
        }

    start_event = gr.on(
        [run_btn.click, retry_btn.click],
        _on_start,
        file_in,
        outputs,
        queue=False,
        show_progress="hidden",
    )
    run_event = start_event.success(
        handle, file_in, outputs, show_progress="hidden", show_progress_on=progress
    )
    # Gradio reports cancellation as a failure too. Only restore the layout
    # here, leaving the Cancel or upload handler's message alone.
    for event in (start_event, run_event):
        event.failure(
            lambda path: _state("ready" if path else "start"),
            file_in,
            state,
            queue=False,
            show_progress="hidden",
        )

    def _on_cancel() -> dict[Any, Any]:
        return {
            **_reset("ready"),
            notice: f'<p class="gander-meta">{_CANCELLED}</p>',
            announcement: _CANCELLED,
        }

    cancel_btn.click(
        _on_cancel, outputs=outputs, cancels=[run_event], queue=False, show_progress="hidden"
    )
    again_btn.click(
        lambda: {**_reset("start"), file_in: None},
        outputs=outputs,
        queue=False,
        show_progress="hidden",
    )
    gr.on(
        [file_in.upload, file_in.clear],
        lambda path: _reset("ready" if path else "start"),
        file_in,
        outputs,
        cancels=[run_event],
        queue=False,
        show_progress="hidden",
    )


if __name__ == "__main__":
    demo.queue(max_size=4, default_concurrency_limit=2).launch(**LAUNCH_KWARGS)
