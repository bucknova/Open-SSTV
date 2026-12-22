# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for SettingsDialog BZ-series fixes.

BZ-01: reject() must terminate any rigctld process launched during the dialog
       session and clear _rigctld_proc to None.
BZ-02: _refresh_banner_preview must use the live callsign widget value, not
       the stale self._config.callsign value captured at dialog construction.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from open_sstv.config.schema import AppConfig
from open_sstv.ui.settings_dialog import SettingsDialog

pytestmark = pytest.mark.gui


@pytest.fixture
def default_config() -> AppConfig:
    return AppConfig(callsign="W0AEZ")


@pytest.fixture
def dialog(qtbot, default_config: AppConfig) -> SettingsDialog:
    dlg = SettingsDialog(config=default_config, rig_connected=False)
    qtbot.addWidget(dlg)
    return dlg


# ---------------------------------------------------------------------------
# BZ-01: orphan rigctld process
# ---------------------------------------------------------------------------


class TestRejectKillsRigctld:
    """reject() must call _stop_rigctld() so no orphan process is left."""

    def test_reject_with_no_process_does_not_crash(self, dialog: SettingsDialog) -> None:
        """Baseline: reject() with no process launched is a no-op."""
        assert dialog._rigctld_proc is None
        dialog.reject()  # must not raise
        assert dialog._rigctld_proc is None

    def test_reject_terminates_launched_process(
        self, dialog: SettingsDialog
    ) -> None:
        """After _launch_rigctld, reject() must kill the subprocess."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.wait.return_value = 0

        with patch("subprocess.Popen", return_value=mock_proc), patch(
            "open_sstv.radio.rigctld_launcher.find_rigctld_executable",
            return_value="/usr/bin/rigctld",
        ):
            # Simulate picking a radio model so the launch guard passes
            dialog._custom_model_id.setValue(1035)
            dialog._launch_rigctld()

        assert dialog._rigctld_proc is not None, "process should be stored after launch"

        dialog.reject()

        assert dialog._rigctld_proc is None, "reject() must clear _rigctld_proc"
        mock_proc.terminate.assert_called_once()

    def test_accept_does_not_kill_process(
        self, dialog: SettingsDialog
    ) -> None:
        """accept() must NOT kill the process — ownership passes to MainWindow."""
        mock_proc = MagicMock()
        mock_proc.pid = 12345
        mock_proc.wait.return_value = 0

        with patch("subprocess.Popen", return_value=mock_proc), patch(
            "open_sstv.radio.rigctld_launcher.find_rigctld_executable",
            return_value="/usr/bin/rigctld",
        ):
            dialog._custom_model_id.setValue(1035)
            dialog._launch_rigctld()

        assert dialog._rigctld_proc is mock_proc

        # accept() must leave the process alive for MainWindow to adopt
        dialog.accept()

        mock_proc.terminate.assert_not_called()
        # rigctld_process property still returns it
        assert dialog.rigctld_process is mock_proc


# ---------------------------------------------------------------------------
# BZ-02: banner preview uses live callsign, not config.callsign
# ---------------------------------------------------------------------------


class TestBannerPreviewLiveCallsign:
    """_refresh_banner_preview must pass the live callsign text, not config."""

    def test_preview_uses_widget_value(
        self, dialog: SettingsDialog, default_config: AppConfig
    ) -> None:
        """Changing the callsign widget must change what the preview renders."""
        captured_callsigns: list[str] = []

        def _fake_apply_tx_banner(source, version, callsign, *args, **kwargs):
            captured_callsigns.append(callsign)
            # Return a minimal 320×240 image to satisfy the preview logic
            from PIL import Image
            return Image.new("RGB", (320, 240), (0x80, 0x80, 0x80))

        with patch(
            "open_sstv.ui.settings_dialog.apply_tx_banner",
            side_effect=_fake_apply_tx_banner,
        ):
            # Change the callsign to something different from the config
            dialog._callsign.setText("N0CALL")
            dialog._refresh_banner_preview()

        assert captured_callsigns, "apply_tx_banner should have been called"
        assert captured_callsigns[-1] == "N0CALL", (
            f"preview should use live callsign 'N0CALL', got {captured_callsigns[-1]!r}"
        )
        assert captured_callsigns[-1] != default_config.callsign, (
            "preview must not use the stale config.callsign"
        )

    def test_preview_strips_and_uppercases(
        self, dialog: SettingsDialog
    ) -> None:
        """Callsign passed to the preview is stripped and upper-cased."""
        captured: list[str] = []

        def _fake(source, version, callsign, *args, **kwargs):
            captured.append(callsign)
            from PIL import Image
            return Image.new("RGB", (320, 240), (0x80, 0x80, 0x80))

        with patch("open_sstv.ui.settings_dialog.apply_tx_banner", side_effect=_fake):
            dialog._callsign.setText("  w0aez  ")
            dialog._refresh_banner_preview()

        assert captured[-1] == "W0AEZ"

    def test_textchanged_triggers_preview_refresh(
        self, dialog: SettingsDialog
    ) -> None:
        """textChanged on _callsign must trigger a banner preview refresh."""
        call_count = [0]
        original = dialog._refresh_banner_preview

        def _counting_refresh():
            call_count[0] += 1
            original()

        dialog._refresh_banner_preview = _counting_refresh  # type: ignore[method-assign]

        before = call_count[0]
        dialog._callsign.setText("KD9ABC")
        after = call_count[0]

        assert after > before, "textChanged should have triggered _refresh_banner_preview"


# ---------------------------------------------------------------------------
# v0.3.3 — minimum width bumped 480 → 640 so the rigctld group renders
# without truncation at default size
# ---------------------------------------------------------------------------


class TestRigctldGroupFitsAtDefaultWidth:
    """The Radio tab's rigctld group has a long title ("rigctld — Hamlib
    Daemon"), a wrapped help paragraph, a verbose checkbox label
    ("Auto-launch rigctld on Connect"), and a multi-button row.  At the
    pre-v0.3.3 minimum of 480 px these all clipped and the user had to
    drag the dialog wider before they could read the panel.

    The fix is a higher floor on the dialog's minimum width.  These
    tests pin that floor and the size-hint fit so a future refactor
    that re-narrows the dialog or adds longer labels gets caught here.
    """

    def test_minimum_width_is_at_least_640(self, dialog: SettingsDialog) -> None:
        assert dialog.minimumWidth() >= 640

    def test_rigctld_group_title_is_the_expected_string(
        self, dialog: SettingsDialog
    ) -> None:
        """Sanity: the title we sized the dialog around hasn't changed.
        If a future commit extends or renames it, the width budget may
        need re-evaluating."""
        assert dialog._rigctld_group.title() == "rigctld — Hamlib Daemon"

    def test_rigctld_help_label_has_room_for_three_wrapped_lines(
        self, dialog: SettingsDialog
    ) -> None:
        """v0.3.5 regression: the rigctld help QLabel has setWordWrap(True)
        but Qt underestimates its height inside a QFormLayout, so the
        third wrapped line ("Hamlib installed.") was getting clipped at
        the top of the label box.  We reserve room for ~3 lines of
        wrapped text using font metrics; this test pins that the
        minimum height is at least that much so a future refactor that
        drops the explicit minimum reverts the clip."""
        from PySide6.QtWidgets import QLabel
        # The help label is the only QLabel inside the rigctld group
        # whose text mentions "Hamlib".
        help_labels = [
            lbl for lbl in dialog._rigctld_group.findChildren(QLabel)
            if "Hamlib" in lbl.text()
        ]
        assert len(help_labels) == 1, (
            f"expected one help label in rigctld group, found {len(help_labels)}"
        )
        help_label = help_labels[0]
        fm_h = help_label.fontMetrics().height()
        # Minimum height must accommodate at least ~3 wrapped lines.
        assert help_label.minimumHeight() >= fm_h * 3, (
            f"rigctld help label minimumHeight={help_label.minimumHeight()} "
            f"is below 3 line-heights ({fm_h} px each); wrapped text will "
            f"clip when the dialog is at its minimum width"
        )

    def test_rigctld_group_size_hint_fits_minimum_width(
        self, dialog: SettingsDialog
    ) -> None:
        """Qt's preferred size for the rigctld group must fit within the
        dialog's minimum width, with a small margin reserved for the
        QTabWidget frame and dialog padding.  If a future change adds a
        wider widget, sizeHint().width() will exceed this budget and
        signal that the floor needs another bump."""
        # Conservative margin: the QTabWidget frame and dialog content
        # margins together reserve roughly 30 px on most platforms.
        margin = 30
        hint_w = dialog._rigctld_group.sizeHint().width()
        budget = dialog.minimumWidth() - margin
        assert hint_w <= budget, (
            f"rigctld group sizeHint width {hint_w} exceeds "
            f"available budget {budget} (dialog min {dialog.minimumWidth()})"
        )


# ---------------------------------------------------------------------------
# v0.3.4 — General tab as the first settings tab
# ---------------------------------------------------------------------------


class TestGeneralTabIsFirst:
    """The new General tab consolidates app-level settings (identity,
    default TX mode, update checker) on the first tab, with Audio /
    Radio / Images focused on their own domains."""

    def test_general_tab_is_present(self, dialog: SettingsDialog) -> None:
        from PySide6.QtWidgets import QTabWidget
        tabs = dialog.findChild(QTabWidget)
        assert tabs is not None
        labels = [tabs.tabText(i) for i in range(tabs.count())]
        assert "General" in labels

    def test_general_tab_is_at_index_zero(self, dialog: SettingsDialog) -> None:
        from PySide6.QtWidgets import QTabWidget
        tabs = dialog.findChild(QTabWidget)
        assert tabs is not None
        assert tabs.tabText(0) == "General"

    def test_tab_order_general_audio_radio_images_logging(
        self, dialog: SettingsDialog
    ) -> None:
        from PySide6.QtWidgets import QTabWidget
        tabs = dialog.findChild(QTabWidget)
        labels = [tabs.tabText(i) for i in range(tabs.count())]
        # v0.4 appends the Logging tab after the four domain tabs;
        # v0.6 (Phase 2b) appends Remote after that.
        assert labels == ["General", "Audio", "Radio", "Images", "Logging", "Remote"]


class TestIdentityGroupOnGeneralTab:
    """Identity group: callsign + the three new operator-info fields."""

    def test_callsign_widget_still_findable(
        self, dialog: SettingsDialog
    ) -> None:
        """Existing tests grab `dialog._callsign` directly — the move
        from Radio tab to General tab must not change the attribute name."""
        assert dialog._callsign is not None
        assert dialog._callsign.text() == "W0AEZ"

    def test_operator_name_widget_exists(
        self, dialog: SettingsDialog
    ) -> None:
        assert dialog._operator_name is not None
        assert dialog._operator_name.text() == ""

    def test_grid_square_widget_exists(
        self, dialog: SettingsDialog
    ) -> None:
        assert dialog._grid_square is not None
        assert dialog._grid_square.maxLength() == 8  # extended square

    def test_qth_widget_exists(self, dialog: SettingsDialog) -> None:
        assert dialog._qth is not None
        assert dialog._qth.text() == ""

    def test_pre_populated_from_config(
        self, qtbot
    ) -> None:
        """If AppConfig already carries operator info, the General tab's
        widgets pre-populate from those values."""
        cfg = AppConfig(
            callsign="W0AEZ",
            operator_name="Kevin",
            grid_square="EM29",
            qth="Kansas City, MO",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._callsign.text() == "W0AEZ"
        assert dlg._operator_name.text() == "Kevin"
        assert dlg._grid_square.text() == "EM29"
        assert dlg._qth.text() == "Kansas City, MO"


class TestResultConfigIncludesOperatorInfo:
    """``result_config()`` must return AppConfig with the operator-info
    fields populated from the General tab widgets."""

    def test_empty_widgets_yield_empty_strings(
        self, dialog: SettingsDialog
    ) -> None:
        cfg = dialog.result_config()
        assert cfg.operator_name == ""
        assert cfg.grid_square == ""
        assert cfg.qth == ""

    def test_populated_widgets_propagate_to_result(
        self, dialog: SettingsDialog
    ) -> None:
        dialog._operator_name.setText("Kevin")
        dialog._grid_square.setText("em29")
        dialog._qth.setText("  Kansas City, MO  ")
        cfg = dialog.result_config()
        assert cfg.operator_name == "Kevin"
        assert cfg.grid_square == "EM29"  # uppercased on save
        assert cfg.qth == "Kansas City, MO"  # whitespace stripped


class TestRadioTabPttGroupRenamed:
    """After moving Callsign out, the Radio tab's group is just "PTT" —
    no longer "PTT / Identity"."""

    def test_callsign_not_in_radio_tab_ptt_group(
        self, dialog: SettingsDialog
    ) -> None:
        """The Callsign widget should not be a descendant of any group
        box on the Radio tab — it lives on the General tab now."""
        from PySide6.QtWidgets import QGroupBox
        # Find every group box; verify the one titled "PTT" doesn't
        # contain the callsign widget.
        for group in dialog.findChildren(QGroupBox):
            if group.title() == "PTT":
                assert dialog._callsign not in group.findChildren(
                    type(dialog._callsign)
                )

    def test_ptt_group_title_is_just_ptt(self, dialog: SettingsDialog) -> None:
        from PySide6.QtWidgets import QGroupBox
        titles = [g.title() for g in dialog.findChildren(QGroupBox)]
        # The renamed group is present; the old title is gone.
        assert "PTT" in titles
        assert "PTT / Identity" not in titles


class TestImagesTabHasNoUpdatesGroup:
    """The Updates group moved from Images to General; the Images tab
    must no longer carry an Updates QGroupBox."""

    def test_no_updates_group_on_images(
        self, dialog: SettingsDialog
    ) -> None:
        from PySide6.QtWidgets import QGroupBox
        titles = [g.title() for g in dialog.findChildren(QGroupBox)]
        # "Updates" still appears once — on the General tab, not Images.
        # Counting > 1 would mean we duplicated; counting 0 would mean
        # we lost the move target.
        assert titles.count("Updates") == 1


class TestDefaultTxModeOnGeneralTab:
    """``default_tx_mode`` was on the Images tab pre-v0.3.4; it now
    lives on General with the same widget attribute name (``_tx_mode``)
    so existing autosave-preview wiring keeps working."""

    def test_tx_mode_widget_still_findable(
        self, dialog: SettingsDialog
    ) -> None:
        assert dialog._tx_mode is not None

    def test_tx_mode_pre_selects_config_value(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", default_tx_mode="robot_36")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._tx_mode.currentData() == "robot_36"

    def test_tx_mode_propagates_to_result_config(
        self, dialog: SettingsDialog
    ) -> None:
        idx = dialog._tx_mode.findData("scottie_s1")
        assert idx >= 0
        dialog._tx_mode.setCurrentIndex(idx)
        cfg = dialog.result_config()
        assert cfg.default_tx_mode == "scottie_s1"


class TestAutosavePatternHelpButton:
    """v0.3.4 polish: a "?" button next to the filename template field
    surfaces the token reference more discoverably than the hover-only
    tooltip — macOS Qt sometimes fails to show QLineEdit tooltips
    reliably and new users don't know to hover."""

    def test_help_button_exists(self, dialog: SettingsDialog) -> None:
        assert dialog._autosave_pattern_help_btn is not None

    def test_help_button_has_question_mark_label(
        self, dialog: SettingsDialog
    ) -> None:
        assert dialog._autosave_pattern_help_btn.text() == "?"

    def test_help_button_sits_next_to_pattern_field(
        self, dialog: SettingsDialog
    ) -> None:
        """Both the field and button must share a parent layout so they
        appear on the same form row.  We assert their parent widget is
        the same (the row container)."""
        assert dialog._autosave_pattern.parentWidget() is (
            dialog._autosave_pattern_help_btn.parentWidget()
        )

    def test_help_button_click_invokes_message_box(
        self, dialog: SettingsDialog
    ) -> None:
        """Clicking the button calls QMessageBox.information with content
        that includes the token reference (<tt>%d</tt>, <tt>%c</tt>, etc.).
        We patch QMessageBox.information so the test doesn't actually
        pop a modal dialog."""
        with patch(
            "open_sstv.ui.settings_dialog.QMessageBox.information"
        ) as mock_info:
            dialog._autosave_pattern_help_btn.click()
            assert mock_info.called
            args, _kwargs = mock_info.call_args
            # args[0] is the parent widget; args[1] is the title;
            # args[2] is the body text.
            assert args[0] is dialog
            assert "Filename Template" in args[1]
            body = args[2]
            # Spot-check that the body lists the load-bearing tokens.
            for token in ("%d", "%t", "%c", "%m", "%%"):
                assert token in body, f"help body missing token reference {token!r}"


