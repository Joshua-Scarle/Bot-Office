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


def test_no_faded_message_states():
    """Codex review r2/r3: archived (50%) and progress (72%) messages were faded as a whole, which took quotes and the
    grey "who" line (--muted, 12px) below AA. They are opaque now; an outline / a "progress" tag marks them."""
    sheet = re.sub(r"/\*.*?\*/", "", PAGE[:PAGE.index("</style>")], flags=re.S)
    for m in re.finditer(r"([^{}]+)\{([^}]*)\}", sheet):
        if re.search(r"\.msg\b", m.group(1)) and re.search(r"(^|;)\s*opacity\s*:", m.group(2)):
            sels = m.group(1).strip()
            # only controls and decorations may fade, never a message, its body or its "who" line
            assert not re.search(r"\.msg(\.[\w-]+)*\s*(\.(body|who))?\s*$", sels.split(",")[-1].strip()), m.group(0)
    assert "outline: 2px dashed var(--muted)" in _rule(".msg.archived .body")
    assert 'el("span", "tag", "progress")' in PAGE
