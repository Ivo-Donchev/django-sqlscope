"""Tiny ANSI color helper with no dependencies."""

from __future__ import annotations

import os
from typing import TextIO

_CODES = {
    "bold": "1",
    "dim": "2",
    "italic": "3",
    "reverse": "7",
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "cyan": "36",
    "gray": "90",
    "bright_red": "91",
    "bright_yellow": "93",
    "bright_blue": "94",
}


def should_use_color(stream: TextIO | None, setting: bool | None) -> bool:
    """Decide whether to colorize.

    An explicit ``setting`` wins. Otherwise honor the ``NO_COLOR`` / ``FORCE_COLOR``
    conventions, then fall back to "is the stream a terminal?".
    """
    if setting is not None:
        return setting
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    isatty = getattr(stream, "isatty", None)
    try:
        return bool(isatty and isatty())
    except ValueError:  # closed stream
        return False


class Palette:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def __call__(self, text: str, *styles: str) -> str:
        styles = tuple(s for s in styles if s)
        if not self.enabled or not styles or not text:
            return text
        codes = ";".join(_CODES[s] for s in styles)
        return f"\033[{codes}m{text}\033[0m"
