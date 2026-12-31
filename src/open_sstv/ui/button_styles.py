# SPDX-License-Identifier: GPL-3.0-or-later
"""Emphasis for the few buttons that matter most.

Everything else keeps the platform's native look.  Colours come from the
system palette where possible, so they follow light and dark mode.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PySide6.QtWidgets import QPushButton

_BASE = (
    "QPushButton { font-weight: 600; padding: 4px 16px; border-radius: 5px;"
    " border: 1px solid %(bg)s; background: %(bg)s; color: %(fg)s; }"
    "QPushButton:hover, QPushButton:focus { border-color: palette(text); }"
    "QPushButton:pressed { padding-top: 5px; padding-bottom: 3px; }"
    # Mid grey, not palette(mid): that is near-black in dark mode.
    "QPushButton:disabled { border-color: rgba(128, 128, 128, 120);"
    " background: transparent; color: rgb(128, 128, 128); }"
)

_PRIMARY = _BASE % {"bg": "palette(highlight)", "fg": "palette(highlighted-text)"}
_STOP = _BASE % {"bg": "#c62828", "fg": "white"}


def style_primary(button: QPushButton) -> None:
    """Mark *button* as its panel's main action."""
    button.setStyleSheet(_PRIMARY)


def style_stop(button: QPushButton) -> None:
    """Red while enabled, so Stop stands out only when there is a TX to stop."""
    button.setStyleSheet(_STOP)


__all__ = ["style_primary", "style_stop"]
