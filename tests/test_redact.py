from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gander import redact as redact_module
from gander.errors import StageFailure
from gander.ingest import extract_text
from gander.obs import subscribe
from gander.redact import redact
from gander.schemas import RedactedCV

_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "cvs"


@pytest.mark.fast
def test_known_cv_redacts_name_email_phone() -> None:
    cv = "Jan Novotný\njan.novotny@example.com\n+420 777 123 456"
    result = redact(cv)
    assert isinstance(result, RedactedCV)

    assert "[NAME]" in result.text
    assert "[EMAIL]" in result.text
    assert "[PHONE]" in result.text
    assert "Jan Novotný" not in result.text
    assert "jan.novotny@example.com" not in result.text
    assert "+420 777 123 456" not in result.text

    kinds = {r.kind for r in result.audit_log}
    assert {"name", "email", "phone"}.issubset(kinds)
    assert len(result.audit_log) == 3
    by_kind = {r.kind: r for r in result.audit_log}
    assert by_kind["name"].replacement == "[NAME]"
    assert by_kind["email"].replacement == "[EMAIL]"
    assert by_kind["phone"].replacement == "[PHONE]"


@pytest.mark.fast
def test_version_tokens_not_redacted_as_year() -> None:
    cv = "Python 3.10\nC++17\nUsing version 2024 of the library."
    result = redact(cv)
    assert isinstance(result, RedactedCV)

    assert "Python 3.10" in result.text
    assert "C++17" in result.text
    assert "version 2024" in result.text
    assert "[YEAR]" not in result.text
    assert not any(r.kind == "year" for r in result.audit_log)


@pytest.mark.fast
@pytest.mark.parametrize(
    "phrase",
    ["January 2018 – Present", "January 2018 - Present"],
)
def test_january_2018_present_redacts_year(phrase: str) -> None:
    result = redact(phrase)
    assert isinstance(result, RedactedCV)
    assert "2018" not in result.text
    assert "[YEAR]" in result.text
    year_entries = [r for r in result.audit_log if r.kind == "year"]
    assert len(year_entries) == 1
    assert year_entries[0].original == "2018"


@pytest.mark.fast
def test_year_range_redacts_both_years() -> None:
    result = redact("2015 – 2020")
    assert isinstance(result, RedactedCV)
    assert "2015" not in result.text
    assert "2020" not in result.text
    assert result.text.count("[YEAR]") == 2
    year_entries = [r for r in result.audit_log if r.kind == "year"]
    assert len(year_entries) == 2
    assert {e.original for e in year_entries} == {"2015", "2020"}
    assert result.years_experience_deterministic == 5


@pytest.mark.fast
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Date of birth: March 1987", "Date of birth: [YEAR]"),
        ("Datum narození: 15. března 1990", "Datum narození: [YEAR]"),
        ("Rok narození: 1990", "Rok narození: [YEAR]"),
        ("Born in 1990", "Born in [YEAR]"),
        ("Born on March 15, 1987", "Born on [YEAR]"),
        ("Narozen dne 1990-03-15", "Narozen dne [YEAR]"),
        ("Age: 34", "Age: [YEAR]"),
        ("Věk: 34", "Věk: [YEAR]"),
        ("order age 120 days", "order age 120 days"),
        ("children age 3-6", "children age 3-6"),
        ("average age 45", "average age 45"),
        ("born in Prague, graduated 2010", "born in Prague, graduated 2010"),
    ],
)
def test_birth_date_and_age_context(line: str, expected: str) -> None:
    result = redact(line)
    assert isinstance(result, RedactedCV)
    assert result.text == expected


@pytest.mark.fast
def test_idempotency_existing_markers_not_double_redacted() -> None:
    cv = "[NAME]\n[EMAIL]\nReal text with +420 777 111 222."
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    # Existing markers preserved exactly once each.
    assert result.text.count("[NAME]") == 1
    assert result.text.count("[EMAIL]") == 1
    # Phone still gets redacted.
    assert "[PHONE]" in result.text
    assert "+420 777 111 222" not in result.text


