"""Tests for the report-download artifact lifecycle in `app._write_report_md`.

Importing `app` builds the Gradio Blocks and runs the module-scope `check_env()`
gate, so the skip flag is set *before* the import. No unit test imports `app`
otherwise, so this file owns that coupling.
"""

from __future__ import annotations

import os

os.environ.setdefault("GANDER_SKIP_ENV_CHECK", "1")

from collections.abc import AsyncIterator  # noqa: E402
from pathlib import Path  # noqa: E402

import app  # noqa: E402
import pytest  # noqa: E402

from gander.errors import StageFailure  # noqa: E402
from gander.schemas import REPORT_STAGE_NAMES, Report, StageStatus  # noqa: E402

pytestmark = pytest.mark.fast


def test_write_report_md_roundtrips_body(monkeypatch: pytest.MonkeyPatch) -> None:
    # The artifact holds exactly the pre-rendered body it was handed — no
    # re-render — so the download matches what streamed on screen.
    monkeypatch.setattr(app, "_last_report_path", None)
    path = app._write_report_md("# Report\n\nbody text")
    try:
        assert Path(path).read_text(encoding="utf-8") == "# Report\n\nbody text"
        assert path.endswith(".md")
    finally:
        Path(path).unlink(missing_ok=True)


def test_write_report_md_unlinks_previous_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    # /tmp must not grow one file per run: writing a new artifact unlinks the
    # prior one, while the just-written file survives for the download click.
    monkeypatch.setattr(app, "_last_report_path", None)
    first = app._write_report_md("first")
    assert Path(first).exists()
    second = app._write_report_md("second")
    try:
        assert not Path(first).exists()  # previous cleaned up
        assert Path(second).read_text(encoding="utf-8") == "second"  # current intact
    finally:
        Path(second).unlink(missing_ok=True)


def test_write_report_md_survives_unlinkable_previous(monkeypatch: pytest.MonkeyPatch) -> None:
    # Best-effort cleanup: if the prior path is already gone, the new write still
    # succeeds (the OSError from unlink is swallowed, not propagated).
    monkeypatch.setattr(app, "_last_report_path", "/nonexistent/gander-report-gone.md")
    path = app._write_report_md("body")
    try:
        assert Path(path).read_text(encoding="utf-8") == "body"
    finally:
        Path(path).unlink(missing_ok=True)


def test_uploads_are_swept_within_the_promised_hour() -> None:
    # The page says "Uploads are deleted within an hour": worst case is a file
    # that just missed the age cut-off and waits one more sweep.
    frequency, age = app.demo.delete_cache
    assert 0 < frequency + age <= 3600


@pytest.mark.parametrize("redacted_text", ["", "redacted"])
async def test_profile_or_file_failure_replaces_working_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, redacted_text: str
) -> None:
    upload = tmp_path / "cv.pdf"
    upload.write_bytes(b"stub upload")
    message = (
        "Could not generate this section reliably"
        if redacted_text
        else "Unable to read this file. Please upload a valid PDF or DOCX."
    )

    async def failed_pipeline(file_bytes: bytes, filename: str) -> AsyncIterator[Report]:
        statuses: dict[app.StageName, StageStatus] = dict.fromkeys(REPORT_STAGE_NAMES, "pending")
        yield Report(statuses=statuses)
        statuses["profile"] = "failed"
        yield Report(
            profile=StageFailure(stage="profile", user_message=message),
            statuses=statuses,
            redacted_cv_text=redacted_text,
        )

    monkeypatch.setattr(app, "pipeline_run", failed_pipeline)
    updates = [update async for update in app.handle(str(upload))]

    assert "Reading the CV" in updates[0][app.progress]
    final = updates[-1]
    assert f'role="alert">{message}' in final[app.notice]
    assert final[app.progress] == ""
    assert final[app.download_btn] is None
    if redacted_text:
        assert 'data-state="ready"' in final[app.state]
        assert final[app.file_in] == app.gr.skip()
    else:
        assert 'data-state="start"' in final[app.state]
        assert final[app.file_in] is None


@pytest.mark.parametrize(
    ("running", "redacted", "expected"),
    [
        (("profile",), "", "Reading the CV"),
        (("profile",), "redacted", "Finding role and location"),
        (("score", "salary"), "", "Scoring the CV and searching for salaries"),
        (("score",), "", "Scoring the CV"),
        (("salary",), "", "Searching for salaries"),
        (("confidence", "growth"), "", "Checking the salary data and writing the plan"),
        (("confidence",), "", "Checking the salary data"),
        (("growth",), "", "Writing the plan"),
        ((), "", "Finishing the report"),
    ],
)
def test_progress_uses_running_stages(
    running: tuple[app.StageName, ...], redacted: str, expected: str
) -> None:
    report = Report(
        statuses={
            stage: "running" if stage in running else "failed" if stage == "score" else "done"
            for stage in REPORT_STAGE_NAMES
        },
        redacted_cv_text=redacted,
    )
    assert app.progress_text(report) == expected


def test_pending_phase_does_not_announce_completion() -> None:
    pending: dict[app.StageName, StageStatus] = dict.fromkeys(REPORT_STAGE_NAMES, "pending")
    assert app.progress_text(Report(statuses=pending)) is None
    pending["profile"] = "done"
    assert app.progress_text(Report(statuses=pending)) is None
