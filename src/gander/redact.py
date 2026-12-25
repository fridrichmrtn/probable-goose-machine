"""L2 — regex-only PII redaction.

Strips name, email, phone, URL, addresses and age-related dates from CV text
before downstream stages see it (PRD §4.7). Regex-only by design; the LLM pass
is intentionally deferred (PLAN.md cuts).

Limitations (known and accepted for v1):
  * Phone formats like `(420) 777 123 456` (paren + CZ grouping) do not match;
    US paren `(555) 123-4567` and dot `555.123.4567` shapes do.
  * Bare phone numbers are caught only in CZ shape (9 digits, first digit
    non-zero). Other-country bare runs without separators are missed.
  * The 9-10 digit local-separator branch can collide with non-phone digit
    runs like `2024-2026 123` if separated by space/dash; boundary guards
    prevent overlap with adjacent digits but not with adjacent dashes from
    date ranges.
  * Postcode detection requires nearby locality context. Street addresses
    are covered only in the header zone (first 20 lines).
  * Unlabelled year tokens are masked when a month name or range supplies
    date context.
  * The audit-log `span` is recorded against the OUTPUT text (post-substitution),
    not the input — downstream consumers treat it as informational.
"""

from __future__ import annotations

import re
import time
from typing import Final, Literal

from gander import obs
from gander.errors import StageFailure, stage_boundary
from gander.normalize import seniority_rank
from gander.schemas import RedactedCV, Redaction
from gander.sections import (
    NORMALIZED_SECTION_NAMES,
    normalize_section_name,
    section_name_candidates,
)
from gander.tenure import compute_years

RedactionKind = Literal["email", "phone", "name", "address", "year", "url"]

_URL: Final = re.compile(
    r"https?://\S+|(?<![\w.@])"
    r"(?:www\.(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}"
    r"|(?:[a-z0-9][a-z0-9-]*\.)*(?:linkedin|github|gitlab|xing|twitter|x)\.com)"
    r"/[^\s|<>]+",
    re.IGNORECASE,
)

_EMAIL: Final = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Phone — four alternatives, longest-first so CZ explicit wins over generic.
# Boundary guards keep us out of longer digit runs (employee IDs, etc). The
# bare 9-digit branch requires a non-zero leading digit so CZ mobile numbers
# (start in 6/7/9) and CZ landlines (start in 2/3/4/5) match without dragging
# in 0-padded order numbers / sequence IDs.
_PHONE: Final = re.compile(
    r"""
    (?<![\d-])
    (?:
        \+420[\s-]?\d{3}[\s-]?\d{3}[\s-]?\d{3}                  # CZ explicit
      | \+\d{1,3}[\s-]?\d{3}[\s-]?\d{3}[\s-]?\d{3,4}            # generic international
      | \d{3}[\s-]\d{3}[\s-]\d{3,4}                             # 9-10 digit local with separators
      | \(\d{3}\)[\s-]?\d{3}[\s-]?\d{4}                         # US paren: (555) 123-4567
      | \d{3}\.\d{3}\.\d{4}                                     # US dot: 555.123.4567
      | [1-9]\d{8}                                              # CZ bare 9-digit
    )
    (?!\d)
    """,
    re.VERBOSE,
)

# CZ postcode — the regex matches a "comma + city" envelope on either side of
# the digit run. The replacer redacts only the digits inside the envelope.
_POSTCODE: Final = re.compile(
    r"""
    (?:
        ,\s*[A-Za-zÀ-ž]{3,}[^,\n]{0,20}?\b\d{3}\ ?\d{2}\b
      | \b\d{3}\ ?\d{2}\b[^,\n]{0,20}?,\s*[A-Za-zÀ-ž]{3,}
      | ,[ \t]*\b\d{3}\ ?\d{2}\b[ \t]+[A-ZÀ-ÖØ-ÞČĎĚŇŘŠŤŮŽ][A-Za-zÀ-ž]{2,}
    )
    """,
    re.VERBOSE,
)
_POSTCODE_DIGITS: Final = re.compile(r"\b\d{3}\ ?\d{2}\b")

