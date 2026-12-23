# SPDX-License-Identifier: GPL-3.0-or-later
"""Layout guarantees for the main window's panels."""
from __future__ import annotations

import pytest

from open_sstv.ui.rx_panel import RxPanel
from open_sstv.ui.tx_panel import TxPanel

pytestmark = pytest.mark.gui


def test_starting_tx_does_not_resize_the_panel(qtbot) -> None:
    """The progress bar used to appear in a new row and grow the window."""
    panel = TxPanel()
    qtbot.addWidget(panel)
    panel.show()
    before = panel.minimumSizeHint().height()

    panel.set_transmitting(True)
    panel.show_tx_progress(10, 100)

    assert panel._progress_bar.isVisible()
    assert panel.minimumSizeHint().height() == before


def test_receive_controls_share_one_row(qtbot) -> None:
    panel = RxPanel()
    qtbot.addWidget(panel)
    panel.resize(560, 600)
    panel.show()

    buttons = (
        panel._start_btn, panel._clear_btn, panel._decode_audio_btn, panel._save_btn
    )
    centres = [b.geometry().center().y() for b in buttons]
    assert max(centres) - min(centres) <= 1