# ---------------------------------------------------------------------------
# v0.4: Logging tab + logbook settings
# ---------------------------------------------------------------------------


class TestLoggingTab:
    def test_logging_tab_exists(self, qtbot, dialog: SettingsDialog) -> None:
        from PySide6.QtWidgets import QTabWidget

        tabs = dialog.findChild(QTabWidget)
        labels = [tabs.tabText(i) for i in range(tabs.count())]
        assert "Logging" in labels

    def test_log_level_round_trip(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", log_level="WARNING")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._log_level_combo.currentData() == "WARNING"
        dlg._log_level_combo.setCurrentIndex(dlg._log_level_combo.findData("DEBUG"))
        assert dlg.result_config().log_level == "DEBUG"

    def test_unknown_level_falls_back_to_info_in_combo(self, qtbot) -> None:
        # AppConfig.__post_init__ normalises unknown levels to INFO
        # before the dialog ever sees them.
        cfg = AppConfig(callsign="W0AEZ", log_level="bogus")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._log_level_combo.currentData() == "INFO"


class TestLogbookSettings:
    def test_auto_log_round_trip(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", auto_log_qsos=True)
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._auto_log_check.isChecked()
        dlg._auto_log_check.setChecked(False)
        assert dlg.result_config().auto_log_qsos is False

    def test_logbook_db_path_preserved_without_ui(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ")
        cfg.logbook_db_path = "/tmp/custom-logbook.db"
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg.result_config().logbook_db_path == "/tmp/custom-logbook.db"

    def test_rx_capture_prompt_round_trip(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", rx_capture_prompt="in_qso")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._rx_capture_combo.currentData() == "in_qso"
        dlg._rx_capture_combo.setCurrentIndex(dlg._rx_capture_combo.findData("never"))
        assert dlg.result_config().rx_capture_prompt == "never"

    def test_rx_capture_prompt_unknown_falls_back_to_always(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", rx_capture_prompt="bogus")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        # __post_init__ already normalised it.
        assert dlg._rx_capture_combo.currentData() == "always"


class TestRemoteTab:
    """Phase 2b: the Remote tab enables remote access and — critically —
    round-trips the remote_* fields so a settings save no longer resets
    them to defaults."""

    def test_remote_tab_present(self, dialog: SettingsDialog) -> None:
        from PySide6.QtWidgets import QTabWidget

        tabs = dialog.findChild(QTabWidget)
        titles = [tabs.tabText(i) for i in range(tabs.count())]
        assert "Remote" in titles

    def test_prepopulated_from_config(self, qtbot) -> None:
        cfg = AppConfig(
            callsign="W0AEZ", remote_enabled=True, remote_host="0.0.0.0",
            remote_port=8899, remote_token="secret",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._remote_enabled.isChecked() is True
        assert dlg._remote_lan.isChecked() is True  # 0.0.0.0 -> LAN
        assert dlg._remote_port.value() == 8899
        assert dlg._remote_token.text() == "secret"

    def test_enabled_config_round_trips(self, qtbot) -> None:
        # The reset bug: a save used to drop these back to defaults.
        cfg = AppConfig(
            callsign="W0AEZ", remote_enabled=True, remote_host="0.0.0.0",
            remote_port=8730, remote_token="demo",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        out = dlg.result_config()
        assert out.remote_enabled is True
        assert out.remote_host == "0.0.0.0"
        assert out.remote_port == 8730
        assert out.remote_token == "demo"

    def test_lan_checkbox_maps_to_bind_address(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True, remote_host="127.0.0.1")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._remote_lan.isChecked() is False
        assert dlg.result_config().remote_host == "127.0.0.1"
        dlg._remote_lan.setChecked(True)
        assert dlg.result_config().remote_host == "0.0.0.0"

    @pytest.mark.parametrize("host", ["192.168.1.20", "::1"])
    def test_hand_set_bind_address_survives_a_save(self, qtbot, host: str) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True, remote_host=host)
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._remote_lan.isChecked() is (host != "::1")
        assert dlg.result_config().remote_host == host
        dlg._remote_lan.toggle()
        other = "127.0.0.1" if host != "::1" else "0.0.0.0"
        assert dlg.result_config().remote_host == other

    def test_token_stripped(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_token.setText("  spaced  ")
        assert dlg.result_config().remote_token == "spaced"

    def test_qr_rendered_when_enabled_with_token(self, qtbot) -> None:
        cfg = AppConfig(
            callsign="W0AEZ", remote_enabled=True, remote_host="0.0.0.0",
            remote_port=8730, remote_token="a-long-enough-token-1234",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        pm = dlg._remote_qr.pixmap()
        assert pm is not None and not pm.isNull()

    def test_qr_nudges_when_token_blank(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True, remote_token="")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        pm = dlg._remote_qr.pixmap()
        assert pm is None or pm.isNull()
        assert "token" in dlg._remote_qr.text().lower()

    def test_qr_cleared_when_disabled(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=False, remote_token="demo")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        pm = dlg._remote_qr.pixmap()
        assert pm is None or pm.isNull()

    def test_remote_tx_enabled_round_trips(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_tx_enabled=True)
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._remote_tx.isChecked() is True
        assert dlg.result_config().remote_tx_enabled is True
        dlg._remote_tx.setChecked(False)
        assert dlg.result_config().remote_tx_enabled is False

    def test_remote_tx_defaults_off(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        assert dlg._remote_tx.isChecked() is False
        assert dlg.result_config().remote_tx_enabled is False

    # --- v0.6.14 audit S-M2 / S-M3 ---

    def test_short_token_ignored_while_remote_disabled(self, qtbot) -> None:
        """v0.6.14 review: an upgrader's old short token mustn't block
        saving unrelated settings while remote access is off."""
        dlg = SettingsDialog(
            config=AppConfig(callsign="W0AEZ", remote_token="demo"),
            rig_connected=False,
        )
        qtbot.addWidget(dlg)
        assert not dlg._remote_enabled.isChecked()
        dlg.accept()
        assert dlg.result() == dlg.DialogCode.Accepted

    def test_short_token_refused_on_save(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_enabled.setChecked(True)
        dlg._remote_token.setText("demo")
        dlg.accept()
        assert dlg.result() != dlg.DialogCode.Accepted
        assert not dlg._remote_token_error.isHidden()
        # Fixing it clears the message and lets the dialog close.
        dlg._remote_token.setText("x" * 16)
        assert dlg._remote_token_error.isHidden()
        dlg.accept()
        assert dlg.result() == dlg.DialogCode.Accepted

    def test_non_ascii_token_refused_on_save(self, qtbot) -> None:
        """v0.6.14 sweep: a browser can't send a non-ASCII Bearer token."""
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_enabled.setChecked(True)
        dlg._remote_token.setText("schlüssel-sehr-lang-genug")
        dlg.accept()
        assert dlg.result() != dlg.DialogCode.Accepted
        assert not dlg._remote_token_error.isHidden()
        assert "ascii" in dlg._remote_token_error.text().lower()
        pm = dlg._remote_qr.pixmap()
        assert pm is None or pm.isNull()
        assert "ascii" in dlg._remote_qr.text().lower()
        dlg._remote_token.setText("schluessel-sehr-lang-genug")
        assert dlg._remote_token_error.isHidden()
        dlg.accept()
        assert dlg.result() == dlg.DialogCode.Accepted

    def test_short_token_message_mentions_length(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_enabled.setChecked(True)
        dlg._remote_token.setText("demo")
        dlg.accept()
        assert "too short" in dlg._remote_token_error.text().lower()

    def test_blank_token_saves(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_token.setText("")
        dlg.accept()
        assert dlg.result() == dlg.DialogCode.Accepted

    def test_regenerate_fills_a_strong_token(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(callsign="W0AEZ"), rig_connected=False)
        qtbot.addWidget(dlg)
        dlg._remote_regen.click()
        first = dlg._remote_token.text()
        assert len(first) >= 16
        dlg._remote_regen.click()
        assert dlg._remote_token.text() != first

    def test_short_token_gets_no_qr(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True, remote_token="demo")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        pm = dlg._remote_qr.pixmap()
        assert pm is None or pm.isNull()
        assert "short" in dlg._remote_qr.text().lower()

    def test_qr_shown_for_generated_live_token(self, qtbot, monkeypatch) -> None:
        from PySide6.QtGui import QPixmap

        urls: list[str] = []

        def fake_qr(url: str) -> QPixmap:
            urls.append(url)
            pm = QPixmap(8, 8)
            pm.fill()
            return pm

        monkeypatch.setattr(SettingsDialog, "_render_qr", staticmethod(fake_qr))
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True, remote_token="")
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        dlg.set_remote_live_token("live-generated-token-abc")
        assert urls and urls[-1].endswith("?token=live-generated-token-abc")
        assert not dlg._remote_qr.pixmap().isNull()
        # Changing the port means Save restarts the server with a new random
        # token, so the live one would be a wrong QR — don't show it.
        dlg._remote_port.setValue(cfg.remote_port + 1)
        pm = dlg._remote_qr.pixmap()
        assert pm is None or pm.isNull()

    def test_cleartext_warning_only_for_lan_plus_tx(self, qtbot) -> None:
        cfg = AppConfig(callsign="W0AEZ", remote_enabled=True)
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        warn = dlg._remote_lan_tx_warning
        assert warn.isHidden()
        dlg._remote_tx.setChecked(True)
        assert warn.isHidden()  # loopback only: no network exposure
        dlg._remote_lan.setChecked(True)
        assert not warn.isHidden()
        assert "not encrypted" in warn.text()
        dlg._remote_tx.setChecked(False)
        assert warn.isHidden()


class TestFlexRadioDirect:
    """v0.6.1: FlexRadio 6000-series direct control (SmartSDR TCP API)."""

    def test_flex_is_offered_as_a_connection_mode(self, qtbot) -> None:
        from open_sstv.radio.base import RigConnectionMode

        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        assert dlg._conn_mode_combo.findData(RigConnectionMode.FLEX.value) >= 0

    def test_only_the_selected_backend_group_is_shown(self, qtbot) -> None:
        from open_sstv.radio.base import RigConnectionMode

        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        combo = dlg._conn_mode_combo

        combo.setCurrentIndex(combo.findData(RigConnectionMode.FLEX.value))
        assert not dlg._flex_group.isHidden()
        assert dlg._rigctld_group.isHidden() and dlg._tci_group.isHidden()

        # ...and selecting another backend hides it again.
        combo.setCurrentIndex(combo.findData(RigConnectionMode.RIGCTLD.value))
        assert dlg._flex_group.isHidden()
        assert not dlg._rigctld_group.isHidden()

    def test_flex_settings_round_trip(self, qtbot) -> None:
        from open_sstv.radio.base import RigConnectionMode

        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        combo = dlg._conn_mode_combo
        combo.setCurrentIndex(combo.findData(RigConnectionMode.FLEX.value))
        dlg._flex_host.setText("192.168.11.65")
        dlg._flex_port.setValue(4992)
        dlg._flex_slice.setValue(1)

        out = dlg.result_config()
        assert out.rig_connection_mode == RigConnectionMode.FLEX.value
        assert out.flex_host == "192.168.11.65"
        assert out.flex_port == 4992
        assert out.flex_slice == 1


class TestRigctldSstvMode:
    """The rigctld group carries its own "SSTV mode" combo, sharing the
    ``rig_tune_mode_policy`` field with the Direct Serial group."""

    def test_rigctld_group_has_sstv_mode_combo_seeded_from_config(self, qtbot) -> None:
        dlg = SettingsDialog(AppConfig(rig_tune_mode_policy="data"))
        qtbot.addWidget(dlg)
        assert dlg._rigctld_tune_mode_combo.currentData() == "data"

    def test_rigctld_sstv_mode_saved_when_connection_mode_is_rigctld(self, qtbot) -> None:
        from open_sstv.radio.base import RigConnectionMode

        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        combo = dlg._conn_mode_combo
        combo.setCurrentIndex(combo.findData(RigConnectionMode.RIGCTLD.value))
        tune = dlg._rigctld_tune_mode_combo
        tune.setCurrentIndex(tune.findData("data"))

        out = dlg.result_config()
        assert out.rig_connection_mode == RigConnectionMode.RIGCTLD.value
        assert out.rig_tune_mode_policy == "data"

    def test_serial_sstv_mode_still_used_when_connection_mode_is_serial(self, qtbot) -> None:
        from open_sstv.radio.base import RigConnectionMode

        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        combo = dlg._conn_mode_combo
        combo.setCurrentIndex(combo.findData(RigConnectionMode.SERIAL.value))
        dlg._tune_mode_combo.setCurrentIndex(dlg._tune_mode_combo.findData("none"))
        # The rigctld combo is left at its default — it must not win here.
        out = dlg.result_config()
        assert out.rig_tune_mode_policy == "none"


# ---------------------------------------------------------------------------
# Test Tone button: enabled independent of rig connection
# ---------------------------------------------------------------------------
#
# VOX/manual-PTT operators never connect a rig at all — PTT keying goes
# through the no-op ManualRig backend (see TxWorker._run_tx). Test Tone
# must stay usable for them; only an in-flight TX should disable it. Twin
# of the same fix in RadioPanel (tests/ui/test_radio_panel.py).


class TestTestToneButtonRigIndependence:
    def test_enabled_with_rig_connected_false(self, dialog: SettingsDialog) -> None:
        assert dialog._test_tone_btn.isEnabled()

    def test_enabled_even_when_rig_connected_true(self, qtbot, default_config: AppConfig) -> None:
        dlg = SettingsDialog(config=default_config, rig_connected=True)
        qtbot.addWidget(dlg)
        assert dlg._test_tone_btn.isEnabled()

    def test_disabled_during_tx(self, dialog: SettingsDialog) -> None:
        dialog.on_tx_started()
        assert not dialog._test_tone_btn.isEnabled()
        assert dialog._test_tone_btn.text() == "Testing…"

    def test_re_enabled_after_tx_ends(self, dialog: SettingsDialog) -> None:
        dialog.on_tx_started()
        dialog.on_tx_ended()
        assert dialog._test_tone_btn.isEnabled()
        assert dialog._test_tone_btn.text() == "Test Tone"


class TestRestoreDefaultTemplates:
    """v0.6.5 (issue #42): deleting a starter template is now permanent,
    so Settings has to offer a deliberate way back."""

    def _dialog(self, qtbot):
        dlg = SettingsDialog(AppConfig())
        qtbot.addWidget(dlg)
        return dlg

    def test_button_exists_and_is_labelled(self, qtbot) -> None:
        dlg = self._dialog(qtbot)
        assert dlg._restore_templates_btn.text() == "Restore Default Templates"
        assert dlg._restore_templates_btn.isEnabled()

    def test_restores_only_missing_templates(
        self, qtbot, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtWidgets import QMessageBox

        from open_sstv.templates.manager import (
            STARTER_TEMPLATE_FILENAMES,
            install_starter_pack,
        )

        tdir = tmp_path / "templates"
        install_starter_pack(tdir)
        edited = tdir / STARTER_TEMPLATE_FILENAMES[0]
        edited.write_text("# mine\n", encoding="utf-8")
        (tdir / STARTER_TEMPLATE_FILENAMES[1]).unlink()

        monkeypatch.setattr(
            "open_sstv.templates.manager.default_templates_dir", lambda: tdir
        )
        shown: list[str] = []
        monkeypatch.setattr(
            QMessageBox, "information", lambda *a, **k: shown.append(a[2])
        )

        self._dialog(qtbot)._on_restore_templates()

        assert (tdir / STARTER_TEMPLATE_FILENAMES[1]).exists(), "missing one restored"
        assert edited.read_text(encoding="utf-8") == "# mine\n", "edit preserved"
        assert shown and "Restored 1 of" in shown[0]

    def test_reports_when_nothing_to_restore(
        self, qtbot, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtWidgets import QMessageBox

        from open_sstv.templates.manager import install_starter_pack

        tdir = tmp_path / "templates"
        install_starter_pack(tdir)
        monkeypatch.setattr(
            "open_sstv.templates.manager.default_templates_dir", lambda: tdir
        )
        shown: list[str] = []
        monkeypatch.setattr(
            QMessageBox, "information", lambda *a, **k: shown.append(a[2])
        )

        self._dialog(qtbot)._on_restore_templates()
        assert shown and "already present" in shown[0]

    def test_failure_is_reported_not_raised(
        self, qtbot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from PySide6.QtWidgets import QMessageBox

        monkeypatch.setattr(
            "open_sstv.templates.manager.install_starter_pack",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )
        warned: list[str] = []
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *a, **k: warned.append(a[2])
        )

        self._dialog(qtbot)._on_restore_templates()  # must not raise
        assert warned and "disk full" in warned[0]


# ---------------------------------------------------------------------------
# Opening Settings and saving must not change anything
# ---------------------------------------------------------------------------


class TestSettingsRoundTripPreservesEveryField:
    """Save must carry through every AppConfig field, including TOML-only ones.

    ``result_config()`` rebuilds AppConfig from scratch, so any field without
    a widget silently reverts to its default. That has now bitten twice:
    first the ``remote_*`` block, then ``gallery_extra_dirs`` (v0.5), where
    opening Settings to change an unrelated option wiped the operator's extra
    gallery folders — and the remote gallery's, which reads the same field.

    This test is deliberately field-agnostic: it walks the dataclass rather
    than naming fields, so a new TOML-only setting is covered the day it is
    added instead of the day someone reports losing it.
    """

    def _distinctive(self, value):
        """A value clearly different from *value*, of the same type."""
        if isinstance(value, bool):
            return not value
        if isinstance(value, list):
            return ["/tmp/probe-alpha", "/tmp/probe-beta"]
        return None

    def test_open_then_save_preserves_all_list_fields(self, qtbot) -> None:
        import dataclasses

        from open_sstv.config.schema import AppConfig
        from open_sstv.ui.settings_dialog import SettingsDialog

        base = AppConfig()
        changed = {}
        for f in dataclasses.fields(AppConfig):
            probe = self._distinctive(getattr(base, f.name))
            if isinstance(probe, list):
                changed[f.name] = probe
        assert changed, "expected at least one list-valued config field"

        cfg = dataclasses.replace(base, **changed)
        dlg = SettingsDialog(cfg)
        qtbot.addWidget(dlg)
        out = dlg.result_config()

        lost = [
            f.name
            for f in dataclasses.fields(AppConfig)
            if getattr(cfg, f.name) != getattr(out, f.name)
        ]
        assert not lost, (
            f"Settings save did not preserve {lost} — every field without a "
            f"widget must be passed through from self._config"
        )


# ---------------------------------------------------------------------------
# v0.6.14 audit
# ---------------------------------------------------------------------------


class TestV0614RigItems:
    def test_rigctld_test_button_does_not_block_gui(
        self, qtbot, dialog: SettingsDialog, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The rigctld Test button used to run open()+ping() on the GUI
        thread (2–8 s freeze on an unreachable rig)."""
        import threading
        import time

        release = threading.Event()
        shown: list[str] = []

        class _SlowClient:
            def __init__(self, **_kw) -> None:
                pass

            def open(self) -> None:
                release.wait(5)

            def ping(self) -> None:
                pass

            def get_freq(self) -> int:
                return 14_230_000

            def get_mode(self) -> tuple[str, int]:
                return ("USB", 2400)

            def close(self) -> None:
                pass

        monkeypatch.setattr("open_sstv.ui.settings_dialog.RigctldClient", _SlowClient)
        monkeypatch.setattr(
            "open_sstv.ui.settings_dialog.QMessageBox.information",
            lambda *a, **k: shown.append(a[1]),
        )
        t0 = time.monotonic()
        dialog._test_connection()
        assert time.monotonic() - t0 < 0.5, "Test must return immediately"
        assert not dialog._test_btn.isEnabled()
        release.set()
        qtbot.waitUntil(lambda: shown == ["Connection successful"], timeout=3000)
        assert dialog._test_btn.isEnabled()

    def test_ptt_type_round_trips(self, qtbot) -> None:
        dlg = SettingsDialog(config=AppConfig(rigctld_ptt_type="data"))
        qtbot.addWidget(dlg)
        assert dlg.result_config().rigctld_ptt_type == "data"

    def test_unknown_ptt_type_falls_back(self) -> None:
        assert AppConfig(rigctld_ptt_type="bogus").rigctld_ptt_type == "default"

    def test_stop_rigctld_reaps(self, dialog: SettingsDialog) -> None:
        import subprocess as _sp

        proc = MagicMock()
        proc.wait.side_effect = [_sp.TimeoutExpired("rigctld", 3), 0]
        dialog._rigctld_proc = proc
        dialog._stop_rigctld()
        proc.kill.assert_called_once()
        assert proc.wait.call_count == 2, "kill() must be followed by a reap"


class TestRemoteExtraHosts:
    """v0.6.14 audit S-L1: tailnet / local-DNS names reach the Host allowlist."""

    def test_round_trips_comma_separated_names(self, qtbot) -> None:
        cfg = AppConfig(remote_extra_hosts=["shack.tail1234.ts.net"])
        dlg = SettingsDialog(cfg)
        qtbot.addWidget(dlg)
        assert dlg._remote_extra_hosts.text() == "shack.tail1234.ts.net"
        dlg._remote_extra_hosts.setText(" shack.tail1234.ts.net , , radio.lan ")
        assert dlg.result_config().remote_extra_hosts == [
            "shack.tail1234.ts.net",
            "radio.lan",
        ]

    def test_grid_square_accepts_eight_characters(self, dialog) -> None:
        dialog._grid_square.setText("EM29qe78")
        assert dialog._grid_square.text() == "EM29qe78"


class TestDeviceHostApi:
    """v0.6.14 audit T-L4 (review follow-up): the host API is saved and
    preferred, so a WASAPI pick isn't reselected as its same-named MME twin."""

    def test_saved_host_api_selected_and_round_tripped(self, qtbot, monkeypatch) -> None:
        from open_sstv.audio.devices import AudioDevice
        from open_sstv.ui import settings_dialog as mod

        mme = AudioDevice(1, "USB Audio CODEC", "MME", 0, 2, 48000.0)
        wasapi = AudioDevice(9, "USB Audio CODEC", "Windows WASAPI", 0, 2, 48000.0)
        monkeypatch.setattr(mod, "list_output_devices", lambda: [mme, wasapi])
        monkeypatch.setattr(mod, "list_input_devices", lambda: [])
        monkeypatch.setattr(mod, "list_pipewire_sinks", lambda: [])
        cfg = AppConfig(
            audio_output_device="USB Audio CODEC",
            audio_output_host_api="Windows WASAPI",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert "WASAPI" in dlg._output_combo.currentText()
        out = dlg.result_config()
        assert out.audio_output_device == "USB Audio CODEC"
        assert out.audio_output_host_api == "Windows WASAPI"


class TestAbsentDeviceKeepsHostApi:
    """v0.6.14 review: OK while the saved device is unplugged must not erase
    its saved host API (the replug would then pick the MME twin)."""

    def test_not_connected_entry_round_trips_host_api(self, qtbot, monkeypatch) -> None:
        from open_sstv.ui import settings_dialog as mod

        monkeypatch.setattr(mod, "list_output_devices", lambda: [])
        monkeypatch.setattr(mod, "list_input_devices", lambda: [])
        monkeypatch.setattr(mod, "list_pipewire_sinks", lambda: [])
        cfg = AppConfig(
            audio_output_device="USB Audio CODEC",
            audio_output_host_api="Windows WASAPI",
        )
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        assert "not connected" in dlg._output_combo.currentText()
        assert dlg.result_config().audio_output_host_api == "Windows WASAPI"


class TestRadioModelCombo:
    """Issue #90: the Radio model combo lists what Hamlib supports, and a
    pick lands in the model ID that is saved and passed to rigctld -m."""

    def test_combo_uses_hamlib_list(self, qtbot, monkeypatch) -> None:
        from open_sstv.radio.rig_models import NO_RIG, RigModel
        from open_sstv.ui import settings_dialog as mod

        ft450d = RigModel(1046, "Yaesu", "FT-450D")
        monkeypatch.setattr(mod, "available_rig_models", lambda: ((NO_RIG, ft450d), True))
        dlg = SettingsDialog(config=AppConfig(), rig_connected=False)
        qtbot.addWidget(dlg)
        combo = dlg._rig_model_combo
        assert [combo.itemText(i) for i in range(combo.count())] == [
            "None / Manual (0)",
            "Yaesu FT-450D (1046)",
        ]
        combo.setCurrentIndex(1)
        assert dlg.result_config().rig_model_id == 1046

    def test_saved_model_is_selected(self, qtbot, monkeypatch) -> None:
        from open_sstv.radio import rig_models

        rig_models.available_rig_models.cache_clear()
        monkeypatch.setattr(rig_models, "find_rigctld_executable", lambda: None)
        try:
            dlg = SettingsDialog(config=AppConfig(rig_model_id=1046), rig_connected=False)
            qtbot.addWidget(dlg)
            assert dlg._rig_model_combo.currentText() == "Yaesu FT-450D (1046)"
            assert "built-in list" in dlg._rig_model_combo.toolTip()
        finally:
            rig_models.available_rig_models.cache_clear()


# ---------------------------------------------------------------------------
# Issue #90: rigctld serial-line settings
# ---------------------------------------------------------------------------


class TestRigctldSerialLine:
    def test_combos_load_and_save_config(self, qtbot) -> None:
        cfg = AppConfig(rig_serial_handshake="None", rig_stop_bits=2)
        dlg = SettingsDialog(config=cfg, rig_connected=False)
        qtbot.addWidget(dlg)
        combos = dlg._serial_conf_combos
        assert combos["rig_serial_handshake"].currentText() == "None"
        assert combos["rig_stop_bits"].currentText() == "2"
        assert combos["rig_serial_parity"].currentText() == "Default"

        combos["rig_dtr_state"].setCurrentIndex(combos["rig_dtr_state"].findData("OFF"))
        out = dlg.result_config()
        assert out.rig_serial_handshake == "None"
        assert out.rig_stop_bits == 2
        assert out.rig_dtr_state == "OFF"
        assert out.rig_data_bits == 0

    def test_rts_disabled_under_hardware_handshake(self, dialog: SettingsDialog) -> None:
        handshake = dialog._serial_conf_combos["rig_serial_handshake"]
        rts = dialog._serial_conf_combos["rig_rts_state"]
        assert rts.isEnabled()
        handshake.setCurrentIndex(handshake.findData("Hardware"))
        assert not rts.isEnabled()
        handshake.setCurrentIndex(handshake.findData("None"))
        assert rts.isEnabled()

    def test_launch_button_passes_serial_conf(self, dialog: SettingsDialog) -> None:
        handshake = dialog._serial_conf_combos["rig_serial_handshake"]
        handshake.setCurrentIndex(handshake.findData("None"))
        dialog._custom_model_id.setValue(1046)
        with patch("open_sstv.ui.settings_dialog.launch_rigctld") as launch:
            launch.return_value.pid = 1
            dialog._launch_rigctld()
        assert launch.call_args.args[-1] == {"serial_handshake": "None"}


def test_kenwood_rts_option_round_trips_and_shows_for_kenwood_only(qtbot) -> None:
    cfg = AppConfig(
        rig_connection_mode="serial",
        rig_serial_protocol="Kenwood / Elecraft",
        rig_kenwood_rts_high=True,
    )
    dlg = SettingsDialog(config=cfg, rig_connected=False)
    qtbot.addWidget(dlg)
    assert dlg.result_config().rig_kenwood_rts_high is True
    assert not dlg._kenwood_rts_check.isHidden()
    dlg._serial_protocol_combo.setCurrentText("Yaesu CAT")
    assert dlg._kenwood_rts_check.isHidden()