_MARKER_ONLY_LINE: Final = re.compile(r"^\s*\[(EMAIL|PHONE|URL|POSTCODE|YEAR|NAME)\]\s*$")
_MARKER_TOKEN: Final = re.compile(r"\[(?:EMAIL|PHONE|URL|POSTCODE|YEAR|NAME)\]")
# Decorative separators commonly used in single-line CV header rows
# (e.g. "Jan Novotný | +420 …", "Jan Novotný · prague@…").
_HEADER_SEPARATORS: Final = ("|", "·", "•", "—", "–")
# Contact-label words that, when they're the only residue after stripping
# markers/separators, mean the line was already-redacted contact info, not a
# name candidate (e.g. "LinkedIn [URL]" → residue "LinkedIn").
_CONTACT_LABELS: Final = frozenset(
    {
        "email",
        "phone",
        "tel",
        "mobile",
        "linkedin",
        "github",
        "gitlab",
        "website",
        "url",
        "twitter",
        "x",
        "portfolio",
        "address",
        "contact",
    }
)

_MONTH: Final = (
    r"(?:January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)"
)
_YEAR_CORE: Final = r"(?:19|20)\d{2}"
_YEAR_WITH_CONTEXT: Final = re.compile(
    rf"""
    (?:
        {_MONTH}\s+{_YEAR_CORE}
      | {_YEAR_CORE}\s+{_MONTH}
      | {_YEAR_CORE}\s*[-–]\s*(?:Present|present|{_YEAR_CORE})
      | (?:Present|present)\s*[-–]\s*{_YEAR_CORE}
    )
    """,
    re.VERBOSE,
)
_YEAR_BARE: Final = re.compile(rf"\b{_YEAR_CORE}\b")
_AGE_CONTEXT: Final = re.compile(
    rf"""
    \b(?:
        (?P<birth>date[ \t]+of[ \t]+birth|d\.?o\.?b\.?|born
                  |(?:datum|rok)[ \t]+narození|narozen[áa]?)
        (?:[ \t]*:[ \t]*|[ \t]+)(?:(?:in|on|dne)[ \t]+)?
      | (?:age|věk)[ \t]*:[ \t]*
    )
    (?P<name>
        (?(birth)
            (?:
                \d{{1,2}}[./-][ \t]*\d{{1,2}}[./-][ \t]*\d{{2,4}}
              | \d{{4}}[./-][ \t]*\d{{1,2}}[./-][ \t]*\d{{1,2}}
              | \d{{1,2}}[./-][ \t]*{_YEAR_CORE}
              | (?:\d{{1,2}}\.?[ \t]+)?(?:[^\W\d_]+\.?[ \t]+)?{_YEAR_CORE}
              | [^\W\d_]+\.?[ \t]+\d{{1,2}},?[ \t]+{_YEAR_CORE}
            )
          | \d{{1,3}}
        )
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Labelled "Name: X" form — capped at 4 title-case words, no digits/commas.
# Use `[ \t]+` (not `\s+`) between words so newlines never get eaten by the
# name group under the `(?m)` flag.
_NAME_LABEL: Final = re.compile(
    r"(?im)^[ \t]*Name[ \t]*:[ \t]*"
    r"(?P<name>[A-ZÀ-Ž][\wÀ-ž'’\-]*(?:[ \t]+[A-ZÀ-Ž][\wÀ-ž'’\-]*){0,3})[ \t]*$"
)
# Bound degree suffix components to limit backtracking on long invalid lines.
_HEADER_NAME: Final = re.compile(
    r"(?:[^\W\d_]{1,8}\.[ \t]+)*(?P<name>[^,]+?)"
    r"(?:,[ \t]*(?:[^\W\d_]{1,8}(?:\.[^\W\d_]{0,8}){1,4}"
    r"|[A-Za-z]{0,8}[A-Z][A-Za-z]{0,8}[A-Z][A-Za-z]{0,8}))*"
)

# Section-header denylist: a first line of these is NOT a name candidate.
_HEADER_DENYLIST: Final = frozenset(
    {
        "summary",
        "professional summary",
        "profile",
        "resume",
        "cv",
        "curriculum vitae",
        "objective",
        "about me",
        "about",
        "contact",
        "contact information",
        "personal information",
        "experience",
        "work experience",
        "education",
        "skills",
        "projects",
        "pracovní zkušenosti",
        "vzdělání",
        "dovednosti",
        "životopis",
    }
)


def _replace_with_audit(
    text: str,
    pattern: re.Pattern[str],
    kind: RedactionKind,
    replacement: str,
    audit: list[Redaction],
) -> str:
    """Replace each match with `replacement` and record a Redaction per match.

    If the pattern declares a `name` group, only that group is replaced (so
    `Name: Jan` becomes `Name: [NAME]`, keeping the label). Otherwise the
    whole match is replaced. Spans are recorded against the OUTPUT text.
    """
    use_name_group = "name" in pattern.groupindex
    out_parts: list[str] = []
    cursor = 0
    out_pos = 0
    for m in pattern.finditer(text):
        if use_name_group:
            target_start, target_end = m.span("name")
            original = m.group("name")
        else:
            target_start, target_end = m.start(), m.end()
            original = m.group(0)

        prefix = text[cursor:target_start]
        out_parts.append(prefix)
        out_pos += len(prefix)
        out_parts.append(replacement)
        audit.append(
            Redaction(
                kind=kind,
                original=original,
                replacement=replacement,
                span=(out_pos, out_pos + len(replacement)),
            )
        )
        out_pos += len(replacement)
        cursor = target_end
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _replace_postcode(text: str, audit: list[Redaction]) -> str:
    out_parts: list[str] = []
    cursor = 0
    out_pos = 0
    for m in _POSTCODE.finditer(text):
        envelope = m.group(0)
        digits_m = _POSTCODE_DIGITS.search(envelope)
        if digits_m is None:
            continue
        env_start = m.start()
        digit_abs_start = env_start + digits_m.start()
        digit_abs_end = env_start + digits_m.end()

        # Append the run up to the digit start.
        pre = text[cursor:digit_abs_start]
        out_parts.append(pre)
        out_pos += len(pre)
        out_parts.append("[POSTCODE]")
        audit.append(
            Redaction(
                kind="address",
                original=digits_m.group(0),
                replacement="[POSTCODE]",
                span=(out_pos, out_pos + len("[POSTCODE]")),
            )
        )
        out_pos += len("[POSTCODE]")
        cursor = digit_abs_end
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _replace_year(text: str, audit: list[Redaction]) -> str:
    out_parts: list[str] = []
    cursor = 0
    out_pos = 0
    for m in _YEAR_WITH_CONTEXT.finditer(text):
        # Emit everything from the previous cursor up to this match unchanged.
        pre = text[cursor : m.start()]
        out_parts.append(pre)
        out_pos += len(pre)

        envelope = m.group(0)
        env_cursor = 0
        for year_m in _YEAR_BARE.finditer(envelope):
            chunk = envelope[env_cursor : year_m.start()]
            out_parts.append(chunk)
            out_pos += len(chunk)
            out_parts.append("[YEAR]")
            audit.append(
                Redaction(
                    kind="year",
                    original=year_m.group(0),
                    replacement="[YEAR]",
                    span=(out_pos, out_pos + len("[YEAR]")),
                )
            )
            out_pos += len("[YEAR]")
            env_cursor = year_m.end()
        tail = envelope[env_cursor:]
        out_parts.append(tail)
        out_pos += len(tail)
        cursor = m.end()
    out_parts.append(text[cursor:])
    return "".join(out_parts)


def _is_title_word(word: str) -> bool:
    return word[0].isupper() and all(c.isalpha() or c in "'’-" for c in word[1:])


def _name_residue_from_mixed_line(stripped: str) -> str | None:
    """Recover a name candidate from a line mixing markers and separators.

    Returns the residue if it looks like a name, else None. Returns None for
    labelled contact lines ("Email: [EMAIL]"), pure label+marker rows
    ("LinkedIn [URL]"), and rows whose residue still carries structural noise
    (digits or stray brackets).
    """
    # Labelled contact lines never carry a name in the value position.
    if ":" in stripped:
        return None
    residue = _MARKER_TOKEN.sub(" ", stripped)
    for sep in _HEADER_SEPARATORS:
        residue = residue.replace(sep, " ")
    residue = " ".join(residue.split())
    if not residue:
        return None
    # Residual structural noise → not a clean name candidate.
    if "[" in residue or "]" in residue:
        return None
    if any(ch.isdigit() for ch in residue):
        return None
    words = residue.split()
    if len(words) == 1 and words[0].lower() in _CONTACT_LABELS:
        return None
    return residue


_HEADER_SCAN_LIMIT: Final = 10
_BODY_SECTIONS: Final = (
    section_name_candidates("experience")
    | section_name_candidates("academic experience")
    | section_name_candidates("education")
)

# Street addresses live in CV headers; scanning the whole document would
# false-positive on experience lines that happen to start with a number.
_ADDRESS_SCAN_LINES: Final = 20
# Number-first shape: building number + capitalized street name, optional
# comma-separated locality parts. Whole-line match only.
_STREET_ADDR_LINE: Final = re.compile(
    r"\d{1,5} +[A-ZÀ-Ž][a-zA-ZÀ-ž .]{3,40}(?:, *[\wÀ-ž][\wÀ-ž .-]*)*"
)
_STREET_FIRST_ADDR_LINE: Final = re.compile(
    r"(?:(?P<label>address|adresa|bydliště)[ \t]*:[ \t]*)?"
    r"(?P<street>[^\W\d_][^\d,:]{1,39}?[ \t]+\d{1,5}(?:/\d{1,5})?[a-z]?)"
    r"(?=[ \t]*(?:,|$))",
    re.IGNORECASE,
)
# Year-first header lines ("2024 Data Science Bootcamp") share the number-first
# shape but are CV evidence, not addresses — masking them destroys anchor text
# (PRD §4.5). Skip any line whose stripped form opens with a 19xx/20xx token.
_YEAR_FIRST_LINE: Final = re.compile(r"(?:19|20)\d{2}\b")


def _redact_header_address(text: str, audit: list[Redaction]) -> str:
    """Mask header street addresses, preserving locality on street-first lines."""
    lines = text.split("\n")
    offset = 0
    for i, line in enumerate(lines[:_ADDRESS_SCAN_LINES]):
        stripped = line.strip()
        street_first = _STREET_FIRST_ADDR_LINE.match(stripped)
        if street_first and (
            street_first.group("label") or _POSTCODE.search(stripped[street_first.end() :])
        ):
            start, end = street_first.span("street")
        elif not _YEAR_FIRST_LINE.match(stripped) and _STREET_ADDR_LINE.fullmatch(stripped):
            start, end = 0, len(stripped)
        else:
            offset += len(line) + 1
            continue
        leading_ws = len(line) - len(line.lstrip())
        lines[i] = line[: leading_ws + start] + "[ADDRESS]" + line[leading_ws + end :]
        span_start = offset + leading_ws + start
        audit.append(
            Redaction(
                kind="address",
                original=stripped[start:end],
                replacement="[ADDRESS]",
                span=(span_start, span_start + len("[ADDRESS]")),
            )
        )
        offset += len(lines[i]) + 1
    return "\n".join(lines)


def _redact_header_name(text: str, audit: list[Redaction]) -> str:
    """Mask name candidates in the header, stopping at a mixed-case match.

    Skips obvious section headers (denylist) so a CV starting with "Curriculum
    Vitae" still gets its real name redacted from a later line. Skips lines
    that are entirely a redaction marker, and continues past mixed lines made
    of label+marker decoration (e.g. "Email: [EMAIL]", "LinkedIn [URL]").
    For lines that mix a name with markers/separators (e.g.
    "Jan Novotný | [PHONE]"), extracts the name residue and masks only that
    span.

    Scans up to `_HEADER_SCAN_LIMIT` non-blank lines, skipping work and
    education sections. An all-caps match may be a heading, so the scan
    continues in case the name is further down.
    """
    lines = text.split("\n")
    scanned = 0
    in_body_section = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        scanned += 1
        if scanned > _HEADER_SCAN_LIMIT:
            break
        if "[NAME]" in stripped or _NAME_LABEL.fullmatch(stripped):
            break
        if _MARKER_ONLY_LINE.match(stripped):
            continue

        residue = (
            _name_residue_from_mixed_line(stripped) if _MARKER_TOKEN.search(stripped) else stripped
        )
        if residue is None:
            continue
        heading = normalize_section_name(residue.lstrip("#").strip().rstrip(":"))
        if heading in NORMALIZED_SECTION_NAMES or heading in _HEADER_DENYLIST:
            in_body_section = heading in _BODY_SECTIONS
            continue
        if in_body_section:
            continue
        candidate = _HEADER_NAME.fullmatch(residue)
        if candidate is None:
            continue
        name = candidate.group("name")
        words = name.split()
        if not (2 <= len(words) <= 4) or seniority_rank(name):
            continue
        if not all(_is_title_word(w) for w in words):
            continue
        all_caps = name.isupper()
        if not all_caps and any(len(word) > 1 and word.isupper() for word in words):
            continue

        start = line.find(residue)
        if start < 0:
            continue
        name_span_start = sum(len(prev) + 1 for prev in lines[:i]) + start
        audit.append(
            Redaction(
                kind="name",
                original=residue,
                replacement="[NAME]",
                span=(name_span_start, name_span_start + len("[NAME]")),
            )
        )
        lines[i] = line[:start] + "[NAME]" + line[start + len(residue) :]
        if not all_caps:
            break
    return "\n".join(lines)


def _redact_repeated_known_names(text: str, audit: list[Redaction]) -> str:
    """Mask later exact repeats of names already identified in the header.

    Multi-page PDFs often repeat the candidate name in footers. The header
    detector identifies candidates in the header; this pass uses those
    literals to remove exact repeats elsewhere in the document.

    Caller must invoke this BEFORE `_NAME_LABEL` runs, so the audit at this
    point only carries header-confirmed names. Even then, two guards stay in
    place: require >=2 tokens (single-token names like "Name: May" would
    otherwise broadcast across the document), and bracket the literal with
    Unicode-aware word boundaries so "Jan" never corrupts "January"/"Django".
    """
    known_names: list[str] = []
    for redaction in audit:
        if redaction.kind != "name":
            continue
        original = redaction.original
        if not original or len(original.split()) < 2:
            continue
        if original in known_names:
            continue
        known_names.append(original)
    out = text
    for name in known_names:
        if name not in out:
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
        out = _replace_with_audit(out, pattern, "name", "[NAME]", audit)
    return out


def redact(text: str) -> RedactedCV | StageFailure:
    """Redact PII from CV text and return the result alongside an audit log.

    Returns a `RedactedCV` on success, or a `StageFailure` if an unexpected
    error escapes the regex pipeline (the boundary catches everything).
    """
    t0 = time.perf_counter()
    obs.emit("redact", "start", chars=len(text))

    def _ms() -> int:
        return int((time.perf_counter() - t0) * 1000)

    with stage_boundary("redact") as cm:
        audit: list[Redaction] = []
        deterministic_years = compute_years(text)
        out = text
        out = _replace_with_audit(out, _URL, "url", "[URL]", audit)
        out = _replace_with_audit(out, _EMAIL, "email", "[EMAIL]", audit)
        out = _replace_with_audit(out, _AGE_CONTEXT, "year", "[YEAR]", audit)
        out = _replace_with_audit(out, _PHONE, "phone", "[PHONE]", audit)
        out = _redact_header_address(out, audit)
        out = _replace_postcode(out, audit)
        out = _replace_year(out, audit)
        out = _redact_header_name(out, audit)
        # Repeats pass runs BEFORE the labelled `Name: X` pass — see docstring
        # on `_redact_repeated_known_names` for why ordering matters.
        out = _redact_repeated_known_names(out, audit)
        out = _replace_with_audit(out, _NAME_LABEL, "name", "[NAME]", audit)

        counts: dict[str, int] = {
            "email": 0,
            "phone": 0,
            "url": 0,
            "year": 0,
            "address": 0,
            "name": 0,
        }
        for r in audit:
            counts[r.kind] += 1
        obs.emit(
            "redact",
            "done",
            redactions=len(audit),
            duration_ms=_ms(),
            **{f"count_{k}": v for k, v in counts.items()},
        )
        return RedactedCV(
            text=out,
            audit_log=audit,
            years_experience_deterministic=deterministic_years,
        )

    assert cm.failure is not None
    return cm.failure
