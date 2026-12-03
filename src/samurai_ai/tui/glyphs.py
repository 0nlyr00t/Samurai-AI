"""Semantic terminal glyphs with an explicit ASCII-only alternative."""

UNICODE = {
    "complete": "✓",
    "pending": "○",
    "active": "▶",
    "ready": "▸",
    "blocked": "✖",
    "stale": "⌛",
    "rail": "│",
    "notice": "⚑",
    "clock": "⏱",
    "tool": "▶",
    "bar-full": "▓",
    "bar-empty": "░",
    "dot": "●",
    "parallel": "∥",
    "up": "↑",
    "down": "↓",
    "separator": "·",
}

ASCII = {
    "complete": "OK",
    "pending": "o",
    "active": ">",
    "ready": ">",
    "blocked": "x",
    "stale": "",
    "rail": "|",
    "notice": "!",
    "clock": "t",
    "tool": ">",
    "bar-full": "#",
    "bar-empty": "-",
    "dot": "*",
    "parallel": "|",
    "up": "^",
    "down": "v",
    "separator": "-",
}


def glyph(name: str, *, ascii_only: bool) -> str:
    return (ASCII if ascii_only else UNICODE)[name]
