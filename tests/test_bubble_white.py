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
    # the bubble stands out from the near-black page
    assert _lum(TOKENS["bubble-bot"]) > _lum(TOKENS["bg"])


def _specificity(selector: str) -> tuple[int, int, int]:
    s = re.sub(r"::?[\w-]+(\([^)]*\))?", lambda m: " .x" if not m.group(0).startswith("::") else " y", selector)
    return (s.count("#"), len(re.findall(r"\.[\w-]+|\[[^\]]+\]", s)), len(re.findall(r"(?:^|[\s>+~])([a-z][\w-]*)", s)))


LINKS = ".msg.assistant .body a.md-link, .msg.assistant .body a, .agent-bubble .md a.md-link, .agent-bubble .md a"
QUOTES = ".msg.assistant .body blockquote, .agent-bubble .md blockquote"


def test_bot_bubble_css_uses_the_tokens():
    both = _rule(".msg.assistant .body, .agent-bubble")
    assert "background: var(--bubble-bot)" in both and "color: var(--bubble-ink)" in both
    # links and quotes inside follow the white text (links stay underlined by .md a.md-link)
    assert "color: inherit" in _rule(LINKS)
    assert "color: inherit" in _rule(QUOTES) and "border-left-color: var(--muted)" in _rule(QUOTES)
    assert "text-decoration: underline" in _rule(".md a.md-link")
    assert _ratio(TOKENS["muted"], TOKENS["bubble-bot"]) >= 3     # the quote bar, a non-text mark (4.69:1)


def test_bubble_rules_out_rank_the_generic_markdown_colours():
    """Codex review r2: ".agent-bubble .md-link" lost to the later ".md a.md-link" (links stayed blue). Each bubble
    selector must be more specific than the generic rule that colours the same element, since it comes earlier."""
    assert _specificity(".md a.md-link") == (0, 2, 1) and _specificity(".agent-bubble a") == (0, 1, 1)
    md_links = [sel for sel in LINKS.split(", ") if sel.endswith("a.md-link")]   # the plain "a" ones: no generic rival
    assert len(md_links) == 2
    for sel in md_links:
        assert _specificity(sel) > _specificity(".md a.md-link"), sel
    for sel in QUOTES.split(", "):
        assert _specificity(sel) > _specificity(".md blockquote"), sel
    assert PAGE.index(LINKS) < PAGE.index(".md a.md-link {") and PAGE.index(QUOTES) < PAGE.index(".md blockquote {")


def test_faded_states_keep_white_text_readable():
    # archived bot replies are not faded (Codex review r2), like archived owner bubbles since 0.12.51
    assert _rule(".msg.archived").strip() == "opacity: .5;"
    assert _rule(".msg.assistant.archived").strip() == "opacity: 1;"
    assert "outline" in _rule(".msg.assistant.archived .body") and "opacity" not in _rule(".msg.assistant.archived .body")
    # progress lines ("say") stay at 72%: white text, and white on inline code, still reach AA over the page
    alpha = float(re.search(r"opacity: ([.\d]+)", _rule(".msg.progress")).group(1))
    bg = TOKENS["bg"]
    n = lambda h: (int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16))  # noqa: E731
    bubble = _over((*n(TOKENS["bubble-bot"]), alpha), bg)
    code = _over((*n(_over((127, 127, 127, .18), TOKENS["bubble-bot"])), alpha), bg)
    text = _over((255, 255, 255, alpha), bg)
    assert _ratio(text, bubble) >= 4.5 and _ratio(text, code) >= 4.5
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
