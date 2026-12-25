"""Deterministic tenure computation from CV date ranges.

Pure parser that scans CV text for `(month|year) - (month|year|present)` ranges,
unions overlapping intervals, and sums the resulting span in whole years. Used
by L2 to compute `RedactedCV.years_experience_deterministic` before year tokens
are masked, so L3 (extract) does not have to infer tenure from `[YEAR] - [YEAR]`
patterns (PRD §4.7 + R7 in T28).

The parser is bilingual (CZ + EN month names) and recognises the common Czech
"present" variants (`nyní`, `současnost`, `dosud`, ...). When there are no
ranges or parsing would yield a partial total, the downstream consumer keeps
the LLM's value.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Final

from gander.sections import NORMALIZED_SECTION_NAMES, section_name_candidates

# EN months: full + short. Stored lowercased.
_EN_MONTHS: Final[dict[str, int]] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

# CZ months: nominative + genitive (the form that appears in date ranges,
# e.g. "ledna 2017"). Stored accent-stripped + lowercased; matching is done
# against a normalised view of the haystack.
_CZ_MONTHS: Final[dict[str, int]] = {
    # Nominative
    "leden": 1,
    "unor": 2,
    "brezen": 3,
    "duben": 4,
    "kveten": 5,
    "cerven": 6,
    "cervenec": 7,
    "srpen": 8,
    "zari": 9,
    "rijen": 10,
    "listopad": 11,
    "prosinec": 12,
    # Genitive (used in date ranges: "ledna 2017 - prosince 2020")
    "ledna": 1,
    "unora": 2,
    "brezna": 3,
    "dubna": 4,
    "kvetna": 5,
    "cervna": 6,
    "cervence": 7,
    "srpna": 8,
    # "zari" is invariant
    "rijna": 10,
    "listopadu": 11,
    "prosince": 12,
}

_MONTHS: Final[dict[str, int]] = {**_EN_MONTHS, **_CZ_MONTHS}

# "Present"-equivalent tokens, accent-stripped + lowercased.
_PRESENT_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "present",
        "current",
        "now",
        "nyni",
        "soucasnost",
        "soucasne",
        "dosud",
    }
)

_YEAR_RE: Final = r"(?:19|20)\d{2}"
_DASH: Final = r"[-–—]"

# Heading aliases that mark the start of a work-experience section. We only
# count tenure inside this section so education ranges (`2010 - 2014`),
# personal-project dates, and hobby timelines don't inflate the override.
# Stored accent-stripped + lowercased; matched against a normalised view.
_ACADEMIC_SECTION_ALIASES = section_name_candidates("academic experience")
_WORK_SECTION_ALIASES: Final[frozenset[str]] = (
    section_name_candidates("experience")
    | _ACADEMIC_SECTION_ALIASES
    | {"employment", "employment history", "career", "career history", "zamestnani"}
)

# Heading-like cues that end the work-experience section. Any line whose
# stripped/normalised content starts with one of these is treated as the next
# section's header — we slice up to its start.
_NON_WORK_SECTION_ALIASES: Final[frozenset[str]] = frozenset(
    {
        "education",
        "skills",
        "projects",
        "personal projects",
        "publications",
        "certifications",
        "certificates",
        "languages",
        "hobbies",
        "interests",
        "awards",
        "volunteer",
        "volunteering",
        "references",
        "summary",
        "profile",
        "about",
        "about me",
        "objective",
        "contact",
        "vzdelani",
        "dovednosti",
        "projekty",
        "jazyky",
        "zajmy",
        "konicky",
        "certifikaty",
        "publikace",
        "ocenenia",
        "reference",
    }
)

# Build alternation patterns from the keyword sets, longest-first so we don't
# accidentally match "jan" inside "january".
_MONTH_ALT: Final = "|".join(sorted(_MONTHS.keys(), key=len, reverse=True))
_PRESENT_ALT: Final = "|".join(sorted(_PRESENT_TOKENS, key=len, reverse=True))

# Match date-like ranges before validating endpoints. Keep full numeric dates
# together so an unsupported date can't be counted as a bare year.
_DATE_PATTERN: Final = (
    rf"(?:(?:{_MONTH_ALT})\.?\s+(?:{_YEAR_RE}|\d{{2}})|(?:\d{{1,2}}[./-]){{1,2}}{_YEAR_RE}"
    rf"|\d{{1,2}}/\d{{2}}\b|{_YEAR_RE}(?:[./-]\d{{1,2}}\b){{0,2}})"
)
_RANGE_RE: Final = re.compile(
    rf"\b({_DATE_PATTERN}|{_PRESENT_ALT})\s*({_DASH}|\bto\b)"
    rf"(?:\s*({_DATE_PATTERN}|{_PRESENT_ALT}|[^\W\d_]+\.?[ \t]+{_YEAR_RE})\b"
    rf"|(?:[ \t]+[^\W\d_]+\.?)?[ \t]*(?=$))",
    re.MULTILINE,
)
_EDUCATION_SECTION_ALIASES = section_name_candidates("education")


@dataclass(frozen=True)
class _Interval:
    """Half-open [start, end) month-resolution interval, encoded as months."""

    start_months: int  # absolute months since year 0: year*12 + (month-1)
    end_months: int


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def _normalize(text: str) -> str:
    return _strip_accents(text).lower()


def _today_ym() -> tuple[int, int]:
    today = date.today()
    return today.year, today.month


def _parse_endpoint(token: str) -> tuple[int, int] | None:
    """Parse a normalised endpoint substring into (year, month)."""
    nlow = token.strip()
    if nlow in _PRESENT_TOKENS:
        return _today_ym()
    numeric = re.fullmatch(rf"(0?[1-9]|1[0-2])[./]({_YEAR_RE})", nlow)
    if numeric:
        return int(numeric[2]), int(numeric[1])
    m = re.match(rf"^(\w+)\s+({_YEAR_RE})$", nlow)
    if m:
        word, year_s = m.group(1), m.group(2)
        if word in _MONTHS:
            return int(year_s), _MONTHS[word]
        return None
    m = re.match(rf"^({_YEAR_RE})$", nlow)
    if m:
        return int(m.group(1)), 1
    return None


def _iter_intervals(text: str) -> list[_Interval] | None:
    """Parse the date-like ranges together so an incomplete total can be discarded."""
    today_y, today_m = _today_ym()
    today_months = today_y * 12 + (today_m - 1)
    norm = _normalize(text)
    out: list[_Interval] = []
    for m in _RANGE_RE.finditer(norm):
        left = _parse_endpoint(m.group(1))
        right = _parse_endpoint(m.group(3) or "")
        if left is None or right is None:
            return None
        ly, lm = left
        ry, rm = right
        start_months = ly * 12 + (lm - 1)
        end_months = ry * 12 + (rm - 1)  # last covered month (inclusive)
        if start_months > end_months:
            return None
        # Cap "to present" at today even if the model returns a future-ish year.
        if end_months > today_months:
            end_months = today_months
        # The clamp can flip start past end for a range that's entirely in the
        # future (e.g. "Jan 2027 - Dec 2028" when today is 2026-05): start stays
        # at 2027-01 but end is pulled back to today, producing a negative
        # interval. Drop the range entirely in that case.
        if start_months > end_months:
            continue
        # Make half-open: end is the month AFTER the last covered month.
        out.append(_Interval(start_months=start_months, end_months=end_months + 1))
    return out


def _is_heading_line(stripped_norm: str, aliases: frozenset[str]) -> bool:
    """True iff `stripped_norm` (already lowercased + accent-stripped) names a
    section heading. Accepts trailing `:` and leading `#` markdown markers."""
    candidate = stripped_norm.lstrip("#").strip().rstrip(":").strip()
    words = candidate.split()
    if len(words) > 2 and words[-2] in {"and", "a", "&", "/"}:
        candidate = " ".join(words[:-2])
    return candidate in aliases


def work_experience_slice(text: str) -> str | None:
    """Return the substring of `text` covering the work-experience section.

    Walks the lines looking for a heading line whose normalised form matches
    `_WORK_SECTION_ALIASES`. The slice ends at the next heading-like line
    (any of the `_NON_WORK_SECTION_ALIASES`) or at end-of-text. Returns
    `None` when no work-experience heading is found.
    """
    lines = text.split("\n")
    start_idx: int | None = None
    for i, line in enumerate(lines):
        norm = _normalize(line).strip()
        if not norm:
            continue
        if _is_heading_line(norm, _WORK_SECTION_ALIASES):
            if not _is_heading_line(norm, _ACADEMIC_SECTION_ALIASES):
                start_idx = i + 1
                break
            if start_idx is None:
                start_idx = i + 1
    if start_idx is None:
        return None
    end_idx = len(lines)
    for j in range(start_idx, len(lines)):
        norm = _normalize(lines[j]).strip()
        if not norm:
            continue
        if _is_heading_line(norm, _NON_WORK_SECTION_ALIASES):
            end_idx = j
            break
    return "\n".join(lines[start_idx:end_idx])


def _union_months(intervals: list[_Interval]) -> int:
    """Sum the union of intervals in months (overlap counted once, gaps skipped)."""
    if not intervals:
        return 0
    pairs = sorted((iv.start_months, iv.end_months) for iv in intervals)
    total = 0
    cur_start, cur_end = pairs[0]
    for start, end in pairs[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total += cur_end - cur_start
            cur_start, cur_end = start, end
    total += cur_end - cur_start
    return total


def compute_years(text: str) -> int | None:
    """Return whole years of tenure spanned by date ranges in `text`.

    Scans only the work-experience section when one is detected, so education
    ranges, personal-project dates, and hobby timelines cannot inflate the
    override. Without a work heading, scans the text outside education sections.

    Returns `None` when ranges are absent or a date-like range fails to parse.
    Overlaps count once, gaps are skipped, and months are floored to whole years.
    """
    scoped = work_experience_slice(text)
    if scoped is None:
        lines: list[str] = []
        education_level: int | None = None
        headings = NORMALIZED_SECTION_NAMES | _NON_WORK_SECTION_ALIASES
        for line in text.splitlines():
            norm = _normalize(line).strip()
            level = len(norm) - len(norm.lstrip("#"))
            if _is_heading_line(norm, _EDUCATION_SECTION_ALIASES):
                education_level = level
            elif education_level is not None and (
                0 < level <= education_level or _is_heading_line(norm, headings)
            ):
                education_level = None
            if education_level is None:
                lines.append(line)
        scoped = "\n".join(lines)
    intervals = _iter_intervals(scoped)
    if not intervals:
        return None
    months = _union_months(intervals)
    if months <= 0:
        return None
    return months // 12