@pytest.mark.fast
def test_redact_is_idempotent_over_two_passes() -> None:
    cv = (
        "Jan Novotný\n"
        "jan.novotny@example.com\n"
        "+420 777 123 456\n"
        "Korunní 12, Praha 110 00\n"
        "January 2018 – Present\n"
        "https://example.com/profile\n"
    )
    once = redact(cv)
    assert isinstance(once, RedactedCV)
    twice = redact(once.text)
    assert isinstance(twice, RedactedCV)
    assert twice.text == once.text
    # Second pass produces no new redactions.
    assert twice.audit_log == []


@pytest.mark.fast
def test_observability_emits_redact_event_with_duration() -> None:
    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = redact("Jan Novotný\njan.novotny@example.com")
    assert isinstance(result, RedactedCV)

    redact_events = [e for e in events if e["stage"] == "redact"]
    assert redact_events, f"expected redact events, got {events!r}"

    starts = [e for e in redact_events if e["event"] == "start"]
    dones = [e for e in redact_events if e["event"] == "done"]
    assert starts, f"expected start event, got {events!r}"
    assert dones, f"expected done event, got {events!r}"

    done = dones[0]
    assert "duration_ms" in done
    assert isinstance(done["duration_ms"], int)
    assert done["duration_ms"] >= 0
    assert "duration_ms" not in starts[0]
    assert "redactions" in done
    assert done["redactions"] == len(result.audit_log)


@pytest.mark.fast
def test_url_redaction_does_not_eat_phone_in_path() -> None:
    cv = "See https://example.com/+420-777-123-456 for context."
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "[URL]" in result.text
    # Phone substring was inside the URL; the URL pass owned it.
    assert "[PHONE]" not in result.text
    assert not any(r.kind == "phone" for r in result.audit_log)


@pytest.mark.fast
def test_schemeless_url_requires_www_or_profile_host() -> None:
    cv = (
        "Node.js/Express\nASP.NET/Core\nNext.js/React\n"
        "github.com/jnovak\ncz.linkedin.com/in/jan-novak\nwww.jannovak.cz/cv"
    )
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert result.text == "Node.js/Express\nASP.NET/Core\nNext.js/React\n[URL]\n[URL]\n[URL]"


@pytest.mark.fast
def test_postcode_only_redacted_near_city_context() -> None:
    pos = redact("Korunní 12, Praha 110 00")
    assert isinstance(pos, RedactedCV)
    assert "[POSTCODE]" in pos.text
    assert "110 00" not in pos.text
    assert pos.text == "[ADDRESS], Praha [POSTCODE]"

    bare = redact("110 00")
    assert isinstance(bare, RedactedCV)
    assert "[POSTCODE]" not in bare.text
    assert "110 00" in bare.text

    id_like = redact("Order ID: 110 00")
    assert isinstance(id_like, RedactedCV)
    assert "[POSTCODE]" not in id_like.text
    assert "110 00" in id_like.text


@pytest.mark.fast
def test_postcode_before_locality_requires_initial_capital() -> None:
    cv = "Served 12 stores, 15000 customers\nDlouhá 12, 110 00 Praha"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert result.text == "Served 12 stores, 15000 customers\n[ADDRESS], [POSTCODE] Praha"


@pytest.mark.fast
def test_name_label_form_redacted() -> None:
    result = redact("Name: Jane Smith")
    assert isinstance(result, RedactedCV)
    assert "Jane Smith" not in result.text
    assert "[NAME]" in result.text
    # The label itself survives — only the value is masked.
    assert "Name:" in result.text


@pytest.mark.fast
@pytest.mark.parametrize("name", ["JAN NOVAK", "Ing. Jan Novák, MBA"])
def test_header_pii_is_redacted_without_masking_cv_evidence(name: str) -> None:
    cv = (
        f"PROFESSIONAL SUMMARY\n{name}\nSenior Data Engineer\n"
        "Datum narození: 15. 3. 1990\nBorn 1990. Age: 34\n"
        "Adresa: Dlouhá 12, 110 00 Praha 1\n"
        "github.com/jnovak\nlinkedin.com/in/jan-novak\n"
        "WORK EXPERIENCE\nPRACOVNÍ ZKUŠENOSTI\nSENIOR DATA ENGINEER\n"
        "ACME SYSTEMS\n2019 - 2023\n03/2020 - present\nNode.js and ASP.NET"
    )
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert result.text.splitlines() == [
        "PROFESSIONAL SUMMARY",
        "[NAME]",
        "Senior Data Engineer",
        "Datum narození: [YEAR]",
        "Born [YEAR]. Age: [YEAR]",
        "Adresa: [ADDRESS], [POSTCODE] Praha 1",
        "[URL]",
        "[URL]",
        "WORK EXPERIENCE",
        "PRACOVNÍ ZKUŠENOSTI",
        "SENIOR DATA ENGINEER",
        "ACME SYSTEMS",
        "[YEAR] - [YEAR]",
        "03/[YEAR] - present",
        "Node.js and ASP.NET",
    ]


