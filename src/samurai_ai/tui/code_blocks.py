"""Fenced code extraction shared by journal copy actions."""

from __future__ import annotations

import re


def code_blocks(text: str) -> list[str]:
    """Complete fenced blocks in source order, without the fence lines."""
    return [
        match.rstrip("\n")
        for match in re.findall(r"```[^\n]*\n(.*?)```", text, flags=re.DOTALL)
    ]


__all__ = ["code_blocks"]
