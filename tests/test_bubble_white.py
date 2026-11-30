"""0.12.59 (Joshua, Nov 30): chat text is white on both sides. Bot replies are white on dark grey (#2a2a2a), the
owner's bubbles white on the bot's colour (darkened when needed, see test_owner_bubble.py); links, code and quotes
inside a bubble and the grey meta lines around the bubbles stay at WCAG AA (4.5:1)."""

import re

from botoffice.api import CHAT_PAGE

from test_characters import _node, _slice

PAGE = CHAT_PAGE.read_text()
ROOT = re.search(r":root \{([^}]*)\}", PAGE).group(1)
TOKENS = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", ROOT))


def _lum(hex_: str) -> float:
    def lin(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    n = int(hex_.lstrip("#"), 16)
    return 0.2126 * lin(n >> 16 & 255) + 0.7152 * lin(n >> 8 & 255) + 0.0722 * lin(n & 255)


def _ratio(a: str, b: str) -> float:
    la, lb = _lum(a), _lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _over(rgba: tuple[int, int, int, float], base: str) -> str:
    """an rgba() layer composited over a solid colour"""
    n = int(base.lstrip("#"), 16)
    r, g, b, a = rgba
    mix = [round(c * a + o * (1 - a)) for c, o in zip((r, g, b), (n >> 16 & 255, n >> 8 & 255, n & 255))]
    return "#" + "".join(f"{v:02x}" for v in mix)


def _rule(selector: str) -> str:
    return re.search(re.escape(selector) + r" \{([^}]*)\}", PAGE).group(1)


def test_tokens_are_white_on_dark_grey():
    assert TOKENS["bubble-ink"].lower() == "#ffffff"
    assert TOKENS["bubble-bot"].lower() == "#2a2a2a"
    assert _ratio(TOKENS["bubble-ink"], TOKENS["bubble-bot"]) >= 4.5      # 14.35:1
    assert _ratio(TOKENS["bubble-muted"], TOKENS["bubble-bot"]) >= 4.5    # quotes inside a bot bubble, 7.29:1
    # the bubble stands out from the near-black page
    assert _lum(TOKENS["bubble-bot"]) > _lum(TOKENS["bg"])


def test_bot_bubble_css_uses_the_tokens():
    both = _rule(".msg.assistant .body, .agent-bubble")
    assert "background: var(--bubble-bot)" in both and "color: var(--bubble-ink)" in both
    # links inside follow the white text (underlined by .md a.md-link), quotes use the light grey
    assert ".msg.assistant .body .md-link, .msg.assistant .body a, .agent-bubble .md-link, .agent-bubble a { color: inherit; }" in PAGE
    assert "text-decoration: underline" in _rule(".md a.md-link")
    assert "color: var(--bubble-muted)" in _rule(".msg.assistant .body blockquote, .agent-bubble blockquote")
    # nothing later in the sheet paints a bot bubble's background or text another colour
    for sel in (".msg.assistant .body", ".agent-bubble"):
        sheet = re.sub(r"/\*.*?\*/", "", PAGE[:PAGE.index("</style>")], flags=re.S)
        for m in re.finditer(r"([^{}]+)\{([^}]*)\}", sheet):
            sels = [s.strip() for s in m.group(1).split(",")]
            if sel in sels and not m.group(1).strip().startswith(".msg.assistant .body, .agent-bubble"):
                assert not re.search(r"(^|;)\s*(color|background)\s*:", m.group(2)), m.group(0)


def test_code_inside_bubbles_keeps_aa():
    ink, bot = TOKENS["bubble-ink"], TOKENS["bubble-bot"]
    inline = re.search(r"background: rgba\((\d+),(\d+),(\d+),([.\d]+)\)", _rule(".md code")).groups()
    block = re.search(r"background: rgba\((\d+),(\d+),(\d+),([.\d]+)\)", _rule(".md pre.md-code")).groups()
    owner = re.search(r"background: rgba\((\d+),(\d+),(\d+),([.\d]+)\)", _rule(".msg.user .body code, .msg.user .body th")).groups()
    layer = lambda g: (int(g[0]), int(g[1]), int(g[2]), float(g[3]))  # noqa: E731
    assert _ratio(ink, _over(layer(inline), bot)) >= 4.5
    assert _ratio(ink, _over(layer(block), bot)) >= 4.5
    # owner bubbles: the code layers only darken, so they keep (or raise) white's contrast on the bubble colour
    for green in ("#178841", "#8c720c", "#4b5563"):
        assert _ratio(ink, _over(layer(owner), green)) >= _ratio(ink, green) >= 4.5
        assert _ratio(ink, _over(layer(block), green)) >= 4.5
    assert "rgba(255,255,255" not in _rule(".msg.user .body code, .msg.user .body th")


def test_meta_lines_stay_muted_but_readable():
    # the sender line, system/status lines ("Enabled routine ...") and the live status: --muted on the page
    assert "color: var(--muted)" in _rule(".msg .who")
    assert "color: var(--muted)" in _rule(".msg.system .body")
    assert _ratio(TOKENS["muted"], TOKENS["bg"]) >= 4.5       # 6.18:1
    assert _ratio(TOKENS["muted"], TOKENS["panel"]) >= 4.5    # the live-turn status row


def test_owner_and_bot_text_in_the_real_page_code():
    """user + bot side, with a light bot colour (yellow) that needs a darker bubble for white text"""
    _node('''
const assert = require("assert");
const state = {};
''' + _slice("const CHAR_SHAPES", "// the badge for emoji") + _slice("const OWNER_BUBBLE_GREY", "function accentColor") + '''
const bot = (c) => ({avatar_seed: "char|blob|" + c});
const yellow = ownerBubbleColors(bot("yellow"));
assert.equal(yellow.ink, "#ffffff");
assert.notEqual(yellow.bg, CHAR_COLORS.yellow);                       // darkened, not the light #facc15
assert.ok(contrastRatio(hexLuminance(CHAR_COLORS.yellow), 1) < 4.5);
assert.ok(contrastRatio(hexLuminance(yellow.bg), 1) >= 4.5);
const green = ownerBubbleColors(bot("green"));
assert.ok(contrastRatio(hexLuminance(green.bg), 1) >= 4.5 && green.ink === "#ffffff");
// the bot side: white on #2a2a2a
assert.ok(contrastRatio(hexLuminance("#2a2a2a"), hexLuminance("#ffffff")) >= 4.5);
// paintOwnerBubbles sets the white ink on the thread
const props = {}; const node = {style: {setProperty: (k, v) => { props[k] = v; }}, dataset: {}};
paintOwnerBubbles(node, bot("yellow"));
assert.deepEqual(props, {"--owner-bubble": yellow.bg, "--owner-ink": "#ffffff"});
''')
