# SPDX-License-Identifier: GPL-3.0-or-later
"""Estimate the sync position for line 0 from the end of the VIS header.

The matched filter and line tracker in ``core/sync_tracker.py`` use the
mode's scan layout to locate the first sync.

In ``SyncPosition.LINE_START`` modes (Martin, Robot, PD, and others),
sync marks the start of each line. In Scottie modes
(``SyncPosition.BEFORE_RED``), sync falls between the blue and red scans.
The mode decoder uses the channel layout to recover the line start.

Public API
----------
first_sync_offset_samples(spec, fs) -> float
    Distance from the start of a scan line to its sync pulse.

line0_sync_hint(spec, fs, vis_end) -> float
    Expected sync position for line 0 relative to the VIS end. This reference
    preserves line numbering if the sync on line 0 or 1 is missing.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from open_sstv.core.modes import SyncPosition

if TYPE_CHECKING:
    from open_sstv.core.modes import ModeSpec


def first_sync_offset_samples(spec: ModeSpec, fs: int) -> float:
    """Distance from the start of a scan line to its sync pulse, in samples.

    Zero for ``LINE_START`` modes. For Scottie (``BEFORE_RED``) the sync
    follows separator + G + separator + B, so line 0's sync sits that far
    after the VIS. Uses the spec layout (``scan = (line − sync − 3·sep)/3``);
    PySSTV's old split put the same channel *starts* in the same places,
    so this is right for audio from either encoder.
    """
    if spec.sync_position == SyncPosition.BEFORE_RED:
        scan_ms = (
            spec.line_time_ms - spec.sync_pulse_ms - 3.0 * spec.sync_porch_ms
        ) / 3.0
        return 2.0 * (spec.sync_porch_ms + scan_ms) / 1000.0 * fs
    return 0.0


def line0_sync_hint(spec: ModeSpec, fs: int, vis_end: float) -> float:
    """Expected sample index of line 0's sync pulse, given the VIS end.

    ``sync_tracker.LineTracker`` uses this position to extrapolate missing
    syncs on lines 0 and 1 without shifting the image up.
    """
    return float(vis_end) + first_sync_offset_samples(spec, fs)


__all__ = [
    "first_sync_offset_samples",
    "line0_sync_hint",
]
