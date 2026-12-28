from __future__ import annotations

from pathlib import Path

import pytest

from gander import ingest

pytestmark = pytest.mark.fast
REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pdf_ingest_default_and_privacy_copy_are_explicit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GANDER_INGEST_MODE", raising=False)
    monkeypatch.delenv("GANDER_PDF_INGEST_MODE", raising=False)
    assert ingest._pdf_ingest_mode() == "vision"

    readme = " ".join((REPO_ROOT / "README.md").read_text(encoding="utf-8").split())
    app_py = (REPO_ROOT / "app.py").read_text(encoding="utf-8")

    assert "PDF pages are rendered to images and uploaded unredacted" in readme
    assert "GANDER_DOCX_INGEST_MODE=llm` also uploads unredacted DOCX text" in readme
    assert "OpenRouter receives redacted CV text from both PDF and DOCX uploads" in readme
    assert "the detected role and market to web search engines via `ddgs`" in readme
    assert "Queries may also include the detected city." in readme
    assert (
        '"<p>Choosing a file uploads it. PDF pages go to OpenRouter unredacted. "\n'
        '    "Uploads are deleted within an hour.</p>"\n'
        '    "<details><summary>Where the CV goes</summary><ul>"'
    ) in app_py
    assert "PDF pages go to OpenRouter as unredacted images, to be transcribed." in app_py
    assert "The CV text is redacted, then goes to OpenRouter for analysis." in app_py
    assert "Web search engines receive the detected role and market to find salaries." in app_py
    assert "Queries may also include the detected city." in app_py
    assert "Choosing a file uploads it to Gander. Uploads are deleted within an hour." in app_py
