"""WCAG contrast checks for the stylesheet's light and dark palettes."""

from __future__ import annotations

import re
from importlib.resources import files

import pytest

_CSS = files("gander").joinpath("ui.css").read_text(encoding="utf-8")
pytestmark = pytest.mark.fast


def _channel(c: int) -> float:
    s = c / 255
    return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _contrast_ratio(fg: str, bg: str) -> float:
    lighter, darker = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _palette(selector: str) -> dict[str, str]:
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", _CSS)
    assert match is not None
    return dict(re.findall(r"--g-([\w-]+):\s*(#[0-9a-fA-F]{6}|rgb\([^)]+\))", match.group(1)))


def _blend(fg: str, bg: str) -> str:
    match = re.fullmatch(r"rgb\((\d+) (\d+) (\d+) / ([\d.]+)\)", fg)
    assert match is not None
    r, g, b, opacity = match.groups()
    alpha = float(opacity)
    channels = (
        round(int(color) * alpha + int(bg[i : i + 2], 16) * (1 - alpha))
        for color, i in zip((r, g, b), (1, 3, 5), strict=True)
    )
    return "#" + "".join(f"{channel:02x}" for channel in channels)


def test_contrast_helper_matches_known_reference() -> None:
    assert round(_contrast_ratio("#000000", "#ffffff"), 1) == 21.0
    assert _contrast_ratio("#ffffff", "#fdba74") < 2.0


@pytest.mark.parametrize(
    ("selector", "drawn_page"), [(":root", "#c4c7c3"), ("body.dark", "#202130")]
)
def test_text_and_controls_meet_aa(selector: str, drawn_page: str) -> None:
    palette = _palette(selector)
    for surface in (palette["page"], drawn_page, palette["raised"]):
        for ink in ("fg", "fg-muted"):
            assert _contrast_ratio(palette[ink], surface) >= 4.5, (ink, surface)
        assert _contrast_ratio(_blend(palette["control-line"], surface), surface) >= 3, surface
    assert _contrast_ratio(palette["on-signal"], palette["signal"]) >= 4.5


def test_progress_distinguishes_filled_segments_from_unfilled_segments() -> None:
    for status, fill in (
        ("done", "var(--g-fg)"),
        ("running", "var(--g-signal)"),
        ("failed", "repeating-linear-gradient("),
    ):
        match = re.search(rf"\.gander-segment\.{status}\s*\{{([^}}]*)\}}", _CSS)
        assert match is not None
        assert f"background: {fill}" in match.group(1)
    for status in ("pending", "skipped"):
        assert f".gander-segment.{status}" not in _CSS


def test_report_dark_theme_is_single_source() -> None:
    # A light document with a dark OS preference still uses the light palette.
    assert "prefers-color-scheme" not in _CSS
    light, dark = _palette(":root"), _palette("body.dark")
    assert set(light) == set(dark)
    assert dark["fg"] != light["fg"]
    assert _contrast_ratio(light["fg"], light["page"]) >= 4.5