@pytest.mark.fast
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("REGISTERED NURSE\nJane Smith", "[NAME]\n[NAME]"),
        ("PERSONAL DETAILS\nJane Smith", "[NAME]\n[NAME]"),
        ("PRODUCT DESIGN\nJane Doe", "[NAME]\n[NAME]"),
        ("OSOBNÍ ÚDAJE\nJan Novák", "[NAME]\n[NAME]"),
        ("JAN NOVÁK", "[NAME]"),
        ("JAN KAREL NOVÁK", "[NAME]"),
        ("JAN NOVÁK\nWarehouse Worker", "[NAME]\n[NAME]"),
        ("Jan Novák\nWAREHOUSE WORKER", "[NAME]\nWAREHOUSE WORKER"),
        (
            "PROFESSIONAL SUMMARY\nSENIOR DATA ENGINEER",
            "PROFESSIONAL SUMMARY\nSENIOR DATA ENGINEER",
        ),
        ("Jan Novák, PhD", "[NAME]"),
        ("Jan Novák, MBA", "[NAME]"),
        ("prof. Jan Novák", "[NAME]"),
        ("Ing. Jan Novák, Ph.D.", "[NAME]"),
        ("JUDr. Ing. Jan Novák, Ph.D., MBA", "[NAME]"),
        ("Charles University, Praha", "Charles University, Praha"),
        (
            "Education\nCharles University\n2005 - 2010\nContact\nJan Novák\njan@x.com",
            "Education\nCharles University\n[YEAR] - [YEAR]\nContact\n[NAME]\n[EMAIL]",
        ),
    ],
)
def test_header_name_scan_preserves_sections_and_redacts_name(header: str, expected: str) -> None:
    result = redact(header)
    assert isinstance(result, RedactedCV)
    assert result.text == expected


@pytest.mark.fast
def test_header_name_handles_long_invalid_degree_suffix() -> None:
    cv = "X," + "A" * 5000 + "!\nfoo"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert result.text == cv


@pytest.mark.fast
def test_section_header_not_misread_as_name() -> None:
    cv = "Curriculum Vitae\n\nJan Novotný\njan@example.com"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    # The header line stays intact; the actual name on a later line gets redacted.
    assert "Curriculum Vitae" in result.text
    assert "Jan Novotný" not in result.text
    assert "[NAME]" in result.text


@pytest.mark.fast
def test_marker_only_first_line_does_not_block_name_redaction() -> None:
    """MF1: when an earlier pass (URL/email/phone) leaves a marker-only line at
    the top, the header-name pass must skip it instead of bailing — otherwise a
    real name on the next line survives."""
    result = redact("[EMAIL]\nJane Smith\nSome content")
    assert isinstance(result, RedactedCV)
    assert "Jane Smith" not in result.text
    assert "[NAME]" in result.text
    # Pre-existing marker is preserved (idempotency) and content remains.
    assert result.text.count("[EMAIL]") == 1
    assert "Some content" in result.text


@pytest.mark.fast
def test_name_label_does_not_consume_newline_into_name_group() -> None:
    """MF2: `\\s+` between name words must not match `\\n`, or the next line
    gets eaten by the name group."""
    result = redact("Name: Jane\nExperience")
    assert isinstance(result, RedactedCV)
    assert "[NAME]" in result.text
    assert "Experience" in result.text
    # Label survives intact; only the value got masked.
    assert "Name:" in result.text


