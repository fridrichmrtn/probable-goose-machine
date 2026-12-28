from importlib.resources import files

import pytest


@pytest.mark.fast
def test_instrument_fonts_and_licenses_are_package_resources() -> None:
    fonts = files("gander").joinpath("fonts")
    for family in ("InstrumentSans", "InstrumentSerif"):
        for subset in ("latin", "latin-ext"):
            font = fonts.joinpath(f"{family}-{subset}.woff2").read_bytes()
            assert font[:4] == b"wOF2"
            assert int.from_bytes(font[8:12], "big") == len(font)
        license_text = fonts.joinpath(f"{family.lower()}-OFL.txt").read_text(encoding="utf-8")
        assert "SIL OPEN FONT LICENSE Version 1.1" in license_text
        assert "DISCLAIMER" in license_text
