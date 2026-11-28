"""0.12.51: the owner's chat bubbles take the addressed bot's character color; white, near-white, colorless and
no-bot views get a neutral grey; the text is black or white by WCAG contrast (node runs the real page code)."""

import re

from botoffice import avatars
from botoffice.api import CHAT_PAGE

from test_characters import _node, _slice

PAGE = CHAT_PAGE.read_text()


def _code() -> str:
    return (_slice("const CHAR_SHAPES", "// the badge for emoji")
            + _slice("const OWNER_BUBBLE_GREY", "function accentColor"))


def test_owner_bubble_colors_contrast_and_greys():
    _node('''
const assert = require("assert");
const state = {};
''' + _code() + '''
const bot = (seed, extra) => ({avatar_seed: seed, ...(extra || {})});
// every palette color: a solid bubble whose ink reaches WCAG AA (4.5:1)
for (const [name, hex] of Object.entries(CHAR_COLORS)) {
  const c = ownerBubbleColors(bot("char|star|" + name));
  const ratio = contrastRatio(hexLuminance(c.bg), hexLuminance(c.ink));
  assert.ok(ratio >= 4.5, name + " " + ratio);
  if (name === "white") assert.deepEqual([c.bg, c.grey], [OWNER_BUBBLE_GREY, true]);
  else assert.deepEqual([c.bg, c.grey], [hex, false], name);
}
assert.equal(ownerBubbleColors(bot("char|star|blue")).ink, "#000000");
assert.equal(ownerBubbleColors(bot("char|star|white")).ink, "#ffffff");
// no single bot addressed, an emoji bot, an uploaded picture: grey
for (const b of [null, undefined, {}, bot("preset-2"), bot("char|star|blue", {icon_image: "image/png"})])
  assert.deepEqual(ownerBubbleColors(b), {bg: OWNER_BUBBLE_GREY, ink: "#ffffff", grey: true});
// near-white counts as white; a saturated light color does not
assert.ok(hexLuminance("#fde68a") >= NEAR_WHITE_LUMINANCE && hexLuminance("#e5e7eb") >= NEAR_WHITE_LUMINANCE);
assert.ok(hexLuminance("#facc15") < NEAR_WHITE_LUMINANCE && hexLuminance("#22d3ee") < NEAR_WHITE_LUMINANCE);
// black or white always reaches AA, whatever the color (the worst case is about 4.58:1)
for (let v = 0; v < 0x1000000; v += 0x010307) {
  const l = hexLuminance("#" + v.toString(16).padStart(6, "0"));
  assert.ok(Math.max(contrastRatio(l, 1), contrastRatio(l, 0)) >= 4.5, v.toString(16));
}
assert.equal(hexLuminance("red"), null);
// a near-white palette color (as another install might add) gives the grey bubble; a saturated light one keeps its color
CHAR_COLORS.cream = "#fde68a"; CHAR_COLORS.mist = "#e5e7eb"; CHAR_COLORS.lemon = "#fef08a"; CHAR_COLORS.sun = "#facc15";
for (const c of ["cream", "mist", "lemon"]) assert.equal(ownerBubbleColors(bot("char|star|" + c)).bg, OWNER_BUBBLE_GREY, c);
assert.deepEqual(ownerBubbleColors(bot("char|star|sun")), {bg: "#facc15", ink: "#000000", grey: false});
''')


def test_owner_bubble_css_and_wiring():
    css = re.search(r"\.msg\.user \.body \{([^}]*)\}", PAGE).group(1)
    assert "var(--owner-bubble" in css and "var(--owner-ink" in css
    assert 'paintOwnerBubbles($("thread"), bot);' in PAGE and 'paintOwnerBubbles($("thread"), null);' in PAGE
    assert ".msg.user .body .md-link, .msg.user .body a { color: inherit; }" in PAGE
    # nothing fades an owner bubble while it is sending (a translucent bubble would lose the contrast it was picked for)
    assert ".msg.user.sending { opacity" not in PAGE and ".msg.user.sending .who { opacity: .8; }" in PAGE
    # attachments are drawn beside the bubble (in the message, not in the colored body), so they keep the page's text color
    assert "showAttachment(wrap, bot.id, id)" in PAGE
    # an archived owner message is an opaque outline, not a faded colored bubble
    assert ".msg.user.archived { opacity: 1; }" in PAGE
    assert re.search(r"\.msg\.user\.archived \.body \{[^}]*background: transparent;[^}]*color: var\(--muted\)", PAGE)


def test_white_is_pickable_but_never_derived():
    assert "white" in avatars.CHAR_COLORS and "white" not in avatars.DERIVED_COLORS
    assert avatars.character_seed("pill", "white") == "char|pill|white"
    assert all(not avatars.derived_character(f"id-{i}").endswith("|white") for i in range(500))
    assert 'Object.keys(CHAR_COLORS).filter((c) => c !== "white")' in PAGE   # a new bot's random pick