@pytest.mark.fast
def test_label_marker_line_does_not_block_name_redaction() -> None:
    """Codex P1: a labelled contact line ('Email: [EMAIL]') must NOT stop the
    header-name scan — the real name on the next line has to survive into a
    [NAME] redaction."""
    cv = "Email: jan.novotny@example.com\nJane Smith\nSome content"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "Jane Smith" not in result.text
    assert "[NAME]" in result.text
    assert "[EMAIL]" in result.text


@pytest.mark.fast
def test_single_line_header_with_phone_redacts_name() -> None:
    """T08 PO backlog: a single-line CV header like 'Jan Novotný | +420 …' is
    the most common real-world layout. After the phone pass leaves a marker,
    the header-name pass must recover the name from the marker-decorated
    residue and redact it (keeping the [PHONE] marker intact)."""
    cv = "Jan Novotný | +420 777 123 456\nSenior Engineer"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "Jan Novotný" not in result.text
    assert "[NAME]" in result.text
    assert "[PHONE]" in result.text


@pytest.mark.fast
def test_all_caps_section_header_is_not_redacted_as_name() -> None:
    """Keep the heading while scanning for the candidate's name."""
    cv = "PROFESSIONAL SUMMARY\nJan Novotný\njan@example.com"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "PROFESSIONAL SUMMARY" in result.text
    assert "Jan Novotný" not in result.text
    assert "[NAME]" in result.text
    # Only one name redaction — not the heading.
    name_audits = [r for r in result.audit_log if r.kind == "name"]
    assert len(name_audits) == 1
    assert name_audits[0].original == "Jan Novotný"


@pytest.mark.fast
def test_labelled_url_line_does_not_match_label_as_name() -> None:
    """A 'LinkedIn https://…' line, after the URL pass, becomes
    'LinkedIn [URL]'. The residue ('LinkedIn') is a contact label and must NOT
    be redacted as a name on its own."""
    cv = "LinkedIn https://linkedin.com/in/jan-novotny\nJan Novotný"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "LinkedIn" in result.text
    assert "[URL]" in result.text
    assert "[NAME]" in result.text
    assert "Jan Novotný" not in result.text


@pytest.mark.fast
def test_bare_cz_phone_without_separators_is_redacted() -> None:
    """T08 PO backlog: '777123456' (9 digits, no separators) is a common CZ
    bare-phone shape and must be caught by the CZ-bare branch of `_PHONE`."""
    result = redact("Reach me at 777123456 today.")
    assert isinstance(result, RedactedCV)
    assert "777123456" not in result.text
    assert "[PHONE]" in result.text
    assert any(r.kind == "phone" for r in result.audit_log)


@pytest.mark.fast
def test_bare_cz_phone_branch_skips_zero_padded_runs() -> None:
    """The CZ-bare branch requires a non-zero leading digit so 0-padded order
    numbers / sequence IDs don't get masked as phone."""
    result = redact("Order 012345678 shipped on time.")
    assert isinstance(result, RedactedCV)
    assert "012345678" in result.text
    assert "[PHONE]" not in result.text


class _BoomPattern:
    """Drop-in for `re.Pattern` whose `finditer` raises with a fixed message.

    Used to exercise the redact stage_boundary path. The fixed message keeps
    the test focused on generic boundary handling rather than caller hygiene.
    """

    groupindex: dict[str, int] = {}

    def finditer(self, _text: str) -> object:
        raise RuntimeError("synthetic redact failure")


@pytest.mark.fast
def test_stage_failure_returned_when_pipeline_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MF3: exercise the StageFailure return path so the post-block assert
    cannot be silently elided under `python -O`."""
    monkeypatch.setattr(redact_module, "_URL", _BoomPattern())

    result = redact("Jan Novotný\njan.novotny@example.com")
    assert isinstance(result, StageFailure)
    assert result.stage == "redact"
    assert result.user_message


@pytest.mark.fast
def test_failure_path_emits_error_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """MF4: the failure branch must surface a structured `error` event tagged
    with stage='redact' (PRD §4.8)."""
    monkeypatch.setattr(redact_module, "_URL", _BoomPattern())

    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = redact("Jan Novotný\njan.novotny@example.com")
    assert isinstance(result, StageFailure)

    errors = [e for e in events if e["event"] == "error" and e["stage"] == "redact"]
    assert errors, f"expected error event for redact stage, got {events!r}"
    assert errors[0]["exc_type"] == "RuntimeError"


@pytest.mark.fast
def test_failure_event_does_not_leak_cv_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MF6: error telemetry must not include raw exception messages that can
    echo PII from the input CV (PRD §4.8 — fingerprint-only, no content).
    """
    monkeypatch.setattr(redact_module, "_URL", _BoomPattern())

    pii_email = "jan.novotny@example.com"
    pii_name = "Jan Novotný"
    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = redact(f"{pii_name}\n{pii_email}")
    assert isinstance(result, StageFailure)

    errors = [e for e in events if e["event"] == "error" and e["stage"] == "redact"]
    assert errors, f"expected error event, got {events!r}"
    assert "exc_message" not in errors[0]


