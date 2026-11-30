"""0.12.57: the sign-in pages' text colours meet WCAG AA (4.5:1) in light and dark themes."""

import re
from pathlib import Path

import pytest

CSS = (Path(__file__).resolve().parents[1] / "src" / "botoffice" / "static" / "login.css").read_text()


def _tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})", block))


def _themes() -> dict[str, dict[str, str]]:
    light_block = CSS.split("@media", 1)[0]
    dark_block = CSS.split("prefers-color-scheme: dark", 1)[1]
    light = _tokens(light_block)
    dark = {**light, **_tokens(dark_block.split("}\n}", 1)[0])}
    return {"light": light, "dark": dark}


def _lum(hex_colour: str) -> float:
    chans = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


# (foreground token, background token, minimum ratio)
PAIRS = [(fg, bg, 4.5) for fg in ("text", "muted", "link", "error") for bg in ("card", "page")]
PAIRS += [("text", "field", 4.5), ("placeholder", "field", 4.5), ("btn-text", "btn", 4.5),
          ("link", "field", 4.5), ("btn-off-text", "btn-off", 4.5),  # disabled buttons, no opacity
          ("border", "field", 3.0), ("border", "card", 3.0)]  # input outline: WCAG 1.4.11 non-text


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("fg,bg,minimum", PAIRS)
def test_login_colours_meet_wcag_aa(theme, fg, bg, minimum):
    tok = _themes()[theme]
    ratio = contrast(tok[fg], tok[bg])
    assert ratio >= minimum, f"{theme}: --{fg} {tok[fg]} on --{bg} {tok[bg]} is {ratio:.2f}:1"


def test_dark_theme_overrides_every_background():
    light, dark = _themes()["light"], _themes()["dark"]
    for name in ("page", "card", "field", "text", "muted", "link", "error", "placeholder"):
        assert dark[name] != light[name], name


def test_no_hardcoded_colours_outside_tokens():
    # everything except the two `:root { ... }` token blocks
    rules = re.sub(r":root\s*\{[^}]*\}", "", CSS)
    assert "--card:" not in rules and "--text:" not in rules, "token blocks not stripped"
    assert not re.findall(r"(?<![-\w])color\s*:\s*#", rules), "use the --tokens so the contrast test covers it"
    # pre-0.12.57 bug: a later hardcoded `.card { background: #fff }` beat the dark-mode override, leaving
    # near-white dark-theme text on a white card (1.1:1)
    assert not re.findall(r"background(?:-color)?\s*:\s*#", rules), "backgrounds must come from the theme tokens too"


def test_disabled_buttons_use_tokens_not_opacity():
    assert "opacity: .6" not in CSS
    assert "button:disabled { background: var(--btn-off); color: var(--btn-off-text);" in CSS
