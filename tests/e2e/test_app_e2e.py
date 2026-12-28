"""Browser coverage for the Gander upload, streaming, and report workflow."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from importlib.resources import files
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Browser, Locator, Page, Response, expect

from gander import ingest, pipeline
from gander.errors import StageFailure
from gander.schemas import REPORT_STAGE_NAMES, Report
from tests._fakes import (
    _LONG_EVIDENCE_QUOTE,
    fake_confidence,
    fake_salary,
    fake_score,
)

pytestmark = pytest.mark.e2e

_STREAM_TIMEOUT = 10_000
_BAD_FILE = "Unable to read this file. Please upload a valid PDF or DOCX."
_SCANNED_FILE = "This appears to be a scanned PDF. Text-based PDFs and DOCX are required."
_MODEL_ERROR = "Could not generate this section reliably"
_CANCELLED = "Analysis cancelled. The partial report was discarded."
_STARTING = "Starting. This can take longer when Gander is busy."


def _button(page: Page, name: str) -> Locator:
    return page.get_by_role("button", name=name, exact=True)


def _row(page: Page, label: str) -> Locator:
    summary = page.locator("summary").filter(has=page.get_by_text(label, exact=True))
    return page.locator("details.gander-row").filter(has=summary)


def _upload(page: Page, url: str, file: Path | dict) -> None:
    page.goto(url)
    page.locator("input[type=file]").set_input_files(str(file) if isinstance(file, Path) else file)
    expect(_button(page, "Analyze CV")).to_be_visible(timeout=_STREAM_TIMEOUT)


def _finish(page: Page, url: str, file: Path) -> None:
    _upload(page, url, file)
    _button(page, "Analyze CV").click()
    expect(_button(page, "Analyze another CV")).to_be_visible(timeout=_STREAM_TIMEOUT)


async def _wait(gate: Event) -> None:
    while not gate.is_set():
        await asyncio.sleep(0.01)


def test_page_loads_and_analyze_is_gated(
    page: Page, live_app_url: str, cv_fixture_path: Path
) -> None:
    page.goto(live_app_url)
    heading = "Check a CV"
    expect(page.get_by_role("heading", name=heading, level=1)).to_be_visible()
    expect(page.locator(".gander-brand")).to_have_text("Gander")
    icon = page.request.get(f"{live_app_url}/favicon.ico").body()
    assert icon == files("gander").joinpath("favicon.png").read_bytes()
    expect(
        page.get_by_text("A score, a salary range and a growth plan", exact=False)
    ).to_be_visible()
    expect(page.locator("input[type=file]")).to_be_attached()
    expect(_button(page, "Analyze CV")).to_be_hidden()
    privacy = page.get_by_text(
        "Choosing a file uploads it. PDF pages go to OpenRouter unredacted. "
        "Uploads are deleted within an hour.",
        exact=True,
    )
    expect(privacy).to_be_in_viewport()
    privacy_toggle = page.locator("summary", has_text="Where the CV goes")
    disclosure = page.get_by_text("Choosing a file uploads it to Gander.", exact=False)
    expect(disclosure).to_be_hidden()
    privacy_toggle.click()
    expect(disclosure).to_be_visible()
    privacy_toggle.click()
    assert page.get_by_role("contentinfo").count() == 0

    page.locator("input[type=file]").set_input_files(str(cv_fixture_path))
    analyze = _button(page, "Analyze CV")
    expect(analyze).to_be_visible(timeout=_STREAM_TIMEOUT)
    expect(analyze).to_be_enabled()
    expect(privacy).to_be_in_viewport()
    expect(page.locator("#gander-file a[download]")).to_be_hidden()

    upload_box = page.locator("#gander-file").bounding_box()
    analyze_box = analyze.bounding_box()
    assert upload_box is not None and analyze_box is not None
    assert analyze_box["height"] >= 44
    assert analyze_box["width"] < upload_box["width"]
    assert analyze.evaluate("el => getComputedStyle(el).paddingInlineStart") == "20px"
    assert analyze_box["x"] == pytest.approx(upload_box["x"], abs=1)
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 844})
        upload_box = page.locator("#gander-file").bounding_box()
        analyze_box = analyze.bounding_box()
        assert upload_box is not None and analyze_box is not None
        assert analyze_box["width"] == pytest.approx(upload_box["width"], abs=1)
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        expect(privacy).to_be_in_viewport(ratio=1)

    _button(page, "Clear").click()
    expect(analyze).to_be_hidden()
    expect(page.locator("input[type=file]")).to_be_attached()


def test_instrument_fonts_load_with_only_local_requests(page: Page, live_app_url: str) -> None:
    request_urls: list[str] = []
    responses: list[Response] = []
    page.on("request", lambda request: request_urls.append(request.url))
    page.on("response", lambda response: responses.append(response))
    page.goto(live_app_url)
    expect(page.get_by_role("heading", name="Check a CV")).to_be_visible()
    fonts = page.evaluate(
        """async () => {
            const faces = await Promise.all([
                document.fonts.load('400 17px "Instrument Sans"', 'Gander č'),
                document.fonts.load('italic 400 25px "Instrument Serif"', 'Gander č')
            ]);
            await document.fonts.ready;
            return faces.flat().map(face => [face.family, face.status]);
        }"""
    )
    assert fonts == [["Instrument Sans", "loaded"]] * 2 + [["Instrument Serif", "loaded"]] * 2
    origin = urlsplit(live_app_url).netloc
    assert not [url for url in request_urls if urlsplit(url).netloc != origin]
    for link in page.locator('link[rel="preconnect"], link[rel="dns-prefetch"]').all():
        assert urlsplit(link.get_attribute("href") or "").netloc in ("", origin)
    font_responses = {
        response.url.rsplit("/", 1)[-1]: response
        for response in responses
        if response.request.resource_type == "font"
    }
    assert font_responses.keys() == {
        f"Instrument{family}-{subset}.woff2"
        for family in ("Sans", "Serif")
        for subset in ("latin", "latin-ext")
    }
    for response in font_responses.values():
        assert response.status == 200
        assert response.body().startswith(b"wOF2")


def test_finished_report_and_markdown_download(
    page: Page, live_app_url: str, cv_fixture_path: Path
) -> None:
    _finish(page, live_app_url, cv_fixture_path)

    expect(page.get_by_role("heading", name="CV report", level=1)).to_be_attached()
    expect(page.get_by_role("heading", name="Check a CV")).to_be_hidden()
    expect(page.locator(".gander-brand")).to_have_text("Gander")
    expect(page.get_by_role("heading", name="Score", exact=True)).to_be_visible()
    expect(page.locator(".gander-figure").first).to_contain_text("74 out of 100")
    expect(page.get_by_role("heading", name="How the score adds up")).to_be_visible()
    expect(page.get_by_text("85,000–130,000 CZK", exact=True)).to_be_visible()
    expect(page.get_by_text("per month · High confidence")).to_be_visible()
    sources = _row(page, "Sources")
    expect(sources.locator("summary")).to_be_visible()
    expect(page.locator("details.gander-row[open]")).to_have_count(0)
    sources.locator("summary").click()
    expect(page.get_by_role("link", name="platy.cz")).to_have_attribute(
        "rel", "noopener noreferrer"
    )
    expect(page.get_by_role("heading", name="Steps toward a 30% raise")).to_be_visible()
    expect(page.locator(".gander-tracker")).to_have_count(0)
    expect(_button(page, "Try again")).to_be_hidden()

    limits = _row(page, "Limits and run details")
    assert limits.get_attribute("open") is None
    expect(limits.locator("summary")).to_have_text("Limits and run details")
    expect(limits).to_contain_text("LLM time (sum)")
    assert page.locator(
        "#gander-summary, #gander-download, .on-report h2, details.gander-row:last-child"
    ).evaluate_all(
        """nodes => {
            const start = nodes.findIndex(node => node.id === "gander-summary");
            const actions = nodes.findIndex(node => node.id === "gander-download");
            const score = nodes.findIndex(node => node.textContent === "How the score adds up");
            return start < actions && actions < score &&
                nodes.at(-1)?.querySelector("summary")?.textContent === "Limits and run details";
        }"""
    )

    with page.expect_download() as downloaded:
        _button(page, "Download report").click()
    assert downloaded.value.suggested_filename.endswith(".md")
    markdown = downloaded.value.path().read_text(encoding="utf-8")
    assert "## Score: 74/100" in markdown
    assert "## About this report" in markdown


def test_first_screen_has_score_and_salary(
    page: Page, live_app_url: str, cv_fixture_path: Path
) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    _finish(page, live_app_url, cv_fixture_path)
    assert page.evaluate("window.scrollY") == 0
    expect(page.locator(".gander-figure").first).to_be_in_viewport(ratio=1)
    expect(page.get_by_text("85,000–130,000 CZK", exact=True)).to_be_in_viewport(ratio=1)

    download = _button(page, "Download report").bounding_box()
    again = _button(page, "Analyze another CV").bounding_box()
    assert download is not None and again is not None
    assert download["y"] == pytest.approx(again["y"], abs=1)
    assert download["height"] == pytest.approx(again["height"], abs=1)
    for width in (390, 320):
        page.set_viewport_size({"width": width, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")


def test_report_headings_and_plan_layout(
    page: Page, live_app_url: str, cv_fixture_path: Path
) -> None:
    _finish(page, live_app_url, cv_fixture_path)
    score = page.locator(".gander-figure").first
    label = page.get_by_role("heading", name="Score", exact=True)
    skills = _row(page, "Skills").locator("summary")
    section = page.get_by_role("heading", name="How the score adds up")
    get_font_size = "el => parseFloat(getComputedStyle(el).fontSize)"
    assert score.evaluate(get_font_size) >= 32
    assert (
        score.evaluate(get_font_size)
        > section.evaluate(get_font_size)
        > skills.evaluate(get_font_size)
    )
    for heading in (label, skills):
        assert heading.evaluate("el => parseFloat(getComputedStyle(el).marginTop)") <= 1

    plan = page.locator(".gander-plan details").first
    title = plan.locator("summary")
    expect(title).to_contain_text("Obtain cloud")
    assert title.evaluate("el => getComputedStyle(el).listStyleType") == "none"
    mechanism = plan.get_by_text("Complete the official", exact=False)
    expect(mechanism).to_be_hidden()
    title.press("Enter")
    expect(mechanism).to_be_visible()
    assert title.evaluate("el => getComputedStyle(el).display") == "flex"
    assert mechanism.evaluate("el => getComputedStyle(el).display") == "block"
    title_box, mechanism_box = title.bounding_box(), mechanism.bounding_box()
    assert title_box is not None and mechanism_box is not None
    assert mechanism_box["y"] >= title_box["y"] + title_box["height"] - 1


def test_score_and_salary_rows_stay_open_and_focused_as_results_arrive(
    page: Page, live_app_url: str, cv_fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_salary = Event()
    allow_confidence = Event()
    confidence = fake_confidence()

    async def salary_when_released(*args):
        await _wait(allow_salary)
        return fake_salary()

    async def confidence_when_released(*args, **kwargs):
        await _wait(allow_confidence)
        return confidence

    monkeypatch.setattr(pipeline, "estimate_salary", salary_when_released)
    monkeypatch.setattr(pipeline, "judge", confidence_when_released)
    try:
        _upload(page, live_app_url, cv_fixture_path)
        _button(page, "Analyze CV").click()
        expect(page.get_by_text("Searching for salaries. Usually", exact=False)).to_be_visible()
        expect(_row(page, "Limits and run details")).to_have_count(0)
        details = _row(page, "Skills")
        expect(details).to_have_count(1)
        assert details.get_attribute("open") is None
        quote = details.locator("blockquote")
        expect(quote).to_contain_text(_LONG_EVIDENCE_QUOTE)
        expect(quote.locator("cite")).to_have_text("— Work Experience")
        assert not quote.evaluate("el => el.checkVisibility()")
        toggle = details.locator("summary")
        expect(toggle).to_contain_text("Skills")
        assert toggle.evaluate("el => getComputedStyle(el).display") == "flex"
        assert quote.evaluate("el => parseFloat(getComputedStyle(el).borderLeftWidth)") == 0
        assert quote.evaluate("el => getComputedStyle(el).fontStyle") == "italic"
        short = _row(page, "Experience").locator("blockquote")
        expect(short).to_have_text("“5 years of experience” — Work Experience")
        expect(short).to_be_hidden()

        toggle.press("Enter")
        expect(details).to_have_attribute("open", "")
        assert quote.evaluate(
            "el => el.checkVisibility() && el.scrollHeight <= el.clientHeight + 1"
        )
        expect(toggle).to_be_focused()
        allow_salary.set()
        expect(page.get_by_role("heading", name="Where the salary comes from")).to_be_visible()
        expect(details).to_have_attribute("open", "")
        expect(toggle).to_be_focused()
        estimated = _row(page, "How it was estimated")
        estimated_toggle = estimated.locator("summary")
        estimated_toggle.press("Enter")
        expect(estimated.get_by_text("Checking how reliable this range is…")).to_be_visible()
        allow_confidence.set()
        expect(estimated.get_by_text(confidence.rationale, exact=False)).to_be_visible()
        expect(estimated).to_have_attribute("open", "")
        expect(estimated_toggle).to_be_focused()
        expect(_button(page, "Download report")).to_be_visible(timeout=_STREAM_TIMEOUT)
        expect(details).to_have_attribute("open", "")
        expect(estimated_toggle).to_be_focused()
    finally:
        allow_salary.set()
        allow_confidence.set()


def test_salary_can_arrive_before_score(
    page: Page, live_app_url: str, cv_fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_score = Event()

    async def score_when_released(*args):
        await _wait(allow_score)
        return fake_score()

    monkeypatch.setattr(pipeline, "score_profile", score_when_released)
    try:
        _upload(page, live_app_url, cv_fixture_path)
        _button(page, "Analyze CV").press("Enter")
        expect(page.get_by_text("85,000–130,000 CZK", exact=True)).to_be_visible()
        expect(page.get_by_text("Scoring…", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="How the score adds up")).to_have_count(0)
        expect(page.get_by_text("Scoring the CV. Usually", exact=False)).to_be_visible()
        live = page.locator("#gander-app [aria-live=polite]")
        expect(live).to_have_count(1)
        expect(live).to_have_text("Scoring the CV")
        expect(_button(page, "Cancel")).to_be_focused()
        allow_score.set()
        expect(page.get_by_role("heading", name="How the score adds up")).to_be_visible()
        expect(live).to_have_text("Report ready", timeout=_STREAM_TIMEOUT)
        expect(page.get_by_role("region", name="CV summary")).to_be_focused()
    finally:
        allow_score.set()


@pytest.mark.parametrize("message", [_BAD_FILE, _SCANNED_FILE])
def test_bad_file_clears_upload(
    page: Page,
    live_app_url: str,
    cv_fixture_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    async def unreadable(*args):
        return StageFailure(stage="ingest", user_message=message)

    original = pipeline.extract_text
    monkeypatch.setattr(
        pipeline, "extract_text", ingest.extract_text if message == _BAD_FILE else unreadable
    )
    _upload(
        page, live_app_url, {"name": "bad.pdf", "mimeType": "application/pdf", "buffer": b"bad"}
    )
    _button(page, "Analyze CV").press("Enter")
    expect(page.get_by_role("alert").filter(has_text=message)).to_have_text(message)
    expect(page.get_by_role("button", name="Click to upload", exact=False)).to_be_focused()
    expect(page.locator(".gander-tracker")).to_have_count(0)
    expect(_button(page, "Analyze CV")).to_be_hidden()
    expect(_button(page, "Download report")).to_be_hidden()

    monkeypatch.setattr(pipeline, "extract_text", original)
    page.locator("input[type=file]").set_input_files(str(cv_fixture_path))
    expect(_button(page, "Analyze CV")).to_be_visible()
    expect(page.get_by_text(message, exact=True)).to_have_count(0)


@pytest.mark.parametrize(
    ("stage", "worker"), [("profile", "extract_profile"), ("ingest", "extract_text")]
)
def test_failed_profile_keeps_file_and_can_rerun(
    page: Page,
    live_app_url: str,
    cv_fixture_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    worker: str,
) -> None:
    attempts = 0
    original = getattr(pipeline, worker)

    async def fail_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return StageFailure(stage=stage, user_message=_MODEL_ERROR)
        return await original(*args)

    monkeypatch.setattr(pipeline, worker, fail_once)
    _upload(page, live_app_url, cv_fixture_path)
    analyze = _button(page, "Analyze CV")
    analyze.click()
    expect(page.get_by_role("alert").filter(has_text=_MODEL_ERROR)).to_have_text(_MODEL_ERROR)
    expect(page.locator("#gander-file").get_by_label(cv_fixture_path.name)).to_be_visible()
    expect(page.locator(".gander-tracker")).to_have_count(0)
    expect(analyze).to_be_visible()
    expect(_button(page, "Download report")).to_be_hidden()
    analyze.click()
    expect(_button(page, "Download report")).to_be_visible(timeout=_STREAM_TIMEOUT)
    assert attempts == 2


def test_cancel_keeps_file_message_and_moves_focus(
    page: Page, live_app_url: str, cv_fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_salary = Event()
    cancelled = Event()

    async def pending_salary(*args):
        try:
            await _wait(allow_salary)
            return fake_salary()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(pipeline, "estimate_salary", pending_salary)
    try:
        _upload(page, live_app_url, cv_fixture_path)
        analyze = _button(page, "Analyze CV")
        analyze.press("Enter")
        expect(page.get_by_role("heading", name="How the score adds up")).to_be_visible()
        cancel = _button(page, "Cancel")
        expect(cancel).to_be_focused()
        page.keyboard.press("Enter")

        expect(page.locator("#gander-notice")).to_have_text(_CANCELLED)
        expect(page.locator("#gander-file").get_by_label(cv_fixture_path.name)).to_be_visible()
        expect(analyze).to_be_focused()
        expect(page.get_by_role("heading", name="How the score adds up")).to_have_count(0)
        expect(page.locator(".gander-tracker")).to_have_count(0)
        expect(_button(page, "Download report")).to_be_hidden()
        assert cancelled.wait(3), "cancel should reach the still-running salary task"
        expect(page.locator("#gander-notice")).to_have_text(_CANCELLED)
    finally:
        allow_salary.set()


def test_analyze_another_cv_clears_report_download_and_file(
    page: Page, live_app_url: str, cv_fixture_path: Path
) -> None:
    _finish(page, live_app_url, cv_fixture_path)
    _button(page, "Analyze another CV").press("Enter")
    upload = page.get_by_role("button", name="Click to upload or drop files")
    expect(upload).to_be_focused()
    expect(page.get_by_text(cv_fixture_path.stem, exact=True)).to_have_count(0)
    expect(page.locator("#gander-summary, details.gander-row")).to_have_count(0)
    expect(_button(page, "Download report")).to_be_hidden()
    expect(page.locator("#gander-download a[href]")).to_have_count(0)
    expect(_button(page, "Analyze CV")).to_be_hidden()

    page.locator("input[type=file]").set_input_files(str(cv_fixture_path))
    expect(_button(page, "Analyze CV")).to_be_visible()
    expect(page.locator("#gander-summary, details.gander-row")).to_have_count(0)
    expect(_button(page, "Download report")).to_be_hidden()


def test_try_again_is_available_only_on_stage_failure(
    page: Page, live_app_url: str, cv_fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    async def salary_fails_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return StageFailure(
                stage="salary", user_message="Insufficient market data for this profile"
            )
        return fake_salary()

    monkeypatch.setattr(pipeline, "estimate_salary", salary_fails_once)
    _finish(page, live_app_url, cv_fixture_path)
    expect(
        page.get_by_text("Insufficient market data for this profile", exact=True)
    ).to_be_visible()
    expect(page.get_by_text("Confidence: Low", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Where the salary comes from")).to_have_count(0)
    expect(page.get_by_role("heading", name="Steps toward a 30% raise")).to_be_visible()
    _button(page, "Try again").click()
    expect(page.get_by_text("85,000–130,000 CZK", exact=True)).to_be_visible(
        timeout=_STREAM_TIMEOUT
    )
    expect(_button(page, "Download report")).to_be_visible(timeout=_STREAM_TIMEOUT)
    expect(_button(page, "Try again")).to_be_hidden()
    assert attempts == 2


@pytest.mark.parametrize("raises", [True, False], ids=["exception", "missing-profile"])
def test_worker_exception_restores_ready_state(
    page: Page,
    live_app_url: str,
    cv_fixture_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raises: bool,
) -> None:
    import app

    release = Event()
    completed = Event()
    session_hash = None
    send_message = app.demo._queue.send_message

    def observe_completion(event, message):
        send_message(event, message)
        if event.session_hash == session_hash and message.msg == "process_completed":
            completed.set()

    async def broken_work(*args) -> AsyncIterator[Report]:
        await _wait(release)
        if raises:
            raise RuntimeError("fake unexpected error")
        yield Report(statuses={stage: "pending" for stage in REPORT_STAGE_NAMES})

    monkeypatch.setattr(app, "pipeline_run", broken_work)
    monkeypatch.setattr(app.demo._queue, "send_message", observe_completion)
    _upload(page, live_app_url, cv_fixture_path)
    analyze = _button(page, "Analyze CV")
    try:
        with page.expect_request(
            lambda request: urlsplit(request.url).path.endswith("/queue/join"),
            timeout=_STREAM_TIMEOUT,
        ) as join:
            analyze.press("Enter")
        session_hash = join.value.post_data_json["session_hash"]
        expect(_button(page, "Cancel")).to_be_focused()
    finally:
        release.set()
    expect(analyze).to_be_focused(timeout=_STREAM_TIMEOUT)
    expect(page.get_by_role("alert")).to_have_text(
        "Something went wrong. Your file is still here, so you can try again."
    )
    expect(page.locator("body")).not_to_contain_text("fake unexpected error")
    expect(page.locator(".toast-body")).to_have_count(0)
    expect(page.locator("#gander-live")).to_be_empty()
    expect(page.locator("#gander-file").get_by_label(cv_fixture_path.name)).to_be_visible()
    expect(_button(page, "Cancel")).to_be_hidden()
    expect(_button(page, "Download report")).to_be_hidden()
    assert completed.wait(3), "the queue should finish the stream after showing the notice"
    assert not app.demo.pending_diff_streams.get(session_hash)


def test_waiting_run_starts_immediately_and_queue_full_restores_ready(
    browser: Browser, live_app_url: str, cv_fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = Event()

    async def held_read(*args):
        await _wait(release)
        return "raw cv text"

    monkeypatch.setattr(pipeline, "extract_text", held_read)
    pages = [browser.new_page() for _ in range(7)]
    try:
        for index, page in enumerate(pages):
            _upload(page, live_app_url, cv_fixture_path)
            _button(page, "Analyze CV").click()
            if index < 2:
                expect(page.get_by_text("Reading the CV. Usually", exact=False)).to_be_visible()
            elif index < 6:
                expect(page.locator("#gander-progress").get_by_text(_STARTING)).to_be_visible()
                expect(_button(page, "Cancel")).to_be_visible()
            else:
                expect(
                    page.get_by_text("This application is currently busy. Please try again.")
                ).to_be_visible()
                expect(_button(page, "Analyze CV")).to_be_visible()
                expect(_button(page, "Cancel")).to_be_hidden()

        queued = pages[2]
        _button(queued, "Cancel").press("Enter")
        expect(queued.locator("#gander-notice")).to_have_text(_CANCELLED)
        expect(_button(queued, "Analyze CV")).to_be_focused()
        release.set()
        expect(_button(pages[3], "Download report")).to_be_visible(timeout=_STREAM_TIMEOUT)
        expect(queued.locator("#gander-notice")).to_have_text(_CANCELLED)
    finally:
        release.set()
        for page in pages:
            page.context.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_keyboard_focus_is_visible_for_setup_and_report_controls(
    page: Page,
    live_app_url: str,
    cv_fixture_path: Path,
    theme: str,
) -> None:
    page.set_viewport_size({"width": 320, "height": 844})
    page.goto(f"{live_app_url}/?__theme={theme}")
    assert page.locator("body").evaluate("el => el.classList.contains('dark')") == (theme == "dark")
    upload = page.get_by_role("button", name="Click to upload or drop files")

    def check(control: Locator) -> None:
        expect(control).to_be_visible()
        page.keyboard.press("Tab")
        control.focus()
        assert control.evaluate("el => parseFloat(getComputedStyle(el).outlineWidth)") >= 3
        assert control.evaluate("el => getComputedStyle(el).outlineStyle") == "solid"
        size = control.bounding_box()
        assert size is not None and min(size["height"], size["width"]) >= 44

    check(upload)
    check(page.locator("summary", has_text="Where the CV goes"))
    page.locator("input[type=file]").set_input_files(str(cv_fixture_path))
    for control in (_button(page, "Clear"), _button(page, "Analyze CV")):
        check(control)
    _button(page, "Analyze CV").press("Enter")
    for control in (
        _button(page, "Download report"),
        _button(page, "Analyze another CV"),
        _row(page, "Skills").locator("summary"),
        _row(page, "Sources").locator("summary"),
        _row(page, "Limits and run details").locator("summary"),
    ):
        check(control)
    _row(page, "Sources").locator("summary").press("Enter")
    check(page.get_by_role("link", name="platy.cz"))
    assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
