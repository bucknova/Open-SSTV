# SPDX-License-Identifier: GPL-3.0-or-later
"""Where line 0's sync pulse sits, given the end of the VIS header.

Line timing itself lives in ``core/sync_tracker.py`` (sync matched filter
plus a robust line tracker). This module holds the mode geometry the
tracker is anchored on.

For modes with ``SyncPosition.LINE_START`` (Martin, Robot, PD …) a line's
sync *is* its start. For Scottie family modes (``SyncPosition.BEFORE_RED``)
the sync sits mid-line, between the blue and red scans; the per-mode
decoder is responsible for offsetting back to the line start using its
own per-channel layout.

Public API
----------
first_sync_offset_samples(spec, fs) -> float
    Distance from the start of a scan line to its sync pulse.

line0_sync_hint(spec, fs, vis_end) -> float
    Where line 0's sync pulse should sit, given the VIS end. The tracker
    anchors on it, so a missed sync on line 0 or 1 is extrapolated back to
    the right slot instead of shifting the image (v0.6.14 audit D-H1).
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

    The line tracker (``sync_tracker.LineTracker``) is anchored on it, so
    a missed line-0/1 sync is extrapolated back instead of shifting the
    whole image up (v0.6.14 audit D-H1).
    """
    return float(vis_end) + first_sync_offset_samples(spec, fs)


__all__ = [
    "first_sync_offset_samples",
    "line0_sync_hint",
]