@pytest.mark.slow
def test_fixture_corpus_present() -> None:
    pdfs = list(_FIXTURE_DIR.glob("*.pdf"))
    docxs = list(_FIXTURE_DIR.glob("*.docx"))
    if not pdfs and not docxs:
        pytest.fail("no CV fixtures found in tests/fixtures/cvs/ — corpus regression")


@pytest.mark.slow
@pytest.mark.parametrize(
    "fixture_path",
    sorted(list(_FIXTURE_DIR.glob("*.pdf")) + list(_FIXTURE_DIR.glob("*.docx"))),
    ids=lambda p: p.name,
)
async def test_every_fixture_audit_log_has_email_and_name(
    fixture_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GANDER_INGEST_MODE", "text")
    extracted = await extract_text(fixture_path.read_bytes(), fixture_path.name)
    if isinstance(extracted, StageFailure):
        pytest.fail(f"ingest failed on fixture {fixture_path.name}: {extracted.user_message}")

    result = redact(extracted)
    assert isinstance(result, RedactedCV)
    kinds = {r.kind for r in result.audit_log}
    assert "email" in kinds, f"no email redacted in {fixture_path.name}; kinds={kinds!r}"
    assert "name" in kinds, f"no name redacted in {fixture_path.name}; kinds={kinds!r}"

    # MF5: the audit log records what *was* redacted — confirm the substitution
    # actually happened (original gone, marker present), not just the recording.
    marker_for_kind = {"email": "[EMAIL]", "name": "[NAME]"}
    for r in result.audit_log:
        if r.kind not in marker_for_kind:
            continue
        assert r.original not in result.text, (
            f"{r.kind} value {r.original!r} survives in redacted text of {fixture_path.name}"
        )
        assert marker_for_kind[r.kind] in result.text, (
            f"missing {marker_for_kind[r.kind]} in redacted text of {fixture_path.name}"
        )


# === T28 R6: tagline-headline name fix ============================================


@pytest.mark.fast
def test_tagline_headline_name_redacted() -> None:
    """R6: a CV whose first line is a tagline-shaped headline
    ("Data Gardener | AI, Data Science & Engineering @Stealth") used to bypass
    redaction entirely because `_redact_header_name` bailed on commas/digits.
    The fix continues past tagline lines (bounded to 10 non-blank lines) and
    masks the real name on a later line."""
    cv = (
        "Data Gardener | AI, Data Science & Engineering @Stealth\n"
        "Praha\n"
        "Jana Nováková\n"
        "Senior Engineer\n"
    )
    result = redact(cv)
    assert isinstance(result, RedactedCV)

    name_audits = [r for r in result.audit_log if r.kind == "name"]
    assert name_audits, f"name was never redacted; audit={result.audit_log!r}"
    assert "Jana Nováková" not in result.text
    assert "[NAME]" in result.text
    # Tagline line is preserved intact (commas + words still there).
    assert "Data Gardener" in result.text
    assert "AI, Data Science" in result.text


@pytest.mark.fast
def test_tagline_headline_emits_name_count_event() -> None:
    """T28: §4.7 PII compliance must surface as an observable signal — `count_name>=1`.
    Without this, redact silently succeeds when no name is found (only the audit
    log knows). CI must fail loudly when this regresses, even on fast lane.
    """
    cv = "Data Gardener | AI, Data Science & Engineering @Stealth\nPraha\nJana Nováková\n"
    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = redact(cv)
    assert isinstance(result, RedactedCV)

    done_events = [e for e in events if e["event"] == "done" and e["stage"] == "redact"]
    assert done_events, f"expected redact done event, got {events!r}"
    assert done_events[0]["count_name"] >= 1


@pytest.mark.fast
def test_header_scan_capped_to_10_lines() -> None:
    """The scan must stop after 10 non-blank lines so a CV that genuinely has
    no name in the header (e.g. one that opens with prose) doesn't burn cycles
    walking the whole document. Past the cap, a clean name candidate is left
    untouched."""
    # First 10 non-blank lines are all tagline-shaped (with commas/digits) so
    # the scan never finds a candidate; the eleventh line is a clean name that
    # MUST NOT be redacted because we're past the cap.
    lines = [f"Tagline {i}, role 2020" for i in range(10)]
    lines.append("Jana Nováková")
    cv = "\n".join(lines)
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "Jana Nováková" in result.text  # past the cap, untouched


@pytest.mark.fast
def test_marker_decorated_city_line_does_not_consume_name() -> None:
    """Copilot P2: a marker-decorated header line carrying a single title-case
    token (e.g. 'Praha | [EMAIL]', residue 'Praha') used to be accepted as a
    name candidate, masking the city and stopping the scan before the real
    name. The marker branch must reuse the no-marker branch's >=2-word guard
    so single-token residues are skipped and the next line gets a chance.
    """
    cv = "Praha | jan.novotny@example.com\nJan Novák\nSenior Engineer\n"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    # Praha (the residue) MUST survive — single title-case token is not a name.
    assert "Praha" in result.text
    # The real name on the next line MUST be redacted.
    assert "Jan Novák" not in result.text
    assert "[NAME]" in result.text
    # Email on the first line still got redacted.
    assert "[EMAIL]" in result.text
    name_audits = [r for r in result.audit_log if r.kind == "name"]
    assert len(name_audits) == 1
    assert name_audits[0].original == "Jan Novák"


@pytest.mark.fast
def test_header_name_repeated_in_footer_redacted() -> None:
    """T28 follow-up: multi-page PDFs repeat the header name in page footers.
    The header detector stops at the first match, so the repeat pass must mask
    later exact occurrences of the high-confidence header name.
    """
    cv = (
        "Jana Nováková\n"
        "Senior Engineer\n"
        "Experience: built data pipelines.\n"
        "page 2 - Jana Nováková\n"
    )
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "Jana Nováková" not in result.text, result.text
    name_audits = [r for r in result.audit_log if r.kind == "name"]
    assert len(name_audits) >= 2
    assert all(r.original == "Jana Nováková" for r in name_audits)


@pytest.mark.fast
def test_repeat_pass_does_not_corrupt_lookalike_words() -> None:
    """P1 from PR #20 review: a single-token name from `Name: Jan` must not
    rewrite unrelated tokens like `January` / `Django`. The repeat pass
    requires >=2 tokens and matches on Unicode-aware word boundaries.
    """
    cv = "Name: Jan\nWorked at Django since January 2018.\n"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert "Name: [NAME]" in result.text
    # Lookalike words must survive intact.
    assert "Django" in result.text
    assert "January" in result.text


@pytest.mark.fast
def test_repeat_pass_word_boundary_protects_compound_token() -> None:
    """Even with a >=2-token header name like `Jan Novák`, a substring inside
    a longer word (`Jan Novákovi` — Czech dative form) must NOT be rewritten.
    Word boundaries guard against partial-token replacement.
    """
    cv = "Jan Novák\nSenior Engineer\nEmail sent to Jan Novákovi yesterday.\n"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    # Header line was masked.
    name_audits = [r for r in result.audit_log if r.kind == "name"]
    assert any(r.original == "Jan Novák" for r in name_audits)
    # The dative-form compound MUST survive.
    assert "Jan Novákovi" in result.text


_CORPUS_TXT_FIXTURES = sorted(_FIXTURE_DIR.glob("*.txt"))


@pytest.mark.fast
@pytest.mark.parametrize(
    "fixture_path",
    _CORPUS_TXT_FIXTURES,
    ids=lambda p: p.name,
)
def test_pii_count_event_per_corpus_fixture(fixture_path: Path) -> None:
    """T28: every fixture in the corpus must trip `count_name>=1` so silent
    §4.7 misses on a per-CV basis become CI failures (catches the next
    tagline-shaped CV slipping through). Uses .txt mirrors of the PDF/DOCX
    fixtures so this stays in the fast lane (no PDF parsing)."""
    text = fixture_path.read_text(encoding="utf-8")
    events: list[dict[str, Any]] = []
    with subscribe(events.append):
        result = redact(text)
    assert isinstance(result, RedactedCV)
    done_events = [e for e in events if e["event"] == "done" and e["stage"] == "redact"]
    assert done_events, f"expected redact done event for {fixture_path.name}"
    assert done_events[0]["count_name"] >= 1, (
        f"no name redacted in {fixture_path.name}; counts={done_events[0]!r}"
    )


@pytest.mark.fast
def test_us_paren_phone_redacted() -> None:
    result = redact("Contact: (555) 123-4567\nSenior engineer.")
    assert isinstance(result, RedactedCV)
    assert "[PHONE]" in result.text
    assert "(555) 123-4567" not in result.text


@pytest.mark.fast
def test_us_dot_phone_redacted() -> None:
    result = redact("Contact: 555.123.4567\nSenior engineer.")
    assert isinstance(result, RedactedCV)
    assert "[PHONE]" in result.text
    assert "555.123.4567" not in result.text


@pytest.mark.fast
def test_no_false_positive_version_string() -> None:
    result = redact("Migrated services to Python 3.10.4567 builds.")
    assert isinstance(result, RedactedCV)
    assert "3.10.4567" in result.text
    assert "[PHONE]" not in result.text


@pytest.mark.fast
def test_no_false_positive_date_dots() -> None:
    result = redact("Released 2024.01.15 internal milestone.")
    assert isinstance(result, RedactedCV)
    assert "2024.01.15" in result.text
    assert "[PHONE]" not in result.text


@pytest.mark.fast
def test_street_address_in_header_redacted() -> None:
    result = redact("123 Main Street, Springfield\nSenior Data Engineer profile.")
    assert isinstance(result, RedactedCV)
    assert "[ADDRESS]" in result.text
    assert "Main Street" not in result.text
    assert any(r.kind == "address" for r in result.audit_log)


@pytest.mark.fast
def test_czech_residence_label_redacts_street_without_postcode() -> None:
    cv = "Bydliště: Dlouhá 12, Praha\nPython 3, Django\nPraha 5, Smíchov"
    result = redact(cv)
    assert isinstance(result, RedactedCV)
    assert result.text == "Bydliště: [ADDRESS], Praha\nPython 3, Django\nPraha 5, Smíchov"


@pytest.mark.fast
def test_street_address_in_body_not_redacted() -> None:
    body = "\n".join(f"Line {i} of the experience section." for i in range(24))
    result = redact(f"{body}\n123 Main Street, Springfield")
    assert isinstance(result, RedactedCV)
    assert "123 Main Street, Springfield" in result.text
    assert "[ADDRESS]" not in result.text


@pytest.mark.fast
@pytest.mark.parametrize(
    "header_line",
    [
        "2024 Data Science Bootcamp",
        "2023 Senior Data Analyst",
        "1998 Bachelor of Science in Statistics",
    ],
)
def test_year_first_header_line_not_clobbered_as_address(header_line: str) -> None:
    # Year-first lines share the number-first address shape but are CV evidence;
    # masking them would destroy anchor text (PRD §4.5).
    result = redact(f"Jane Doe\n{header_line}\nSenior Data Engineer profile.")
    assert isinstance(result, RedactedCV)
    assert header_line in result.text
    assert "[ADDRESS]" not in result.text


@pytest.mark.fast
def test_street_address_still_redacts_alongside_year_lines() -> None:
    # A genuine street address in the header still redacts even when year-first
    # lines are present — the year guard must not blanket-disable the pass.
    result = redact("2024 Data Science Bootcamp\n123 Main Street, Springfield\nProfile.")
    assert isinstance(result, RedactedCV)
    assert "2024 Data Science Bootcamp" in result.text
    assert "[ADDRESS]" in result.text
    assert "Main Street" not in result.text
