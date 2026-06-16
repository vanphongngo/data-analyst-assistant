"""Cross-cutting primitives shared by app.py and confluence.py.

Lives in its own module so confluence.py can use jlog / STYLE_GUIDE / _nice_max
without importing app.py (which would be circular). STYLE_GUIDE is only ever
MUTATED in place (never reassigned), so every importer shares the live palette.
"""
import math
import re
import time


def jlog(job: dict | None, text: str):
    """Append a line to the job's live activity feed — the user watches the
    agents think (planner decisions, every exploration query, build/QA steps)
    instead of a generic spinner."""
    if job is None:
        return
    log = job.setdefault("log", [])
    log.append({"t": round(time.time() - job.get("created", time.time()), 1),
                "s": str(text)[:500]})
    if len(log) > 400:
        del log[: len(log) - 400]


def _nice_max(v: float) -> float:
    """Round v up (with ~10% headroom) to a 'nice' ceiling so gauges read well."""
    target = abs(v) * 1.1 or 1.0
    power = 10 ** math.floor(math.log10(target))
    for mult in (1, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10):
        if mult * power >= target:
            return mult * power
    return 10 * power


STYLE_GUIDE = {
    "primary": "#3B6FE0",   # blue — hero bar, section bars, single-series charts
    "accents": ["#3B6FE0", "#16A39A", "#7C5CE0", "#E08A3C"],  # series colors, in order
    "good": "#4FA877", "warn": "#DDA13E", "bad": "#D46A62",   # threshold/insight semantics
    "muted": "#8A93A6",     # subtitles/body copy (low-saturation: _snap_hex-neutral)
    "text": "#e3e5e8",
}
_BRAND_COLORS: list[str] = []


def _rebuild_brand_colors():
    global _BRAND_COLORS
    _BRAND_COLORS = list(dict.fromkeys(
        [STYLE_GUIDE["primary"], *STYLE_GUIDE["accents"],
         STYLE_GUIDE["good"], STYLE_GUIDE["warn"], STYLE_GUIDE["bad"]]))


_rebuild_brand_colors()
_HEX6_RE = re.compile(r"#([0-9a-fA-F]{6})\b")


def _snap_hex(hex_color: str) -> str:
    """Nearest brand color by RGB distance; neutrals stay untouched."""
    try:
        r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    except Exception:
        return hex_color
    if max(r, g, b) - min(r, g, b) < 30:   # grey/white/black — not a brand decision
        return hex_color
    return min(_BRAND_COLORS, key=lambda p:
               (r - int(p[1:3], 16)) ** 2 + (g - int(p[3:5], 16)) ** 2 + (b - int(p[5:7], 16)) ** 2)


def snap_to_brand(html: str) -> str:
    """Rewrite every saturated #rrggbb in a designer HTML/text blob onto the
    brand palette."""
    return _HEX6_RE.sub(lambda m: _snap_hex("#" + m.group(1)), html or "")


# Emojis are banned from titles/headers (user style rule). Arrows (→) are NOT
# stripped — data labels like 'ISSUE -> ACCEPT' legitimately use them.
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"   # emoji & pictographs
    "☀-➿"           # misc symbols + dingbats
    "⬀-⯿"           # stars, misc
    "⌀-⏿"           # technical (⏰ ⌛)
    "\U0001F1E6-\U0001F1FF"   # flags
    "️‍"            # variation selector, ZWJ
    "]+"
)


def strip_emoji(s: str) -> str:
    return _EMOJI_RE.sub("", s or "").replace("  ", " ").strip()
