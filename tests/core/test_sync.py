# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for ``open_sstv.core.sync`` — the line-0 anchor geometry.

Line timing itself (matched filter + tracker, missed syncs, drift, noise)
is tested in ``test_sync_tracker.py``.
"""
from __future__ import annotations

import pytest

from open_sstv.core.modes import MODE_TABLE, Mode
from open_sstv.core.sync import first_sync_offset_samples, line0_sync_hint


def test_line0_hint_scottie_offset() -> None:
    spec = MODE_TABLE[Mode.SCOTTIE_S1]
    # sep + G + sep + B = 1.5 + 138.24 + 1.5 + 138.24 ms
    assert line0_sync_hint(spec, 48_000, 0) == pytest.approx(279.48 * 48)
    assert line0_sync_hint(MODE_TABLE[Mode.MARTIN_M1], 48_000, 123) == 123.0


@pytest.mark.parametrize("mode", [m for m in Mode if m.value.startswith(("martin", "pd", "robot"))])
def test_line_start_modes_have_no_sync_offset(mode: Mode) -> None:
    assert first_sync_offset_samples(MODE_TABLE[mode], 48_000) == 0.0
