# SPDX-License-Identifier: GPL-3.0-or-later
"""Modal settings dialog.

Edits an ``AppConfig`` instance from ``open_sstv.config.schema``. On accept,
the caller reads the updated config via ``result_config()`` and persists it.
Lays out fields by section: Audio, Radio, Images.

Uses ``QDialogButtonBox`` with OK/Cancel so the user can back out without
saving. The caller (``MainWindow``) is responsible for calling
``save_config`` and applying any live changes (e.g. toggling rig polling)
after the dialog is accepted.
"""
from __future__ import annotations

import datetime
import ipaddress
import logging
import subprocess
import threading
from collections.abc import Callable
from types import SimpleNamespace

import serial.tools.list_ports

_log = logging.getLogger(__name__)

from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from open_sstv import __version__ as _APP_VERSION
from open_sstv.audio.devices import (
    AudioDevice,
    list_input_devices,
    list_output_devices,
)
from open_sstv.audio.pipewire_route import list_pipewire_sinks
from open_sstv.config.schema import VALID_BAUD_RATES, AppConfig
from open_sstv.core.banner import apply_tx_banner, scaled_banner_params
from open_sstv.core.modes import Mode
from open_sstv.image_io import upright
from open_sstv.radio.band_plan import DATA_MODE_BY_PROTOCOL
from open_sstv.radio.base import RigConnectionMode
from open_sstv.radio.exceptions import RigError
from open_sstv.radio.rig_models import available_rig_models
from open_sstv.radio.rigctld import RigctldClient, is_safe_rigctld_arg
from open_sstv.radio.rigctld_launcher import (
    SERIAL_CONF_CHOICES,
    launch_rigctld,
    serial_conf_from,
    stop_rigctld,
)
from open_sstv.radio.serial_rig import (
    ICOM_ADDRESSES,
    SERIAL_RIG_PROTOCOLS,
    create_serial_rig,
)
from open_sstv.remote.server import MIN_TOKEN_LEN, token_chars_ok, token_is_strong
from open_sstv.templates import TokenContext

#: Combo item role carrying a device's host API (v0.6.14 audit T-L4).
_HOST_API_ROLE = Qt.ItemDataRole.UserRole + 1

# M1 (v0.3 audit): the canonical list lives in the schema so config
# validation and this combo can't drift.
_BAUD_RATES: list[int] = list(VALID_BAUD_RATES)


class SettingsDialog(QDialog):
    """Modal dialog for editing ``AppConfig``."""

    #: Emitted when the user clicks Test Tone. MainWindow routes this to
    #: ``TxWorker.transmit_test_tone`` via the same queued-signal path as the
    #: Radio panel's Test Tone button.
    test_tone_requested = Signal()
    #: Carries a zero-arg callable from a background "Test connection"
    #: thread back to the GUI thread (v0.6.14 audit: the Test buttons used
    #: to block the GUI for 2–8 s on an unreachable rig).
    _bg_test_done = Signal(object)

    #: Emitted on every TX output gain slider tick so MainWindow can live-push
    #: the value to TxWorker without waiting for OK. Payload is the gain as a
    #: float multiplier (e.g. 1.5 for 150%). Does NOT write to disk.
    output_gain_changed = Signal(float)

    def __init__(
        self,
        config: AppConfig,
        rig_connected: bool = False,
        tx_image: object = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._bg_test_done.connect(self._on_bg_test_done)
        self.setWindowTitle("Settings")
        # 480 px was too narrow for the Radio tab's rigctld group: the
        # group title ("rigctld — Hamlib Daemon"), the wrapped help label,
        # and the "Auto-launch rigctld on Connect" checkbox all clipped
        # at the default size, forcing users to manually resize before
        # they could read the panel.  640 gives every form row breathing
        # room without making the dialog feel oversized on small screens.
        self.setMinimumWidth(640)
        self._config = config
        self._rig_connected = rig_connected
        self._tx_image = tx_image  # PIL Image from the TX panel, or None
        self._tx_active = False

        layout = QVBoxLayout(self)

        tabs = QTabWidget()
        # v0.3.4: General tab is first — Callsign, operator info, default
        # TX mode, and the update checker collected in one place so users
        # don't have to hunt through Audio/Radio/Images for app-level
        # settings.  Audio/Radio/Images stay focused on their domains.
        tabs.addTab(self._build_general_tab(), "General")
        tabs.addTab(self._build_audio_tab(), "Audio")
        tabs.addTab(self._build_radio_tab(), "Radio")
        tabs.addTab(self._build_images_tab(), "Images")
        # v0.4: log level + log-folder access + diagnostics cross-link.
        tabs.addTab(self._build_logging_tab(), "Logging")
        # v0.6 (Phase 2b): remote web access — enable/bind/token.
        tabs.addTab(self._build_remote_tab(), "Remote")
        layout.addWidget(tabs)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    # === Tab builders ===

    def _build_general_tab(self) -> QWidget:
        """v0.3.4: app-level settings collected on the first tab.

        - **Identity**: callsign (moved from Radio tab) plus the optional
          operator name / grid square / QTH that the v0.3 template
          token system can resolve into ``{name}`` / ``{grid}`` /
          ``{qth}`` overlays.
        - **Defaults**: pre-selected TX mode for new sessions (moved
          from Images tab).
        - **Updates**: the "Check for updates on startup" checkbox
          (moved from Images tab).
        """
        tab = QWidget()
        layout = QVBoxLayout(tab)

        # --- Identity ---
        identity_group = QGroupBox("Identity")
        identity_form = QFormLayout(identity_group)

        self._callsign = QLineEdit(self._config.callsign)
        self._callsign.setPlaceholderText("e.g. W0AEZ")
        # Live-update the banner preview when the callsign changes.
        # The preview lives on the Images tab; this connection ensures
        # it stays in sync without the user having to switch tabs first.
        self._callsign.textChanged.connect(self._refresh_banner_preview_if_built)
        identity_form.addRow("Callsign:", self._callsign)

        self._operator_name = QLineEdit(self._config.operator_name)
        self._operator_name.setPlaceholderText("e.g. Kevin")
        identity_form.addRow("Name:", self._operator_name)

        self._grid_square = QLineEdit(self._config.grid_square)
        self._grid_square.setPlaceholderText("e.g. EM29")
        # Maidenhead grid: up to 8 characters (extended square), matching
        # the QSO bar and log dialog (v0.6.14 audit).
        self._grid_square.setMaxLength(8)
        identity_form.addRow("Grid Square:", self._grid_square)

        self._qth = QLineEdit(self._config.qth)
        self._qth.setPlaceholderText("e.g. Kansas City, MO")
        identity_form.addRow("QTH:", self._qth)

        layout.addWidget(identity_group)

        # --- Defaults ---
        defaults_group = QGroupBox("Defaults")
        defaults_form = QFormLayout(defaults_group)

        # Default TX mode — moved here from the Images tab.  Same
        # widget attribute name (``self._tx_mode``) so existing
        # autosave-preview wiring keeps working.
        self._tx_mode = QComboBox()
        for mode in Mode:
            self._tx_mode.addItem(mode.value, mode.value)
        idx = self._tx_mode.findData(self._config.default_tx_mode)
        if idx >= 0:
            self._tx_mode.setCurrentIndex(idx)
        # Drives the autosave filename preview on the Images tab so
        # ``%m`` shows a realistic placeholder.
        self._tx_mode.currentIndexChanged.connect(
            lambda _=None: self._refresh_autosave_preview()
        )
        defaults_form.addRow("Default TX mode:", self._tx_mode)

        layout.addWidget(defaults_group)

        # --- Updates ---
        updates_group = QGroupBox("Updates")
        updates_form = QFormLayout(updates_group)
        self._check_updates_setting = QCheckBox("Check for updates on startup")
        self._check_updates_setting.setToolTip(
            "On startup, Open-SSTV makes a read-only HTTPS request to\n"
            "github.com/bucknova/Open-SSTV to check for newer releases.\n"
            "No data is sent."
        )
        self._check_updates_setting.setChecked(self._config.check_for_updates)
        updates_form.addRow(self._check_updates_setting)

        layout.addWidget(updates_group)

        # --- Logbook (v0.4) ---
        logbook_group = QGroupBox("Logbook")
        logbook_form = QFormLayout(logbook_group)
        self._auto_log_check = QCheckBox(
            "Log QSOs silently (skip the dialog at TX/RX completion)"
        )
        self._auto_log_check.setToolTip(
            "Default off: a log dialog opens after every transmission and\n"
            "reception so you can capture callsign and signal report while\n"
            "the contact is fresh (Esc dismisses it without logging).\n"
            "When on, draft entries are saved silently instead — fill in\n"
            "the callsigns later from Tools → Logbook."
        )
        self._auto_log_check.setChecked(self._config.auto_log_qsos)
        logbook_form.addRow(self._auto_log_check)

        # When should a finished reception offer the log dialog?  SSTV
        # calling frequencies carry everyone's exchanges — a monitoring
        # station mostly decodes contacts that aren't theirs.
        self._rx_capture_combo = QComboBox()
        self._rx_capture_combo.addItem("Ask after every reception", "always")
        self._rx_capture_combo.addItem(
            "Ask only while in a QSO (ToCall filled)", "in_qso"
        )
        self._rx_capture_combo.addItem(
            "Never ask — log from the RX gallery", "never"
        )
        idx = self._rx_capture_combo.findData(self._config.rx_capture_prompt)
        self._rx_capture_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._rx_capture_combo.setToolTip(
            "Any decoded image can always be logged deliberately from the\n"
            "RX gallery (right-click → Log QSO…), regardless of this choice.\n"
            "Transmissions always offer the dialog — your own TX is yours."
        )
        logbook_form.addRow("RX capture:", self._rx_capture_combo)
        layout.addWidget(logbook_group)

        # ── Templates (v0.6.5) ───────────────────────────────────────────
        # Deleting a starter template is now permanent (issue #42 — it
        # used to come back on the next launch), so there has to be a way
        # back.  This is that way.
        tpl_group = QGroupBox("Templates")
        tpl_layout = QVBoxLayout(tpl_group)
        tpl_help = QLabel(
            "Templates you delete stay deleted. Use this to put the bundled "
            "starter templates back — your own templates and any edits you've "
            "made to a starter are never overwritten."
        )
        tpl_help.setWordWrap(True)
        tpl_layout.addWidget(tpl_help)

        self._restore_templates_btn = QPushButton("Restore Default Templates")
        self._restore_templates_btn.setToolTip(
            "Re-install any of the eight bundled starter templates that are\n"
            "missing. Existing files are left exactly as they are."
        )
        self._restore_templates_btn.clicked.connect(self._on_restore_templates)
        tpl_layout.addWidget(self._restore_templates_btn)
        layout.addWidget(tpl_group)

        # ── Diagnostics (v0.3.21) ────────────────────────────────────────
        # User-friendly diagnostics export.  Without this, the only way
        # to capture log output from a Windows GUI build (where the
        # ``.exe`` is built with ``console=False`` and stderr goes to a
        # dead handle) was to find ``%LOCALAPPDATA%\open_sstv\open_sstv
        # \Logs\open-sstv.log`` manually.  Now there's a button.
        diag_group = QGroupBox("Diagnostics")
        diag_layout = QVBoxLayout(diag_group)
        diag_help = QLabel(
            "Export a zip containing the recent log file, system info, "
            "and your config (sensitive fields stripped) for sharing in "
            "bug reports."
        )
        diag_help.setWordWrap(True)
        diag_help.setStyleSheet("color: gray; font-size: 10px;")
        diag_layout.addWidget(diag_help)
        self._diag_export_btn = QPushButton("Export Diagnostics…")
        self._diag_export_btn.clicked.connect(self._on_export_diagnostics)
        diag_layout.addWidget(self._diag_export_btn)
        layout.addWidget(diag_group)

        layout.addStretch(1)
        return tab

    @Slot()
    def _on_restore_templates(self) -> None:
        """Re-install any missing bundled starter templates.

        Never overwrites: ``install_starter_pack`` skips files that already
        exist, so a starter the user has edited keeps their version and
        only genuinely missing ones are restored.
        """
        from open_sstv.templates.manager import (  # noqa: PLC0415
            STARTER_TEMPLATE_FILENAMES,
            default_templates_dir,
            install_starter_pack,
        )

        try:
            written = install_starter_pack()
        except Exception as exc:  # noqa: BLE001 — never let this crash Settings
            _log.warning("restore default templates failed", exc_info=True)
            QMessageBox.warning(
                self,
                "Could not restore templates",
                f"Restoring the default templates failed.\n\n"
                f"Error: {type(exc).__name__}: {exc}\n\n"
                f"Templates folder: {default_templates_dir()}",
            )
            return

        if written:
            _log.info("restored %d default template(s)", len(written))
            names = "\n".join(f"  • {p.name}" for p in written)
            QMessageBox.information(
                self,
                "Templates restored",
                f"Restored {len(written)} of {len(STARTER_TEMPLATE_FILENAMES)} "
                f"default templates:\n\n{names}\n\n"
                "They'll appear in the TX panel's template gallery.",
            )
        else:
            QMessageBox.information(
                self,
                "Nothing to restore",
                "All eight default templates are already present, so nothing "
                "was changed.\n\nAny edits you've made to them are untouched.",
            )

    def _on_export_diagnostics(self) -> None:
        """Save a diagnostics zip via QFileDialog and notify the user.

        Lives on the Settings dialog so it's discoverable without a
        menu bar (Open-SSTV's main window doesn't have one today on
        every platform).  The actual zip-building happens in
        ``open_sstv.ui.diagnostics.export_diagnostics`` — this slot is
        just the options-prompt + file-dialog + error-toast UI glue.
        """
        from datetime import datetime  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415

        import platformdirs  # noqa: PLC0415

        from open_sstv.ui.diagnostics import export_diagnostics  # noqa: PLC0415

        # v0.4: opt-in checkbox for bundling the logbook.  Default off —
        # the logbook is the operator's list of worked callsigns, which
        # is identifiable info that doesn't belong in a routine
        # bug-report zip.  A QMessageBox-with-checkbox keeps the choice
        # in the export flow itself (one source of truth no matter which
        # tab's button launched it).
        options_box = QMessageBox(self)
        options_box.setWindowTitle("Export Diagnostics")
        options_box.setIcon(QMessageBox.Icon.Information)
        options_box.setText(
            "Export a zip with the recent log, system info, and your "
            "config (sensitive fields stripped)."
        )
        include_logbook_check = QCheckBox(
            "Include logbook (contains the callsigns you have worked)"
        )
        include_logbook_check.setChecked(False)
        options_box.setCheckBox(include_logbook_check)
        options_box.setStandardButtons(
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel
        )
        if options_box.exec() != QMessageBox.StandardButton.Ok:
            return
        include_logbook = include_logbook_check.isChecked()

        # Default filename includes UTC timestamp so a user can run
        # this multiple times without overwriting earlier exports.
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        default_dir = Path(platformdirs.user_downloads_dir())
        default_name = str(default_dir / f"open-sstv-diagnostics-{ts}.zip")

        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export Open-SSTV Diagnostics",
            default_name,
            "Zip archives (*.zip)",
        )
        if not path_str:
            return  # user cancelled

        try:
            out_path = export_diagnostics(
                Path(path_str), include_logbook=include_logbook
            )
        except OSError as exc:
            QMessageBox.warning(
                self,
                "Diagnostics export failed",
                f"Could not write the diagnostics zip:\n\n{exc}",
            )
            return

        QMessageBox.information(
            self,
            "Diagnostics exported",
            (
                f"Diagnostics written to:\n\n{out_path}\n\n"
                "Attach this file when filing an issue on GitHub."
            ),
        )

    def _build_logging_tab(self) -> QWidget:
        """v0.4: operational logging controls.

        - **Log level**: root-logger level for stderr + the rotating
          file handler.  Applied at next launch by ``app.main`` — live
          re-levelling is deliberately out of scope (handlers are
          created before any window exists).
        - **Log files**: open the platform log folder directly —
          beats telling Windows users to find
          ``%LOCALAPPDATA%\\open_sstv\\open_sstv\\Logs`` by hand.
        - **Diagnostics**: cross-link to the same export flow as the
          General tab, since "grab the logs" and "file a bug" are the
          same errand.
        """
        tab = QWidget()
        layout = QVBoxLayout(tab)

        level_group = QGroupBox("Log level")
        level_form = QFormLayout(level_group)
        self._log_level_combo = QComboBox()
        for level in ("DEBUG", "INFO", "WARNING", "ERROR"):
            self._log_level_combo.addItem(level, level)
        idx = self._log_level_combo.findData(self._config.log_level)
        self._log_level_combo.setCurrentIndex(idx if idx >= 0 else 1)
        level_form.addRow("Level:", self._log_level_combo)
        level_note = QLabel(
            "Takes effect on next launch.  DEBUG is verbose — use it when "
            "reproducing a problem for a bug report.  The OPEN_SSTV_DEBUG "
            "environment variable still forces DEBUG regardless."
        )
        level_note.setWordWrap(True)
        level_note.setStyleSheet("color: gray; font-size: 10px;")
        level_form.addRow(level_note)
        layout.addWidget(level_group)

        files_group = QGroupBox("Log files")
        files_layout = QVBoxLayout(files_group)
        files_help = QLabel(
            "Open-SSTV writes a rotating log file (max ~6 MB across "
            "3 files) regardless of how the app was launched."
        )
        files_help.setWordWrap(True)
        files_help.setStyleSheet("color: gray; font-size: 10px;")
        files_layout.addWidget(files_help)
        open_folder_btn = QPushButton("Open Log Folder")
        open_folder_btn.clicked.connect(self._on_open_log_folder)
        files_layout.addWidget(open_folder_btn)
        layout.addWidget(files_group)

        udp_group = QGroupBox("UDP QSO log")
        udp_form = QFormLayout(udp_group)
        self._udp_log_host = QLineEdit(self._config.udp_log_host)
        self._udp_log_host.setPlaceholderText("127.0.0.1")
        udp_form.addRow("Host:", self._udp_log_host)
        self._udp_log_port = QSpinBox()
        self._udp_log_port.setRange(1, 65535)
        self._udp_log_port.setValue(self._config.udp_log_port)
        udp_form.addRow("Port:", self._udp_log_port)
        self._udp_log_format = QComboBox()
        self._udp_log_format.addItem(
            "WSJT-X protocol (QLog, JTAlert, GridTracker, N1MM…)", "wsjtx"
        )
        self._udp_log_format.addItem("Raw ADIF (Log4OM-style)", "adif")
        fmt_idx = self._udp_log_format.findData(self._config.udp_log_format)
        self._udp_log_format.setCurrentIndex(fmt_idx if fmt_idx >= 0 else 0)
        udp_form.addRow("Format:", self._udp_log_format)
        udp_note = QLabel(
            "Sent once per QSO from the [External Log] button next to [Logbook…] "
            "on the TX panel — independent of the local logbook database."
        )
        udp_note.setWordWrap(True)
        udp_note.setStyleSheet("color: gray; font-size: 10px;")
        udp_form.addRow(udp_note)
        layout.addWidget(udp_group)

        diag_group = QGroupBox("Diagnostics")
        diag_layout = QVBoxLayout(diag_group)
        diag_help = QLabel(
            "Bundle the log, system info, and redacted config into a "
            "single zip for bug reports (same as the General tab button)."
        )
        diag_help.setWordWrap(True)
        diag_help.setStyleSheet("color: gray; font-size: 10px;")
        diag_layout.addWidget(diag_help)
        export_btn = QPushButton("Export Diagnostics…")
        export_btn.clicked.connect(self._on_export_diagnostics)
        diag_layout.addWidget(export_btn)
        layout.addWidget(diag_group)

        layout.addStretch(1)
        return tab

    @Slot()
    def _on_open_log_folder(self) -> None:
        """Open the platform log directory in Finder / Explorer / etc.

        Creates the directory first if logging never managed to — an
        empty folder opening is a clearer outcome than a file-manager
        error toast.
        """
        from pathlib import Path  # noqa: PLC0415

        import platformdirs  # noqa: PLC0415
        from PySide6.QtCore import QUrl  # noqa: PLC0415
        from PySide6.QtGui import QDesktopServices  # noqa: PLC0415

        try:
            log_dir = Path(platformdirs.user_log_dir("open_sstv"))
            log_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(
                self,
                "Could not open log folder",
                f"The log directory could not be created:\n\n{exc}",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir)))

    def _build_remote_tab(self) -> QWidget:
        """Phase 2 remote web access — enable, network binding, and token.

        Read-only remote viewing: a browser on the LAN can watch decoded
        images (live) but cannot transmit or change the rig.  Adding these
        controls also fixes the config-reset the TOML-only phase had —
        ``result_config`` now round-trips the ``remote_*`` fields like any
        other setting, so a Settings save no longer wipes them.
        """
        tab = QWidget()
        layout = QVBoxLayout(tab)

        group = QGroupBox("Remote web access (read-only)")
        form = QFormLayout(group)

        self._remote_enabled = QCheckBox("Enable the remote gallery server")
        self._remote_enabled.setChecked(self._config.remote_enabled)
        form.addRow(self._remote_enabled)

        self._remote_lan = QCheckBox("Allow access from other devices on my network")
        # host "0.0.0.0" = bound to the LAN; anything else = loopback only.
        # Any other non-loopback address is a hand-set LAN bind (TOML only):
        # it counts as LAN access, and saving keeps it (``_remote_bind_host``).
        self._remote_lan.setChecked(not _is_loopback_host(self._config.remote_host))
        form.addRow(self._remote_lan)

        # v0.6.14 audit S-L1: names other than an IP, localhost or this
        # machine's hostname are refused (DNS-rebinding defence), so a
        # Tailscale / local-DNS name has to be listed explicitly.
        self._remote_extra_hosts = QLineEdit(
            ", ".join(self._config.remote_extra_hosts)
        )
        self._remote_extra_hosts.setPlaceholderText(
            "e.g. shack.tail1234.ts.net (comma-separated)"
        )
        self._remote_extra_hosts.setToolTip(
            "Extra hostnames you open the remote page by. IP addresses, "
            "localhost and this computer's own name always work."
        )
        form.addRow("Extra hostnames:", self._remote_extra_hosts)

        self._remote_port = QSpinBox()
        self._remote_port.setRange(1, 65535)
        self._remote_port.setValue(self._config.remote_port)
        form.addRow("Port:", self._remote_port)

        self._remote_token = QLineEdit(self._config.remote_token)
        self._remote_token.setPlaceholderText("blank = generate a random one at launch")
        # v0.6.14 audit S-M2: one click to a strong fixed token, so nobody
        # has to invent one (operator-chosen tokens were often "demo").
        self._remote_regen = QPushButton("Regenerate")
        self._remote_regen.setToolTip(
            "Fill in a new random token.  Phones using the old link will need "
            "the new one (scan the QR again)."
        )
        self._remote_regen.clicked.connect(self._regenerate_remote_token)
        token_row = QHBoxLayout()
        token_row.addWidget(self._remote_token, 1)
        token_row.addWidget(self._remote_regen)
        form.addRow("Access token:", token_row)

        self._remote_token_error = QLabel(self._TOKEN_TOO_SHORT)
        self._remote_token_error.setWordWrap(True)
        self._remote_token_error.setStyleSheet("color: #c0392b; font-size: 11px;")
        self._remote_token_error.setVisible(False)
        form.addRow(self._remote_token_error)
        #: The running server's token (set by MainWindow), so a blank (auto)
        #: token still gets a scannable QR.
        self._remote_live_token = ""

        self._remote_url = QLabel()
        self._remote_url.setTextFormat(Qt.PlainText)  # token text is never markup
        self._remote_url.setWordWrap(True)
        self._remote_url.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._remote_url.setStyleSheet("font-family: monospace; font-size: 11px;")
        form.addRow("Open in a browser:", self._remote_url)

        self._remote_qr = QLabel()
        self._remote_qr.setStyleSheet("color: gray; font-size: 10px;")
        form.addRow("Scan to open:", self._remote_qr)

        note = QLabel(
            "By default the browser can only <b>view</b> decoded images — it "
            "cannot transmit or control the rig.  Every request needs the "
            "token.  Changes take effect as soon as you click Save.  Leave "
            "“other devices” off to keep it to this computer only."
        )
        note.setTextFormat(Qt.RichText)
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 10px;")
        form.addRow(note)

        layout.addWidget(group)

        tx_group = QGroupBox("Remote transmit")
        tx_form = QVBoxLayout(tx_group)
        self._remote_tx = QCheckBox("Allow a paired browser to transmit (key the rig)")
        self._remote_tx.setChecked(self._config.remote_tx_enabled)
        tx_form.addWidget(self._remote_tx)
        tx_note = QLabel(
            "⚠ This lets a remote browser key your transmitter over the "
            "network — you remain the control operator and are responsible "
            "for every emission (FCC Part 97).  It stays off unless you turn "
            "it on here.  Even then, a remote must take exclusive control and "
            "confirm each transmission, and the rig unkeys automatically if "
            "the browser stops responding (dead-man's-switch).  You can "
            "reclaim control at the radio at any time."
        )
        tx_note.setWordWrap(True)
        tx_note.setStyleSheet("color: gray; font-size: 10px;")
        tx_form.addWidget(tx_note)
        # v0.6.14 audit S-M3: there's no TLS yet, so with LAN access on the
        # token crosses the network in cleartext on every request.
        self._remote_lan_tx_warning = QLabel(
            "⚠ Network access + remote transmit: the link is <b>not encrypted</b>. "
            "Anyone who can watch traffic on this network can read the token "
            "and key your rig.  Use it only on a network you trust (your home "
            "LAN or a private VPN such as WireGuard/Tailscale) — never on "
            "public or shared Wi-Fi."
        )
        self._remote_lan_tx_warning.setTextFormat(Qt.RichText)
        self._remote_lan_tx_warning.setWordWrap(True)
        self._remote_lan_tx_warning.setStyleSheet("color: #c0392b; font-size: 11px;")
        tx_form.addWidget(self._remote_lan_tx_warning)
        layout.addWidget(tx_group)
        layout.addStretch(1)

        self._remote_enabled.toggled.connect(self._update_remote_url)
        self._remote_lan.toggled.connect(self._update_remote_url)
        self._remote_port.valueChanged.connect(self._update_remote_url)
        self._remote_token.textChanged.connect(self._update_remote_url)
        self._remote_lan.toggled.connect(self._update_remote_warnings)
        self._remote_tx.toggled.connect(self._update_remote_warnings)
        self._remote_enabled.toggled.connect(self._update_remote_warnings)
        self._update_remote_url()
        self._update_remote_warnings()
        return tab

    @Slot()
    def _update_remote_warnings(self) -> None:
        """S-M3: show the cleartext warning only when it applies."""
        self._remote_lan_tx_warning.setVisible(
            self._remote_enabled.isChecked()
            and self._remote_lan.isChecked()
            and self._remote_tx.isChecked()
        )

    @Slot()
    def _regenerate_remote_token(self) -> None:
        """Fill the token field with a fresh 128-bit random token (S-M2)."""
        import secrets  # noqa: PLC0415

        self._remote_token.setText(secrets.token_urlsafe(16))

    def set_remote_live_token(self, token: str) -> None:
        """Tell the Remote tab which token the running server is using."""
        self._remote_live_token = token
        self._update_remote_url()

    _TOKEN_TOO_SHORT = (
        f"Too short — use at least {MIN_TOKEN_LEN} characters, leave it "
        "blank, or click Regenerate."
    )
    #: v0.6.14 sweep: the browser sends the token in a Bearer header, which
    #: can't carry characters above U+00FF — such a token never works.
    _TOKEN_NOT_ASCII = (
        "Use plain ASCII letters, digits and punctuation only (no accents, "
        "symbols or emoji), leave it blank, or click Regenerate."
    )

    def _remote_token_ok(self) -> bool:
        token = self._remote_token.text().strip()
        # Only enforced while remote access is on: an upgrader's old short
        # token must not block saving unrelated settings (the server
        # ignores a short token anyway and mints a random one).
        if not self._remote_enabled.isChecked():
            return True
        return not token or token_is_strong(token)

    def _set_remote_token_error_text(self) -> None:
        """Pick the too-short or not-ASCII message (v0.6.14 sweep)."""
        token = self._remote_token.text().strip()
        self._remote_token_error.setText(
            self._TOKEN_TOO_SHORT if token_chars_ok(token) else self._TOKEN_NOT_ASCII
        )

    def accept(self) -> None:  # noqa: D102
        # v0.6.14 audit S-M2: refuse to save a too-short fixed token — it is
        # the only thing between the network and the rig's PTT.
        if not self._remote_token_ok():
            self._set_remote_token_error_text()
            self._remote_token_error.setVisible(True)
            tabs = self.findChild(QTabWidget)
            if tabs is not None:
                for i in range(tabs.count()):
                    if tabs.tabText(i) == "Remote":
                        tabs.setCurrentIndex(i)
                        break
            self._remote_token.setFocus()
            return
        super().accept()

    @staticmethod
    def _detect_lan_ip() -> str:
        """Best-effort primary LAN IPv4 for the browse-URL hint.

        Uses a UDP socket to a public address to learn which local
        interface would route out; nothing is actually sent.  Falls back
        to ``0.0.0.0`` when detection fails (offline, odd routing).
        """
        import socket  # noqa: PLC0415

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1, never actually reached
            return s.getsockname()[0]
        except OSError:
            return "0.0.0.0"
        finally:
            s.close()

    @staticmethod
    def _render_qr(url: str) -> QPixmap | None:
        """Render *url* to a QR-code QPixmap, or ``None`` if unavailable.

        ``segno`` is imported lazily and any failure (missing dependency
        before a reinstall, encode error) degrades to no QR rather than
        breaking the Settings dialog.
        """
        try:
            import io  # noqa: PLC0415

            import segno  # noqa: PLC0415

            buf = io.BytesIO()
            segno.make(url, error="m").save(
                buf, kind="png", scale=4, border=2, dark="#101010", light="#ffffff"
            )
            pix = QPixmap()
            pix.loadFromData(buf.getvalue(), "PNG")
            return pix
        except Exception as exc:  # noqa: BLE001 — QR is a nicety, never fatal
            _log.debug("remote QR render failed: %s", exc)
            return None

    def _remote_bind_host(self) -> str:
        """The ``remote_host`` to save for the current LAN checkbox.

        A bind address set by hand in the config file (one LAN address, or
        ``::1``) has no widget, so keep it while the checkbox still agrees
        with it.  Saving used to replace it with a default.
        """
        lan = self._remote_lan.isChecked()
        saved = self._config.remote_host
        if saved.strip() and lan != _is_loopback_host(saved):
            return saved
        return "0.0.0.0" if lan else "127.0.0.1"

    @Slot()
    def _update_remote_url(self) -> None:
        """Refresh the browse-URL hint and QR from the Remote-tab widgets."""
        # Hide a stale "too short" error as soon as the field is fixed.
        if self._remote_token_ok():
            self._remote_token_error.setVisible(False)
        else:
            self._set_remote_token_error_text()  # keep a shown error accurate
        if not self._remote_enabled.isChecked():
            self._remote_url.setText("(enable above to get a link)")
            self._remote_qr.clear()
            self._remote_qr.setText("")
            return
        host = self._remote_bind_host()
        if host == "0.0.0.0":
            host = self._detect_lan_ip()
        port = self._remote_port.value()
        token = self._remote_token.text().strip()
        # v0.6.14 audit S-M2: a blank token is the recommended (random)
        # setting, so it gets a QR too — from the running server's token, as
        # long as Save won't restart the server under a new one (it does if
        # the binding changes).
        binding_unchanged = (
            self._config.remote_enabled
            and port == self._config.remote_port
            and self._config.remote_host == self._remote_bind_host()
            and not token_is_strong(self._config.remote_token)
        )
        if not token and self._remote_live_token and binding_unchanged:
            token = self._remote_live_token
        tok = token if token else "‹auto›"
        self._remote_url.setText(f"http://{host}:{port}/?token={tok}")
        if not token:
            self._remote_qr.clear()
            self._remote_qr.setText(
                "A random token is made when the server starts — the QR shows "
                "here after Save (or click Regenerate)"
            )
            return
        if not token_is_strong(token):
            self._remote_qr.clear()
            self._remote_qr.setText(
                f"Token too short (minimum {MIN_TOKEN_LEN} characters) — no QR"
                if token_chars_ok(token)
                else "Token must be plain ASCII — no QR"  # v0.6.14 sweep
            )
            return
        pix = self._render_qr(f"http://{host}:{port}/?token={token}")
        if pix is not None:
            self._remote_qr.setText("")
            self._remote_qr.setPixmap(pix)
        else:
            self._remote_qr.setText("(QR unavailable)")

    @staticmethod
    def _add_device_items(
        combo: QComboBox,
        devices: list[AudioDevice],
        saved_name: str | None,
        saved_host_api: str,
    ) -> None:
        """Add *devices* to *combo* and select the saved one.

        The host API rides along in ``_HOST_API_ROLE`` and is preferred
        when matching, so a WASAPI pick isn't reselected as its MME twin
        (same name) — v0.6.14 audit T-L4.
        """
        name_match = exact_match = -1
        for dev in sorted(devices, key=lambda d: d.name.lower()):
            combo.addItem(f"{dev.name} ({dev.host_api})", dev.name)
            idx = combo.count() - 1
            combo.setItemData(idx, dev.host_api, _HOST_API_ROLE)
            if saved_name and dev.name == saved_name:
                if name_match < 0:
                    name_match = idx
                if exact_match < 0 and saved_host_api and dev.host_api == saved_host_api:
                    exact_match = idx
        chosen = exact_match if exact_match >= 0 else name_match
        if chosen >= 0:
            combo.setCurrentIndex(chosen)

    @staticmethod
    def _keep_absent_device(
        combo: QComboBox, saved_name: str | None, saved_host_api: str = ""
    ) -> None:
        """Keep a saved device selectable while it is unplugged.

        v0.6.14 audit UI-M3: a USB codec that was off or unplugged when
        Settings opened matched no combo entry, so the combo sat on
        "System default" and OK, pressed for any unrelated change,
        overwrote the saved name.  The device is now listed as
        "<name> (not connected)" with the saved name as its data, so OK
        keeps it and capture picks it up again once it's plugged back in.
        """
        if not saved_name or combo.findData(saved_name) >= 0:
            return
        combo.addItem(f"{saved_name} (not connected)", saved_name)
        # Keep the saved host API too, or OK while unplugged would erase it
        # and the replugged device re-resolve to its MME twin (T-L4).
        combo.setItemData(combo.count() - 1, saved_host_api, _HOST_API_ROLE)
        combo.setCurrentIndex(combo.count() - 1)

    def _build_audio_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)

        # Input device
        self._input_combo = QComboBox()
        self._input_combo.addItem("System default", None)
        self._input_devices: list[AudioDevice] = list_input_devices()
        self._add_device_items(
            self._input_combo, self._input_devices,
            self._config.audio_input_device, self._config.audio_input_host_api,
        )
        self._keep_absent_device(
            self._input_combo, self._config.audio_input_device,
            self._config.audio_input_host_api,
        )
        form.addRow("Input device:", self._input_combo)

        # Output device
        self._output_combo = QComboBox()
        self._output_combo.addItem("System default", None)
        self._output_devices: list[AudioDevice] = list_output_devices()
        self._add_device_items(
            self._output_combo, self._output_devices,
            self._config.audio_output_device, self._config.audio_output_host_api,
        )
        # PipeWire's own named sinks (e.g. a user's virtual "Radio" routing
        # sink) — empty list on macOS/Windows/no-PipeWire, so this is a
        # no-op there. Not part of the PortAudio list above: PortAudio only
        # exposes them via its JACK host API, which TxWorker deliberately
        # never writes to directly (see audio/pipewire_route.py) because
        # doing so corrupts real audio. Selecting one here instead routes
        # a normally-opened stream onto the sink via pactl.
        for sink in sorted(list_pipewire_sinks(), key=lambda s: s.description.lower()):
            label = f"{sink.description} (PipeWire)"
            self._output_combo.addItem(label, sink.description)
            if sink.description == self._config.audio_output_device:
                self._output_combo.setCurrentIndex(
                    self._output_combo.count() - 1
                )
        self._keep_absent_device(
            self._output_combo, self._config.audio_output_device,
            self._config.audio_output_host_api,
        )
        form.addRow("Output device:", self._output_combo)

        # Sample rate
        self._sample_rate = QComboBox()
        for rate in (44_100, 48_000):
            self._sample_rate.addItem(f"{rate} Hz", rate)
        idx = self._sample_rate.findData(self._config.sample_rate)
        if idx >= 0:
            self._sample_rate.setCurrentIndex(idx)
        form.addRow("Sample rate:", self._sample_rate)

        # --- Audio gain controls ---
        gain_group = QGroupBox("Software Gain")
        gain_layout = QFormLayout(gain_group)

        # Input gain slider (0–200% in 1% steps).  round(), not int():
        # 0.29 * 100 is 28.999…, and truncating it ratcheted the saved gain
        # down 1 % on every OK (v0.6.14 audit).
        in_row = QHBoxLayout()
        self._input_gain_slider = QSlider(Qt.Orientation.Horizontal)
        self._input_gain_slider.setRange(0, 200)
        self._input_gain_slider.setValue(round(self._config.audio_input_gain * 100))
        self._input_gain_label = QLabel(f"{self._config.audio_input_gain * 100:.0f}%")
        self._input_gain_label.setFixedWidth(45)
        self._input_gain_slider.valueChanged.connect(
            lambda v: self._input_gain_label.setText(f"{v}%")
        )
        in_row.addWidget(self._input_gain_slider)
        in_row.addWidget(self._input_gain_label)
        gain_layout.addRow("RX input gain:", in_row)

        # Output gain slider. Default ceiling is 100%; "Enable overdrive"
        # expands it to 200% for rigs that need higher digital drive.
        _overdrive_on = self._config.tx_output_overdrive
        out_row = QHBoxLayout()
        self._output_gain_slider = QSlider(Qt.Orientation.Horizontal)
        self._output_gain_slider.setRange(0, 200 if _overdrive_on else 100)
        self._output_gain_slider.setValue(round(self._config.audio_output_gain * 100))
        self._output_gain_label = QLabel(f"{self._config.audio_output_gain * 100:.0f}%")
        self._output_gain_label.setFixedWidth(45)
        self._output_gain_slider.valueChanged.connect(
            lambda v: self._output_gain_label.setText(f"{v}%")
        )
        # Live-push the gain to TxWorker on every tick so slider adjustments
        # take effect immediately during a Test Tone (without closing the dialog).
        self._output_gain_slider.valueChanged.connect(
            lambda v: self.output_gain_changed.emit(v / 100.0)
        )
        out_row.addWidget(self._output_gain_slider)
        out_row.addWidget(self._output_gain_label)
        _range_str = "0–200%, overdrive" if _overdrive_on else "0–100%"
        self._output_gain_row_label = QLabel(f"TX output gain ({_range_str}):")
        gain_layout.addRow(self._output_gain_row_label, out_row)

        # Overdrive toggle — expands slider ceiling from 100% to 200%.
        self._overdrive_check = QCheckBox("Enable overdrive (up to 200%)")
        self._overdrive_check.setToolTip(
            "Most setups don't need above 100%.\n"
            "Enable only if ALC won't move at max gain."
        )
        self._overdrive_check.setChecked(_overdrive_on)
        self._overdrive_check.toggled.connect(self._on_overdrive_toggled)
        gain_layout.addRow("", self._overdrive_check)

        # Test Tone button — triggers a 5 s calibration transmission.
        # Disabled only while a TX is already in flight (_tx_active, kept in
        # sync with TxWorker's lifecycle signals) — deliberately independent
        # of rig-connection state, same reasoning as the Radio panel's
        # button: VOX/manual-PTT operators never connect a rig and still
        # need to key up and calibrate ALC. ``_rig_connected`` no longer
        # gates this; kept as a constructor param for callers/tests that
        # still pass it.
        self._test_tone_btn = QPushButton("Test Tone")
        self._test_tone_btn.setToolTip(
            "Transmit the configured two-tone signal for 5 s.\n"
            "Adjust TX output gain above until ALC just barely lights on peaks.\n"
            "The gain slider remains live while the tone plays."
        )
        self._test_tone_btn.clicked.connect(self._on_test_tone_clicked)
        gain_layout.addRow("", self._test_tone_btn)
        self._update_test_tone_btn()

        # L-2: per-tone frequency spinboxes for operators who need to move
        # the test signal outside the ARRL twin-tone 700/1900 Hz default
        # (narrower passbands, mode-specific testing, etc.).  Clamped to
        # [300, 3000] Hz to stay inside any reasonable SSB filter; the
        # AppConfig __post_init__ re-clamps and swaps if hand-edited TOML
        # puts lo > hi.
        self._test_tone_lo_spin = QDoubleSpinBox()
        self._test_tone_lo_spin.setRange(300.0, 3000.0)
        self._test_tone_lo_spin.setDecimals(0)
        self._test_tone_lo_spin.setSingleStep(50.0)
        self._test_tone_lo_spin.setSuffix(" Hz")
        self._test_tone_lo_spin.setValue(self._config.test_tone_freq_lo)
        self._test_tone_lo_spin.setToolTip(
            "Lower of the two test-tone frequencies (default: 700 Hz, "
            "ARRL twin-tone standard for SSB linearity)."
        )
        gain_layout.addRow("Test tone low:", self._test_tone_lo_spin)

        self._test_tone_hi_spin = QDoubleSpinBox()
        self._test_tone_hi_spin.setRange(300.0, 3000.0)
        self._test_tone_hi_spin.setDecimals(0)
        self._test_tone_hi_spin.setSingleStep(50.0)
        self._test_tone_hi_spin.setSuffix(" Hz")
        self._test_tone_hi_spin.setValue(self._config.test_tone_freq_hi)
        self._test_tone_hi_spin.setToolTip(
            "Higher of the two test-tone frequencies (default: 1900 Hz, "
            "ARRL twin-tone standard for SSB linearity)."
        )
        gain_layout.addRow("Test tone high:", self._test_tone_hi_spin)

        form.addRow(gain_group)

        # --- Receive options ---
        rx_group = QGroupBox("Receive")
        rx_layout = QFormLayout(rx_group)

        self._weak_signal_check = QCheckBox("Weak-signal mode")
        self._weak_signal_check.setToolTip(
            "Accept weaker VIS headers in heavy noise. Occasional false VIS\n"
            "detections clear automatically. If you tune in late or miss the\n"
            "header in a fade, reception starts from line sync.\n"
            "Other audio can sometimes trigger a false start. When the signal\n"
            "stops, the no-progress timeout ends reception of the partial image."
        )
        self._weak_signal_check.setChecked(self._config.rx_weak_signal_mode)
        rx_layout.addRow(self._weak_signal_check)

        self._watchdog_spin = QSpinBox()
        self._watchdog_spin.setRange(5, 300)
        self._watchdog_spin.setSingleStep(5)
        self._watchdog_spin.setSuffix(" s")
        self._watchdog_spin.setValue(self._config.rx_watchdog_timeout_s)
        self._watchdog_spin.setToolTip(
            "How long the decoder waits without a new decoded line before\n"
            "giving up and saving the partial image.\n\n"
            "Raising this also extends the overall per-transmission budget,\n"
            "so a decode can ride out several fades of this length — under\n"
            "deep QSB the overall limit used to cut the decode short no\n"
            "matter what you set here.\n\n"
            "Default: 5 s. Increase for slow/fading HF conditions."
        )
        rx_layout.addRow("No-progress timeout:", self._watchdog_spin)

        self._final_slant_check = QCheckBox(
            "Apply slant correction to final image"
        )
        self._final_slant_check.setToolTip(
            "When enabled, the recorded audio is decoded again after the image\n"
            "completes, refining every line's timing across the whole image.\n"
            "False sync pulses are ignored, so it is safe on weak signals.\n"
            "Off by default."
        )
        self._final_slant_check.setChecked(self._config.apply_final_slant_correction)
        rx_layout.addRow(self._final_slant_check)

        # Per-line incremental decoder — on by default since v0.1.24.
        # Every mode routes through the incremental decoder for roughly
        # O(n) rather than O(n²) CPU cost.  Robot 36 additionally uses
        # the linear-chroma + interpolating upsampler path.
        self._incremental_check = QCheckBox(
            "Per-line incremental decode (all modes)"
        )
        self._incremental_check.setToolTip(
            "Decodes each line as its sync pulse arrives instead of\n"
            "reprocessing the whole buffer on every flush.\n\n"
            "Covers Scottie, Martin, PD, Wraase SC2, Pasokon, and Robot 36.\n"
            "Roughly a 50× CPU reduction on long receives, and keeps the\n"
            "decoder ahead of real-time on slower machines where the batch\n"
            "path falls behind mid-image.\n\n"
            "Robot 36 also uses linear (mean) chroma sampling and linear\n"
            "inter-row chroma upsampling — softer chroma edges vs. the\n"
            "batch decoder's median + nearest-neighbor copy.\n\n"
            "On by default.  Uncheck to fall back to the legacy batch\n"
            "decoder if a decode looks wrong."
        )
        self._incremental_check.setChecked(
            self._config.incremental_decode
        )
        rx_layout.addRow(self._incremental_check)

        form.addRow(rx_group)

        # --- RX Audio Recording ---
        rec_group = QGroupBox("RX Audio Recording")
        rec_layout = QFormLayout(rec_group)

        self._autosave_rx_audio_check = QCheckBox("Save audio file alongside each decoded image")
        self._autosave_rx_audio_check.setToolTip(
            "Saves the raw received audio alongside each decoded image\n"
            "in the Images save directory.\n\n"
            "Both WAV and FLAC are lossless — lossy formats (MP3, AAC, MP4)\n"
            "are excluded because compression artefacts degrade re-decode quality.\n\n"
            "Files use the same filename template as image auto-save\n"
            "(configured on the Images tab), with a different extension."
        )
        self._autosave_rx_audio_check.setChecked(self._config.autosave_rx_audio)
        rec_layout.addRow(self._autosave_rx_audio_check)

        self._rx_audio_format = QComboBox()
        self._rx_audio_format.addItem("WAV  (16-bit PCM, lossless, universal)", "wav")
        self._rx_audio_format.addItem("FLAC (lossless compression, ~40% smaller)", "flac")
        _fmt_idx = self._rx_audio_format.findData(self._config.rx_audio_format)
        if _fmt_idx >= 0:
            self._rx_audio_format.setCurrentIndex(_fmt_idx)
        self._rx_audio_format.setEnabled(self._config.autosave_rx_audio)
        self._autosave_rx_audio_check.toggled.connect(self._rx_audio_format.setEnabled)
        rec_layout.addRow("Format:", self._rx_audio_format)

        form.addRow(rec_group)

        return tab

    def _build_radio_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        # --- Connection mode selector ---
        mode_group = QGroupBox("Connection Mode")
        mode_form = QFormLayout(mode_group)

        self._conn_mode_combo = QComboBox()
        # OP-28: StrEnum values replace ad-hoc string literals so renames
        # are caught at the enum, not silently via combo→dispatch drift.
        self._conn_mode_combo.addItem(
            "Manual (no rig control)", RigConnectionMode.MANUAL.value,
        )
        self._conn_mode_combo.addItem(
            "Direct Serial (built-in)", RigConnectionMode.SERIAL.value,
        )
        self._conn_mode_combo.addItem(
            "rigctld (Hamlib daemon)", RigConnectionMode.RIGCTLD.value,
        )
        self._conn_mode_combo.addItem(
            "TCI (ExpertSDR2 / SunSDR)", RigConnectionMode.TCI.value,
        )
        self._conn_mode_combo.addItem(
            "FlexRadio (direct, SmartSDR)", RigConnectionMode.FLEX.value,
        )
        idx = self._conn_mode_combo.findData(self._config.rig_connection_mode)
        if idx >= 0:
            self._conn_mode_combo.setCurrentIndex(idx)
        self._conn_mode_combo.currentIndexChanged.connect(self._on_conn_mode_changed)
        mode_form.addRow("Mode:", self._conn_mode_combo)
        layout.addWidget(mode_group)

        # === Direct Serial group ===
        self._serial_group = QGroupBox("Direct Serial — Built-in Rig Control")
        serial_form = QFormLayout(self._serial_group)

        serial_help = QLabel(
            "Control your radio directly over its serial/USB port. "
            "No external software required."
        )
        serial_help.setWordWrap(True)
        serial_form.addRow(serial_help)

        # Protocol picker
        self._serial_protocol_combo = QComboBox()
        for proto_name in SERIAL_RIG_PROTOCOLS:
            self._serial_protocol_combo.addItem(proto_name)
        idx = self._serial_protocol_combo.findText(self._config.rig_serial_protocol)
        if idx >= 0:
            self._serial_protocol_combo.setCurrentIndex(idx)
        elif self._config.rig_serial_protocol:
            # M4: log when a stored protocol no longer matches any combo
            # item.  Without this, the silent fall-back to index 0
            # ("PTT Only (DTR/RTS)") would silently overwrite the user's
            # stored choice on the next save round-trip — a renamed
            # protocol or hand-edited TOML would vanish without trace.
            _log.warning(
                "Settings: stored rig_serial_protocol %r not in combo — "
                "falling back to %r",
                self._config.rig_serial_protocol,
                self._serial_protocol_combo.currentText(),
            )
        self._serial_protocol_combo.currentIndexChanged.connect(
            self._on_serial_protocol_changed
        )
        serial_form.addRow("Protocol:", self._serial_protocol_combo)

        # Serial port (shared between Direct Serial and rigctld launcher)
        self._serial_port_combo = QComboBox()
        self._serial_port_combo.setEditable(True)
        self._serial_port_combo.addItem("")
        for port_info in sorted(_list_serial_ports(), key=lambda p: p.device):
            self._serial_port_combo.addItem(port_info.device)
        if self._config.rig_serial_port:
            self._serial_port_combo.setCurrentText(self._config.rig_serial_port)
        serial_form.addRow("Serial port:", self._serial_port_combo)

        # Baud rate
        self._baud_rate_combo = QComboBox()
        for rate in _BAUD_RATES:
            self._baud_rate_combo.addItem(str(rate), rate)
        idx = self._baud_rate_combo.findData(self._config.rig_baud_rate)
        if idx >= 0:
            self._baud_rate_combo.setCurrentIndex(idx)
        serial_form.addRow("Baud rate:", self._baud_rate_combo)

        # CI-V address (Icom only)
        self._civ_address_row_label = QLabel("CI-V address:")
        civ_row = QHBoxLayout()
        self._civ_address_spin = QSpinBox()
        self._civ_address_spin.setRange(0, 255)
        self._civ_address_spin.setValue(self._config.rig_civ_address)
        self._civ_address_spin.setDisplayIntegerBase(16)
        self._civ_address_spin.setPrefix("0x")
        civ_row.addWidget(self._civ_address_spin)
        # Quick-pick for common Icom radios
        self._civ_preset_combo = QComboBox()
        self._civ_preset_combo.addItem("Select radio…")
        for radio_name, addr in sorted(ICOM_ADDRESSES.items()):
            self._civ_preset_combo.addItem(f"{radio_name} (0x{addr:02X})", addr)
        self._civ_preset_combo.currentIndexChanged.connect(self._on_civ_preset_changed)
        civ_row.addWidget(self._civ_preset_combo)
        serial_form.addRow(self._civ_address_row_label, civ_row)

        # PTT line selector (PTT-only mode)
        self._ptt_line_row_label = QLabel("PTT line:")
        self._ptt_line_combo = QComboBox()
        self._ptt_line_combo.addItem("DTR", "DTR")
        self._ptt_line_combo.addItem("RTS", "RTS")
        idx = self._ptt_line_combo.findData(self._config.rig_ptt_line)
        if idx >= 0:
            self._ptt_line_combo.setCurrentIndex(idx)
        serial_form.addRow(self._ptt_line_row_label, self._ptt_line_combo)

        # Hardware flow control (Kenwood only)
        self._kenwood_rts_check = QCheckBox("Hold RTS high (hardware flow control)")
        self._kenwood_rts_check.setChecked(self._config.rig_kenwood_rts_high)
        self._kenwood_rts_check.setToolTip(
            "Turn this on if a Kenwood radio such as the TS-2000 never answers:\n"
            "it sends nothing while RTS is low.\n"
            "Leave it off if your interface uses RTS for PTT, because it would\n"
            "key the radio the whole time you are connected."
        )
        serial_form.addRow("", self._kenwood_rts_check)

        # SSTV mode policy — mirrors WSJT-X's rig "Mode" setting (None / USB /
        # Data-Pkt) so the Band Plan button can select a data-mode variant
        # (e.g. Yaesu DATA-U/DATA-L) instead of always forcing plain USB/LSB.
        self._tune_mode_combo = QComboBox()
        self._tune_mode_combo.addItem("Don't change mode", "none")
        self._tune_mode_combo.addItem("Voice (USB/LSB)", "voice")
        self._tune_mode_combo.addItem("Data/Pkt (recommended for SSTV)", "data")
        idx = self._tune_mode_combo.findData(self._config.rig_tune_mode_policy)
        if idx >= 0:
            self._tune_mode_combo.setCurrentIndex(idx)
        self._tune_mode_combo.currentIndexChanged.connect(self._on_tune_mode_policy_changed)
        serial_form.addRow("SSTV mode:", self._tune_mode_combo)
        self._on_tune_mode_policy_changed()  # set the initial tooltip

        # Test button for serial
        self._serial_test_btn = QPushButton("Test Serial Connection")
        self._serial_test_btn.clicked.connect(self._test_serial_connection)
        serial_form.addRow("", self._serial_test_btn)

        self._serial_status = QLabel("")
        serial_form.addRow("", self._serial_status)

        layout.addWidget(self._serial_group)

        # === rigctld group ===
        self._rigctld_group = QGroupBox("rigctld — Hamlib Daemon")
        rigctld_form = QFormLayout(self._rigctld_group)

        rigctld_help = QLabel(
            "Connect to a running <b>rigctld</b> daemon, or let "
            "Open-SSTV launch one for you. Requires Hamlib installed."
        )
        rigctld_help.setWordWrap(True)
        rigctld_help.setTextFormat(Qt.TextFormat.RichText)
        # v0.3.5: Qt's QLabel.sizeHint() underestimates the height of
        # word-wrapped rich text inside a QFormLayout — the third
        # rendered line was getting clipped at the top of the label box.
        # Reserve enough vertical room for 3 wrapped lines using font
        # metrics so the fix scales with the user's UI font size.
        rigctld_help.setMinimumHeight(rigctld_help.fontMetrics().height() * 3 + 4)
        rigctld_form.addRow(rigctld_help)

        self._rigctld_host = QLineEdit(self._config.rigctld_host)
        rigctld_form.addRow("rigctld host:", self._rigctld_host)

        self._rigctld_port = QSpinBox()
        self._rigctld_port.setRange(1, 65535)
        self._rigctld_port.setValue(self._config.rigctld_port)
        rigctld_form.addRow("rigctld port:", self._rigctld_port)

        # SSTV mode policy — same 3-way choice as the Direct Serial group,
        # sharing the ``rig_tune_mode_policy`` config field.  For rigctld
        # "Data/Pkt" resolves to Hamlib's universal PKTUSB/PKTLSB
        # (band_plan.resolve_tune_mode / RIGCTLD_PROTOCOL).
        self._rigctld_tune_mode_combo = QComboBox()
        self._rigctld_tune_mode_combo.addItem("Don't change mode", "none")
        self._rigctld_tune_mode_combo.addItem("Voice (USB/LSB)", "voice")
        self._rigctld_tune_mode_combo.addItem("Data/Pkt (recommended for SSTV)", "data")
        idx = self._rigctld_tune_mode_combo.findData(self._config.rig_tune_mode_policy)
        if idx >= 0:
            self._rigctld_tune_mode_combo.setCurrentIndex(idx)
        self._rigctld_tune_mode_combo.setToolTip(
            "Applies to Band Plan tuning only.\n"
            "Data/Pkt sends Hamlib PKTUSB / PKTLSB; a rig without a data "
            "mode will reject it (shown as a tune-failed message)."
        )
        rigctld_form.addRow("SSTV mode:", self._rigctld_tune_mode_combo)

        # v0.6.14 audit T-L9: which PTT input rigctld keys.
        self._rigctld_ptt_type_combo = QComboBox()
        self._rigctld_ptt_type_combo.addItem("Default (T 1 — rig's choice)", "default")
        self._rigctld_ptt_type_combo.addItem("Mic input (T 2)", "mic")
        self._rigctld_ptt_type_combo.addItem("Data / rear input (T 3)", "data")
        idx = self._rigctld_ptt_type_combo.findData(self._config.rigctld_ptt_type)
        if idx >= 0:
            self._rigctld_ptt_type_combo.setCurrentIndex(idx)
        self._rigctld_ptt_type_combo.setToolTip(
            "Which transmit input rigctld keys.  Default leaves it to the\n"
            "Hamlib backend.  If your rig transmits but SSTV audio from the\n"
            "USB/rear port is silent (common on Kenwood), pick Data."
        )
        rigctld_form.addRow("PTT type:", self._rigctld_ptt_type_combo)

        self._test_btn = QPushButton("Test rigctld Connection")
        self._test_btn.clicked.connect(self._test_connection)
        rigctld_form.addRow("", self._test_btn)

        # Radio model combo (for auto-launching rigctld)
        # Issue #90: the list comes from the installed Hamlib (rigctld -l),
        # falling back to a built-in list when rigctld isn't installed.
        self._rig_model_combo = QComboBox()
        self._rig_model_combo.setMaxVisibleItems(20)
        rig_models, from_hamlib = available_rig_models()
        for rig in rig_models:
            self._rig_model_combo.addItem(rig.label, rig.model_id)
        self._rig_model_combo.setToolTip(
            "Every radio your installed Hamlib supports.  Type to jump."
            if from_hamlib
            else "rigctld wasn't found, so this is a short built-in list.\n"
            "Install Hamlib for every supported radio, or enter the\n"
            "model number below."
        )
        idx = self._rig_model_combo.findData(self._config.rig_model_id)
        if idx >= 0:
            self._rig_model_combo.setCurrentIndex(idx)
        rigctld_form.addRow("Radio model:", self._rig_model_combo)

        self._custom_model_id = QSpinBox()
        self._custom_model_id.setRange(0, 99999)
        self._custom_model_id.setValue(self._config.rig_model_id)
        self._custom_model_id.setToolTip(
            "Enter a Hamlib model number if your radio isn't in the list above."
        )
        rigctld_form.addRow("Custom model ID:", self._custom_model_id)
        self._rig_model_combo.currentIndexChanged.connect(
            lambda _: self._custom_model_id.setValue(
                self._rig_model_combo.currentData()
            )
        )

        # rigctld serial port & baud (for launching rigctld)
        self._rigctld_serial_combo = QComboBox()
        self._rigctld_serial_combo.setEditable(True)
        self._rigctld_serial_combo.addItem("")
        for port_info in sorted(_list_serial_ports(), key=lambda p: p.device):
            self._rigctld_serial_combo.addItem(port_info.device)
        if self._config.rig_serial_port:
            self._rigctld_serial_combo.setCurrentText(self._config.rig_serial_port)
        rigctld_form.addRow("Serial port:", self._rigctld_serial_combo)

        self._rigctld_baud_combo = QComboBox()
        for rate in _BAUD_RATES:
            self._rigctld_baud_combo.addItem(str(rate), rate)
        idx = self._rigctld_baud_combo.findData(self._config.rig_baud_rate)
        if idx >= 0:
            self._rigctld_baud_combo.setCurrentIndex(idx)
        rigctld_form.addRow("Baud rate:", self._rigctld_baud_combo)

        # Issue #90: serial-line settings.  "Default" passes nothing, so
        # Hamlib keeps the backend's own value (the pre-#90 behaviour).
        # Some backends default to RTS/CTS handshake (e.g. FT-450D),
        # which times out unless the cable and radio menu agree.
        serial_line = QWidget()
        serial_grid = QGridLayout(serial_line)
        serial_grid.setContentsMargins(0, 0, 0, 0)
        self._serial_conf_combos: dict[str, QComboBox] = {}
        for i, (attr, label) in enumerate((
            ("rig_serial_handshake", "Handshake"),
            ("rig_data_bits", "Data bits"),
            ("rig_stop_bits", "Stop bits"),
            ("rig_serial_parity", "Parity"),
            ("rig_rts_state", "RTS"),
            ("rig_dtr_state", "DTR"),
        )):
            combo = QComboBox()
            for choice in SERIAL_CONF_CHOICES[attr]:
                combo.addItem(
                    "Default" if choice in ("", 0) else str(choice), choice
                )
            idx = combo.findData(getattr(self._config, attr))
            if idx >= 0:
                combo.setCurrentIndex(idx)
            row, col = divmod(i, 3)
            serial_grid.addWidget(QLabel(f"{label}:"), row, col * 2)
            serial_grid.addWidget(combo, row, col * 2 + 1)
            self._serial_conf_combos[attr] = combo
        serial_line.setToolTip(
            "Serial-line settings rigctld uses when this app launches it.\n"
            "Default keeps the Hamlib backend's own setting.  If the radio\n"
            "times out, try Handshake: None and match the radio's CAT menu\n"
            "(e.g. CAT RTS on Yaesu).  RTS is ignored with Hardware handshake."
        )
        handshake = self._serial_conf_combos["rig_serial_handshake"]
        handshake.currentIndexChanged.connect(self._sync_rts_combo)
        self._sync_rts_combo()
        rigctld_form.addRow("Serial line:", serial_line)

        self._auto_launch = QCheckBox("Auto-launch rigctld on Connect")
        self._auto_launch.setChecked(self._config.auto_launch_rigctld)
        rigctld_form.addRow(self._auto_launch)

        btn_row = QHBoxLayout()
        self._launch_btn = QPushButton("Launch rigctld Now")
        self._launch_btn.clicked.connect(self._launch_rigctld)
        btn_row.addWidget(self._launch_btn)
        self._stop_rigctld_btn = QPushButton("Stop rigctld")
        self._stop_rigctld_btn.setEnabled(False)
        self._stop_rigctld_btn.clicked.connect(self._stop_rigctld)
        btn_row.addWidget(self._stop_rigctld_btn)
        rigctld_form.addRow("", btn_row)

        self._rigctld_status = QLabel("")
        rigctld_form.addRow("", self._rigctld_status)

        layout.addWidget(self._rigctld_group)

        # === TCI group ===
        self._tci_group = QGroupBox("TCI — Transceiver Control Interface")
        tci_form = QFormLayout(self._tci_group)

        tci_help = QLabel(
            "Connect to an ExpertSDR2 / SunSDR2 TCI server for both CAT control "
            "and RX audio over a single WebSocket connection."
        )
        tci_help.setWordWrap(True)
        tci_form.addRow(tci_help)

        self._tci_host = QLineEdit(self._config.tci_host)
        tci_form.addRow("TCI host:", self._tci_host)

        self._tci_port = QSpinBox()
        self._tci_port.setRange(1, 65535)
        self._tci_port.setValue(self._config.tci_port)
        tci_form.addRow("TCI port:", self._tci_port)

        # SSTV mode policy, as in the Serial and rigctld groups (#68).  TCI
        # servers (ExpertSDR, Thetis, SunSDR, ...) name their data modes
        # DIGU / DIGL.
        self._tci_tune_mode_combo = self._make_tune_mode_combo(
            "Applies to Band Plan tuning only.\n"
            "Data/Pkt selects DIGU / DIGL. Voice keeps DIGU / DIGL if the "
            "radio is already in them and only changes the frequency."
        )
        tci_form.addRow("SSTV mode:", self._tci_tune_mode_combo)

        layout.addWidget(self._tci_group)

        # --- FlexRadio direct (SmartSDR TCP API) ---
        self._flex_group = QGroupBox("FlexRadio — direct SmartSDR control")
        flex_form = QFormLayout(self._flex_group)

        flex_help = QLabel(
            "Control a FlexRadio 6000-series radio directly over the SmartSDR "
            "TCP API — no rigctld and no virtual serial port. Enter the "
            "radio's own IP address (not this computer's). Audio still comes "
            "from your sound device (e.g. DAX), configured on the Audio tab."
        )
        flex_help.setWordWrap(True)
        flex_form.addRow(flex_help)

        self._flex_host = QLineEdit(self._config.flex_host)
        self._flex_host.setPlaceholderText("192.168.1.50")
        flex_form.addRow("Radio IP:", self._flex_host)

        self._flex_port = QSpinBox()
        self._flex_port.setRange(1, 65535)
        self._flex_port.setValue(self._config.flex_port)
        flex_form.addRow("API port:", self._flex_port)

        self._flex_slice = QSpinBox()
        self._flex_slice.setRange(0, 7)
        self._flex_slice.setValue(self._config.flex_slice)
        self._flex_slice.setToolTip(
            "Which receiver slice to follow: 0 = A, 1 = B, and so on. "
            "The slice must be active in SmartSDR."
        )
        flex_form.addRow("Slice:", self._flex_slice)

        self._flex_test_btn = QPushButton("Test FlexRadio Connection")
        self._flex_test_btn.clicked.connect(self._test_flex_connection)
        # SSTV mode policy (#68).  SmartSDR names its data modes DIGU / DIGL.
        self._flex_tune_mode_combo = self._make_tune_mode_combo(
            "Applies to Band Plan tuning only.\n"
            "Data/Pkt selects DIGU / DIGL on the slice. Voice keeps DIGU / "
            "DIGL if the slice is already in them and only changes the "
            "frequency."
        )
        flex_form.addRow("SSTV mode:", self._flex_tune_mode_combo)

        flex_form.addRow(self._flex_test_btn)

        layout.addWidget(self._flex_group)

        # --- PTT (always visible) ---
        # v0.3.4: Callsign moved to the General tab.  This group is now
        # PTT-only; it stays on the Radio tab because PTT delay is a
        # rig-timing concern, not an app-level setting.
        misc_group = QGroupBox("PTT")
        misc_form = QFormLayout(misc_group)

        self._ptt_delay = QDoubleSpinBox()
        self._ptt_delay.setRange(0.0, 2.0)
        self._ptt_delay.setSingleStep(0.05)
        self._ptt_delay.setDecimals(2)
        self._ptt_delay.setSuffix(" s")
        self._ptt_delay.setValue(self._config.ptt_delay_s)
        misc_form.addRow("PTT delay:", self._ptt_delay)

        layout.addWidget(misc_group)

        # --- CW station ID ---
        cw_group = QGroupBox("CW Station ID")
        cw_form = QFormLayout(cw_group)

        cw_help = QLabel(
            "Appends a Morse code station ID after every SSTV transmission "
            "to satisfy regulatory identification requirements."
        )
        cw_help.setWordWrap(True)
        cw_form.addRow(cw_help)

        self._cw_enabled = QCheckBox("Append CW ID after transmissions")
        self._cw_enabled.setChecked(self._config.cw_id_enabled)
        cw_form.addRow(self._cw_enabled)

        self._cw_wpm = QSpinBox()
        self._cw_wpm.setRange(15, 30)
        self._cw_wpm.setValue(self._config.cw_id_wpm)
        self._cw_wpm.setSuffix(" WPM")
        cw_form.addRow("Speed:", self._cw_wpm)

        self._cw_tone_hz = QSpinBox()
        self._cw_tone_hz.setRange(400, 1200)
        self._cw_tone_hz.setValue(self._config.cw_id_tone_hz)
        self._cw_tone_hz.setSingleStep(50)
        self._cw_tone_hz.setSuffix(" Hz")
        cw_form.addRow("Tone:", self._cw_tone_hz)

        # Live-updating callsign label — reflects the Callsign field above
        # so the user knows which callsign will be sent without scrolling.
        _cs_display = self._callsign.text().strip().upper() or "(not set — see Callsign above)"
        self._cw_callsign_label = QLabel(_cs_display)
        self._cw_callsign_label.setStyleSheet("color: gray;")
        self._callsign.textChanged.connect(
            lambda cs: self._cw_callsign_label.setText(
                cs.strip().upper() or "(not set — see Callsign above)"
            )
        )
        cw_form.addRow("Callsign used:", self._cw_callsign_label)

        layout.addWidget(cw_group)
        layout.addStretch()

        # rigctld process handle (managed by this dialog instance)
        self._rigctld_proc: subprocess.Popen | None = None

        # Set initial visibility based on current connection mode.
        # _protocol_init_done gates baud auto-suggest so it only fires on
        # user-initiated protocol changes, not during dialog construction.
        self._protocol_init_done = False
        self._on_conn_mode_changed()
        self._protocol_init_done = True

        return tab

    def _on_conn_mode_changed(self) -> None:
        """Show/hide the serial, rigctld, and TCI groups based on the selected mode."""
        mode = self._conn_mode_combo.currentData()
        self._serial_group.setVisible(mode == RigConnectionMode.SERIAL)
        self._rigctld_group.setVisible(mode == RigConnectionMode.RIGCTLD)
        self._tci_group.setVisible(mode == RigConnectionMode.TCI)
        self._flex_group.setVisible(mode == RigConnectionMode.FLEX)
        if mode == RigConnectionMode.SERIAL:
            self._on_serial_protocol_changed()

    def _on_serial_protocol_changed(self) -> None:
        """Show/hide CI-V address and PTT line based on selected protocol."""
        proto = self._serial_protocol_combo.currentText()
        is_icom = proto == "Icom CI-V"
        is_ptt_only = proto.startswith("PTT Only")
        self._civ_address_row_label.setVisible(is_icom)
        self._civ_address_spin.setVisible(is_icom)
        self._civ_preset_combo.setVisible(is_icom)
        self._ptt_line_row_label.setVisible(is_ptt_only)
        self._ptt_line_combo.setVisible(is_ptt_only)
        self._kenwood_rts_check.setVisible(proto.startswith("Kenwood"))
        # Auto-suggest the typical baud rate for this protocol, but only on
        # user-initiated changes (not during initial dialog construction).
        if getattr(self, "_protocol_init_done", False):
            self._suggest_baud_for_protocol(proto)
        # "Data" support depends on the protocol too — refresh the tooltip.
        self._on_tune_mode_policy_changed()

    def _make_tune_mode_combo(self, tooltip: str) -> QComboBox:
        """The three-way SSTV-mode policy combo, preset from the config.

        Each connection group has its own combo over the one shared
        ``rig_tune_mode_policy`` field; ``_tune_mode_policy_for`` picks the
        one belonging to the active connection mode on save.
        """
        combo = QComboBox()
        combo.addItem("Don't change mode", "none")
        combo.addItem("Voice (USB/LSB)", "voice")
        combo.addItem("Data/Pkt (recommended for SSTV)", "data")
        idx = combo.findData(self._config.rig_tune_mode_policy)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.setToolTip(tooltip)
        return combo

    def _tune_mode_policy_for(self, conn_mode: str) -> str:
        """The policy selected in *conn_mode*'s settings group.

        Manual / PTT-only has no group of its own and keeps using the
        Serial group's combo, as it always has.
        """
        combo = {
            RigConnectionMode.RIGCTLD: self._rigctld_tune_mode_combo,
            RigConnectionMode.TCI: self._tci_tune_mode_combo,
            RigConnectionMode.FLEX: self._flex_tune_mode_combo,
        }.get(conn_mode, self._tune_mode_combo)
        return combo.currentData() or "voice"

    def _on_tune_mode_policy_changed(self) -> None:
        """Update the SSTV-mode tooltip with what "Data" resolves to.

        ``DATA_MODE_BY_PROTOCOL`` only covers protocols with a verified
        single-command data-mode selector (currently Yaesu CAT); other
        protocols silently fall back to Voice at tune time
        (``band_plan.resolve_tune_mode``) — spelling that out here so the
        limitation is visible instead of surprising.
        """
        proto = self._serial_protocol_combo.currentText()
        variants = DATA_MODE_BY_PROTOCOL.get(proto)
        if variants:
            data_hint = " / ".join(f"{fam}→{cat}" for fam, cat in variants.items())
            tooltip = (
                "Applies to Band Plan tuning only.\n"
                f"Data/Pkt on {proto}: {data_hint}."
            )
        else:
            tooltip = (
                "Applies to Band Plan tuning only.\n"
                f"Data/Pkt is not yet supported for {proto} — falls back to Voice."
            )
        self._tune_mode_combo.setToolTip(tooltip)

    # Typical baud rates for each serial protocol. Exposed as a class-level
    # constant so tests and the "Test Connection" path can reference them.
    _PROTOCOL_DEFAULT_BAUD: dict[str, int] = {
        "PTT Only (DTR/RTS)": 9600,
        "Icom CI-V": 19200,
        "Kenwood / Elecraft": 9600,
        "Yaesu CAT": 38400,
    }

    def _suggest_baud_for_protocol(self, proto: str) -> None:
        """Update the baud rate combo to the protocol's typical default.

        Called only when the user actively changes the protocol selector.
        Silently ignores unknown protocols so future additions don't break.
        """
        suggested = self._PROTOCOL_DEFAULT_BAUD.get(proto)
        if suggested is not None:
            idx = self._baud_rate_combo.findData(suggested)
            if idx >= 0:
                self._baud_rate_combo.setCurrentIndex(idx)

    def _on_civ_preset_changed(self, index: int) -> None:
        """Set the CI-V address spinbox when a preset radio is selected."""
        if index > 0:
            addr = self._civ_preset_combo.currentData()
            if addr is not None:
                self._civ_address_spin.setValue(addr)

    def _run_test_in_background(
        self,
        button: QPushButton,
        work: Callable[[], object],
        on_done: Callable[[bool, object], None],
    ) -> None:
        """Run a blocking rig test off the GUI thread (v0.6.14 audit).

        *work* runs on a daemon thread; ``on_done(ok, result_or_exc)``
        runs back on the GUI thread via the queued ``_bg_test_done``
        signal.  The button is disabled meanwhile so a second click can't
        open a second connection to the same port.
        """
        label = button.text()
        button.setEnabled(False)
        button.setText("Testing…")

        def _finish(ok: bool, value: object) -> None:
            button.setEnabled(True)
            button.setText(label)
            on_done(ok, value)

        def _thread() -> None:
            try:
                value: object = work()
                ok = True
            except Exception as exc:  # noqa: BLE001 — reported on the GUI thread
                value, ok = exc, False
            try:
                self._bg_test_done.emit(lambda: _finish(ok, value))
            except RuntimeError:
                pass  # dialog already destroyed — nobody to tell

        threading.Thread(target=_thread, name="settings-rig-test", daemon=True).start()

    @Slot(object)
    def _on_bg_test_done(self, fn: object) -> None:
        fn()  # type: ignore[operator]

    def _test_serial_connection(self) -> None:
        """Try to open and ping via the direct serial backend."""
        proto = self._serial_protocol_combo.currentText()
        port = self._serial_port_combo.currentText().strip()
        baud = self._baud_rate_combo.currentData()

        if not port:
            QMessageBox.warning(
                self, "No serial port",
                "Please select or enter a serial port.",
            )
            return

        civ = self._civ_address_spin.value()
        ptt_line = self._ptt_line_combo.currentData() or "DTR"
        kenwood_rts_high = self._kenwood_rts_check.isChecked()

        def _work() -> tuple[int, str]:
            rig = create_serial_rig(
                protocol=proto,
                port=port,
                baud_rate=baud if baud else 9600,
                ci_v_address=civ,
                ptt_line=ptt_line,
                kenwood_rts_high=kenwood_rts_high,
            )
            rig.open()
            try:
                rig.ping()
                freq = rig.get_freq()
                mode, _ = rig.get_mode()
            finally:
                rig.close()
            return freq, mode

        def _done(ok: bool, value: object) -> None:
            if ok:
                freq, mode = value  # type: ignore[misc]
                info_parts = [f"Connected via {proto} on {port}."]
                if freq > 0:
                    info_parts.append(f"Frequency: {freq / 1_000_000:.6f} MHz")
                if mode:
                    info_parts.append(f"Mode: {mode}")
                QMessageBox.information(
                    self, "Connection successful", "\n".join(info_parts),
                )
                self._serial_status.setText("Connection OK")
                self._serial_status.setStyleSheet("color: green;")
                return
            exc = value
            if isinstance(exc, RigError):
                QMessageBox.warning(
                    self, "Connection failed",
                    f"Could not connect via {proto} on {port}.\n\n"
                    f"Error: {exc}",
                )
            else:
                QMessageBox.warning(
                    self, "Connection failed",
                    f"Unexpected error:\n\n{exc}",
                )
            self._serial_status.setText(f"Failed: {exc}")
            self._serial_status.setStyleSheet("color: red;")

        self._run_test_in_background(self._serial_test_btn, _work, _done)

    def _build_images_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)

        # v0.3.4: Default TX mode moved to the General tab.  The
        # autosave-preview wiring still uses ``self._tx_mode`` as the
        # mode source, but the widget itself is constructed earlier
        # (during ``_build_general_tab``).

        # Auto-save (RX)
        self._auto_save = QCheckBox("Auto-save received images")
        self._auto_save.setChecked(self._config.auto_save)
        form.addRow(self._auto_save)

        # v0.2.8: TX auto-save — independent of RX so operators can
        # archive a log of everything they transmit without also
        # archiving every RX decode (or vice versa).
        self._autosave_tx = QCheckBox("Auto-save transmitted images")
        self._autosave_tx.setToolTip(
            "When enabled, every successful SSTV transmission (not test tone)\n"
            "is written to the Save directory using the filename template\n"
            "below. The saved image includes any TX banner that was stamped."
        )
        self._autosave_tx.setChecked(self._config.autosave_tx)
        form.addRow(self._autosave_tx)

        # Save directory
        dir_row = QHBoxLayout()
        self._save_dir = QLineEdit(self._config.images_save_dir)
        self._save_dir.setReadOnly(True)
        dir_row.addWidget(self._save_dir)
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_save_dir)
        dir_row.addWidget(browse_btn)
        form.addRow("Save directory:", dir_row)

        # v0.2.8: filename template.  Shared by RX + TX auto-save so the
        # operator gets a consistent naming convention across the
        # directory.  See ``open_sstv.templates.tokens`` for the vocabulary.
        self._autosave_pattern = QLineEdit(self._config.autosave_filename_pattern)
        self._autosave_pattern.setToolTip(
            "Tokens:\n"
            "  %d  date (YYYY-MM-DD, UTC)\n"
            "  %t  time (HHMMSS, UTC)\n"
            "  %ts Unix epoch timestamp\n"
            "  %c  your callsign\n"
            "  %m  SSTV mode (e.g. Scottie-S1)\n"
            "  %rx_tx  literal 'RX' or 'TX'\n"
            "  %%  literal percent sign\n"
            "Named aliases ({date}, {time}, {callsign}, …) also work."
        )
        self._autosave_pattern.textChanged.connect(
            self._refresh_autosave_preview
        )
        # v0.3.4: surface the filename-token reference as a clickable
        # "?" button next to the field.  The hover tooltip stayed
        # invisible to most users (especially on macOS, where QLineEdit
        # tooltips don't always trigger reliably) so the same content
        # is now one click away.
        self._autosave_pattern_help_btn = QPushButton("?")
        self._autosave_pattern_help_btn.setFixedWidth(28)
        self._autosave_pattern_help_btn.setToolTip("Show filename token reference")
        self._autosave_pattern_help_btn.clicked.connect(
            self._show_autosave_pattern_help
        )
        pattern_row = QHBoxLayout()
        pattern_row.addWidget(self._autosave_pattern, stretch=1)
        pattern_row.addWidget(self._autosave_pattern_help_btn)
        form.addRow("Filename template:", pattern_row)

        # File format — drop-down so hand-edited values (or unknown
        # formats) can't silently land users on a non-standard extension.
        self._autosave_format = QComboBox()
        for label, key in (("PNG (lossless)", "png"), ("JPG (smaller)", "jpg")):
            self._autosave_format.addItem(label, key)
        _fmt_idx = self._autosave_format.findData(
            self._config.autosave_file_format
        )
        if _fmt_idx >= 0:
            self._autosave_format.setCurrentIndex(_fmt_idx)
        self._autosave_format.currentIndexChanged.connect(
            self._refresh_autosave_preview
        )
        form.addRow("File format:", self._autosave_format)

        # Live preview — shows the concrete filename the current template
        # + format would produce right now, so the user can verify before
        # accepting the dialog.  Pure-Python, no filesystem touch.
        self._autosave_preview = QLabel()
        self._autosave_preview.setStyleSheet("color: #666; font-family: monospace;")
        self._autosave_preview.setToolTip(
            "Example filename using the current template, format, and\n"
            "your callsign at the current time. Updates live as you type."
        )
        form.addRow("Preview:", self._autosave_preview)
        self._refresh_autosave_preview()

        # --- TX Banner ---
        banner_group = QGroupBox("TX Banner")
        banner_layout = QFormLayout(banner_group)

        self._banner_enabled = QCheckBox(
            "Stamp Open-SSTV banner on transmitted images"
        )
        self._banner_enabled.setToolTip(
            "Adds a thin identification strip across the top of every\n"
            "transmitted image (not the test tone). Shows the app version\n"
            "centred and your callsign flush-right."
        )
        self._banner_enabled.setChecked(self._config.tx_banner_enabled)
        banner_layout.addRow(self._banner_enabled)

        # Background colour swatch button
        self._banner_bg_color: str = self._config.tx_banner_bg_color
        self._banner_bg_btn = QPushButton()
        self._banner_bg_btn.setFixedSize(60, 22)
        self._banner_bg_btn.setToolTip("Click to choose banner background colour")
        self._banner_bg_btn.setStyleSheet(
            f"background-color: {self._banner_bg_color}; border: 1px solid #888;"
        )
        self._banner_bg_btn.clicked.connect(self._pick_banner_bg_color)
        banner_layout.addRow("Background:", self._banner_bg_btn)

        # Text colour swatch button
        self._banner_text_color: str = self._config.tx_banner_text_color
        self._banner_text_btn = QPushButton()
        self._banner_text_btn.setFixedSize(60, 22)
        self._banner_text_btn.setToolTip("Click to choose banner text colour")
        self._banner_text_btn.setStyleSheet(
            f"background-color: {self._banner_text_color}; border: 1px solid #888;"
        )
        self._banner_text_btn.clicked.connect(self._pick_banner_text_color)
        banner_layout.addRow("Text:", self._banner_text_btn)

        # Size selector
        self._banner_size = QComboBox()
        for label, key in [("Small", "small"), ("Medium", "medium"), ("Large", "large")]:
            self._banner_size.addItem(label, key)
        _size_idx = self._banner_size.findData(self._config.tx_banner_size)
        if _size_idx >= 0:
            self._banner_size.setCurrentIndex(_size_idx)
        self._banner_size.currentIndexChanged.connect(self._refresh_banner_preview)
        banner_layout.addRow("Size:", self._banner_size)

        # Live preview — real render via apply_tx_banner() at the chosen size.
        self._banner_preview = QLabel()
        self._banner_preview.setFixedWidth(320)
        self._banner_preview.setToolTip(
            "Live preview of the banner as it will appear on transmitted images."
        )
        banner_layout.addRow("Preview:", self._banner_preview)
        self._refresh_banner_preview()

        # Preview on a real image — uses the TX panel image when one is loaded,
        # otherwise falls back to a file-picker.
        self._banner_preview_on_image_btn = QPushButton("Preview on image…")
        self._banner_preview_on_image_btn.setToolTip(
            "Show the banner applied to the current TX image.\n"
            "If no image is loaded in the TX panel, a file picker opens instead."
        )
        self._banner_preview_on_image_btn.clicked.connect(
            self._preview_banner_on_image
        )
        banner_layout.addRow("", self._banner_preview_on_image_btn)

        form.addRow(banner_group)

        # v0.3.4: Updates group moved to the General tab.

        return tab

    # === QDialog overrides ===

    def reject(self) -> None:
        """Kill any rigctld we launched before closing, then super().reject()."""
        self._stop_rigctld()
        super().reject()

    # === Private slots ===

    def _refresh_banner_preview_if_built(self) -> None:
        """Refresh the banner + autosave previews only after the Images tab has been built.

        ``_callsign.textChanged`` fires during ``_build_radio_tab`` before
        ``_build_images_tab`` has run, so ``_banner_preview`` doesn't exist
        yet.  The guard prevents an AttributeError on dialog construction.
        v0.2.8 also refreshes the filename preview from here so the
        auto-save preview picks up callsign edits made on the Radio tab
        without the user having to switch tabs.
        """
        if hasattr(self, "_banner_preview"):
            self._refresh_banner_preview()
        if hasattr(self, "_autosave_preview"):
            self._refresh_autosave_preview()

    def _test_connection(self) -> None:
        """Try to connect and ping the rigctld daemon at the current settings."""
        host = self._rigctld_host.text().strip()
        port = self._rigctld_port.value()
        ptt_type = self._rigctld_ptt_type_combo.currentData() or "default"

        def _work() -> tuple[int, str]:
            client = RigctldClient(host=host, port=port, ptt_type=ptt_type)
            try:
                client.open()
                client.ping()
                freq = client.get_freq()
                mode, _ = client.get_mode()
            finally:
                client.close()
            return freq, mode

        def _done(ok: bool, value: object) -> None:
            if ok:
                freq, mode = value  # type: ignore[misc]
                QMessageBox.information(
                    self,
                    "Connection successful",
                    f"Connected to rigctld at {host}:{port}.\n\n"
                    f"Frequency: {freq / 1_000_000:.6f} MHz\n"
                    f"Mode: {mode}",
                )
                return
            # Catch *everything*, not just RigError: a non-RigError escaping
            # this slot leaves the button looking completely dead (no dialog,
            # and on a Windows GUI build the traceback goes to a stderr that
            # doesn't exist).  A diagnostic button must always say something.
            exc = value
            _log.warning(
                "rigctld connection test to %s:%d failed: %r", host, port, exc
            )
            QMessageBox.warning(
                self,
                "Connection failed",
                f"Could not connect to rigctld at {host}:{port}.\n\n"
                f"Error: {type(exc).__name__}: {exc}\n\n"
                "Make sure rigctld is running, or use the launcher above.\n"
                "Enable diagnostics logging for the full details.",
            )

        self._run_test_in_background(self._test_btn, _work, _done)

    def _test_flex_connection(self) -> None:
        """Open a real SmartSDR session and report what the radio says."""
        from open_sstv.radio.flex import FlexRig

        host = self._flex_host.text().strip()
        port = self._flex_port.value()
        slice_index = self._flex_slice.value()
        if not host:
            QMessageBox.warning(
                self, "No radio address",
                "Enter the FlexRadio's IP address first.",
            )
            return

        def _work() -> tuple[int, str]:
            rig = FlexRig(host, port, slice_index=slice_index)
            try:
                rig.open()
                freq = rig.get_freq()
                mode, _ = rig.get_mode()
            finally:
                try:
                    rig.close()
                except Exception:  # noqa: BLE001
                    pass
            return freq, mode

        def _done(ok: bool, value: object) -> None:
            if ok:
                freq, mode = value  # type: ignore[misc]
                QMessageBox.information(
                    self,
                    "Connection successful",
                    f"Connected to FlexRadio at {host}:{port}.\n\n"
                    f"Slice {slice_index}: {freq / 1_000_000:.6f} MHz {mode}",
                )
                return
            exc = value
            _log.warning(
                "FlexRadio connection test to %s:%d failed: %r", host, port, exc
            )
            QMessageBox.warning(
                self,
                "Connection failed",
                f"Could not connect to the FlexRadio at {host}:{port}.\n\n"
                f"Error: {type(exc).__name__}: {exc}\n\n"
                "Check the radio's IP address, that SmartSDR is running, and "
                f"that slice {slice_index} is active.",
            )

        self._run_test_in_background(self._flex_test_btn, _work, _done)

    def _sync_rts_combo(self) -> None:
        """RTS is Hamlib's to drive under Hardware handshake — grey it out."""
        hardware = (
            self._serial_conf_combos["rig_serial_handshake"].currentData()
            == "Hardware"
        )
        self._serial_conf_combos["rig_rts_state"].setEnabled(not hardware)

    def _serial_conf_values(self) -> dict[str, object]:
        """The serial-line combos as ``AppConfig`` attribute values."""
        return {
            attr: combo.currentData()
            for attr, combo in self._serial_conf_combos.items()
        }

    def _serial_conf(self) -> dict[str, str]:
        """Hamlib ``-C`` params for the serial-line combos."""
        return serial_conf_from(SimpleNamespace(**self._serial_conf_values()))

    def _launch_rigctld(self) -> None:
        """Spawn a rigctld process with the current radio settings."""
        model_id = self._custom_model_id.value()
        serial_port = self._rigctld_serial_combo.currentText().strip()
        baud_rate = self._rigctld_baud_combo.currentData()
        tcp_port = self._rigctld_port.value()

        if model_id == 0:
            QMessageBox.warning(
                self, "No radio selected",
                "Please select a radio model before launching rigctld.",
            )
            return

        # OP-13: reject a serial-port string that could be mis-parsed as
        # a rigctld flag.  The editable combo allows free-form entry,
        # so a paste of "--help" or similar would otherwise end up as a
        # positional arg to Popen.  List-form argv already blocks shell
        # injection; this closes the arg-smuggling gap.
        if not is_safe_rigctld_arg(serial_port):
            QMessageBox.warning(
                self, "Unsafe serial port",
                f"Refusing to launch rigctld with serial port "
                f"{serial_port!r} — values starting with '-' are not "
                "accepted because they would be interpreted as rigctld "
                "flags.  Select a real device path.",
            )
            return

        try:
            # v0.6.14 audit UI-H1: the shared launcher — absolute rigctld
            # path from PATH (never the CWD), stderr drained so the daemon
            # can't wedge on a full pipe after MainWindow adopts it.
            self._rigctld_proc = launch_rigctld(
                model_id, tcp_port, serial_port, baud_rate or 0,
                self._serial_conf(),
            )
            self._rigctld_status.setText(f"rigctld launched (PID {self._rigctld_proc.pid})")
            self._rigctld_status.setStyleSheet("color: green;")
            self._launch_btn.setEnabled(False)
            self._stop_rigctld_btn.setEnabled(True)
        except FileNotFoundError:
            QMessageBox.warning(
                self, "rigctld not found",
                "Could not find <b>rigctld</b> on this system.\n\n"
                "Install Hamlib (e.g. <code>brew install hamlib</code> on macOS, "
                "or <code>sudo apt install libhamlib-utils</code> on Linux).",
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(
                self, "Launch failed",
                f"Could not launch rigctld:\n\n{exc}",
            )

    def _stop_rigctld(self) -> None:
        """Terminate the rigctld process we launched.

        Defensive against a process that already exited on its own
        (rigctld rejected its CLI args, port collision, etc.) — the
        ``terminate``/``wait``/``kill`` chain can raise
        ``ProcessLookupError`` or ``OSError`` and we treat that as
        "already stopped" so the dialog state stays consistent (OP-19).
        """
        if self._rigctld_proc is not None:
            # v0.6.14 audit: shared helper reaps after kill() (no zombie).
            stop_rigctld(self._rigctld_proc)
            self._rigctld_proc = None
            self._rigctld_status.setText("rigctld stopped.")
            self._rigctld_status.setStyleSheet("color: gray;")
            self._launch_btn.setEnabled(True)
            self._stop_rigctld_btn.setEnabled(False)

    def _browse_save_dir(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "Select save directory", self._save_dir.text()
        )
        if directory:
            self._save_dir.setText(directory)

    def _show_autosave_pattern_help(self) -> None:
        """Pop a modal QMessageBox listing every supported filename
        token.  Same vocabulary as the field's hover tooltip, but in a
        click-driven dialog so users (especially on macOS, where
        QLineEdit tooltips can be unreliable) actually find it."""
        QMessageBox.information(
            self,
            "Filename Template Tokens",
            "<p>The auto-save filename template is rendered at save time "
            "using these tokens:</p>"
            "<table cellpadding='4'>"
            "<tr><td><b><tt>%d</tt></b></td>"
            "<td>UTC date (YYYY-MM-DD)</td></tr>"
            "<tr><td><b><tt>%t</tt></b></td>"
            "<td>UTC time (HHMMSS)</td></tr>"
            "<tr><td><b><tt>%ts</tt></b></td>"
            "<td>Unix epoch timestamp</td></tr>"
            "<tr><td><b><tt>%c</tt></b></td>"
            "<td>Your callsign</td></tr>"
            "<tr><td><b><tt>%m</tt></b></td>"
            "<td>SSTV mode (e.g. <tt>Scottie-S1</tt>)</td></tr>"
            "<tr><td><b><tt>%rx_tx</tt></b></td>"
            "<td>Literal <tt>RX</tt> or <tt>TX</tt></td></tr>"
            "<tr><td><b><tt>%%</tt></b></td>"
            "<td>Literal percent sign</td></tr>"
            "</table>"
            "<p>Named-form aliases (<tt>{date}</tt>, <tt>{time}</tt>, "
            "<tt>{callsign}</tt>, <tt>{mode}</tt>, …) also work.</p>"
            "<p><b>Example:</b> <tt>%d_%t_%m</tt> renders as<br>"
            "<tt>2026-04-29_153000_Scottie-S1.png</tt></p>",
        )

    def _refresh_autosave_preview(self) -> None:
        """Re-render the auto-save filename preview from the current inputs.

        Builds a throwaway :class:`TokenContext` against the current
        clock, callsign, and a canonical mode (the configured default
        TX mode, or ``Scottie-S1`` if that widget hasn't been built
        yet), then resolves the template the same way the RX/TX save
        paths do. Uses ``save_dir=None`` equivalent logic by pointing
        the builder at the configured save directory only if it
        already exists — otherwise we resolve into a fixed temp path
        so the user sees a realistic filename without us creating
        directories from a preview render.

        Safe to call before the Images tab is fully built: the guard
        on ``hasattr`` is the same pattern as ``_refresh_banner_preview_if_built``.
        """
        if not hasattr(self, "_autosave_preview"):
            return
        pattern = self._autosave_pattern.text()
        fmt = self._autosave_format.currentData() or "png"
        callsign = (
            self._callsign.text().strip().upper()
            if hasattr(self, "_callsign")
            else self._config.callsign
        )
        mode_name = (
            self._tx_mode.currentData()
            if hasattr(self, "_tx_mode") and self._tx_mode.currentData()
            else "Scottie-S1"
        )
        ctx = TokenContext(
            callsign=callsign,
            mode=mode_name,
            direction="RX",
            now_utc=datetime.datetime.now(datetime.UTC),
        )
        # Resolve in-memory without touching the filesystem — the
        # preview must not ``mkdir`` the save directory, and it must
        # not pick collision suffixes from whatever files happen to be
        # in there.  Call the lower-level resolver directly.
        from open_sstv.templates.filename import sanitize_filename_component
        from open_sstv.templates.tokens import resolve_tokens

        resolved = resolve_tokens(pattern, ctx)
        stem = sanitize_filename_component(resolved)
        self._autosave_preview.setText(f"{stem}.{fmt}")

    def _refresh_banner_preview(self) -> None:
        """Re-render the banner preview label from the current selections.

        Uses the same ``apply_tx_banner`` call that ``TxWorker.transmit``
        uses — what you see here is exactly what will be stamped on air.
        The source image is a 320×240 neutral-gray fill; we crop the top
        *banner_height* rows as the preview pixmap and resize the label
        to match so the strip always fills the allocated space exactly.
        """
        from PIL import Image as _PILImage

        size_key = self._banner_size.currentData() or "small"
        source = _PILImage.new("RGB", (320, 240), (0x80, 0x80, 0x80))
        bh, fs = scaled_banner_params(size_key, source.width)
        banner = apply_tx_banner(
            source,
            _APP_VERSION,
            self._callsign.text().strip().upper(),
            self._banner_bg_color,
            self._banner_text_color,
            banner_height=bh,
            font_size=fs,
        )
        strip = banner.crop((0, 0, 320, bh))
        raw = strip.tobytes("raw", "RGB")
        qimg = QImage(raw, strip.width, strip.height, strip.width * 3,
                      QImage.Format.Format_RGB888)
        self._banner_preview.setFixedHeight(bh)
        self._banner_preview.setPixmap(QPixmap.fromImage(qimg))

    def _pick_banner_bg_color(self) -> None:
        """Open a colour picker for the TX banner background."""
        color = QColorDialog.getColor(
            QColor(self._banner_bg_color), self, "Banner background colour"
        )
        if color.isValid():
            self._banner_bg_color = color.name()
            self._banner_bg_btn.setStyleSheet(
                f"background-color: {self._banner_bg_color}; border: 1px solid #888;"
            )
            self._refresh_banner_preview()

    def _pick_banner_text_color(self) -> None:
        """Open a colour picker for the TX banner text."""
        color = QColorDialog.getColor(
            QColor(self._banner_text_color), self, "Banner text colour"
        )
        if color.isValid():
            self._banner_text_color = color.name()
            self._banner_text_btn.setStyleSheet(
                f"background-color: {self._banner_text_color}; border: 1px solid #888;"
            )
            self._refresh_banner_preview()

    def _preview_banner_on_image(self) -> None:
        """Show the banner composited onto the current TX image (or a file pick).

        When the TX panel has an image loaded (passed in via ``tx_image``),
        it is used directly so the operator sees exactly what will go on air.
        If no TX image is available, falls back to a file picker so the button
        is still useful when the dialog is opened before loading an image.

        Does not require saving settings first — current colour and size
        selections are applied live.  Large images are scaled to 80 % of the
        screen to prevent spill on laptop displays.
        """
        from pathlib import Path as _Path

        from PIL import Image as _PILImage
        from PIL import UnidentifiedImageError

        if self._tx_image is not None:
            source: _PILImage.Image = self._tx_image.convert("RGB")  # type: ignore[union-attr]
            title = "Banner preview — TX image"
        else:
            initial_dir = self._save_dir.text() or str(_Path.home())
            path, _ = QFileDialog.getOpenFileName(
                self,
                "Preview banner on image",
                initial_dir,
                "Images (*.png *.jpg *.jpeg *.bmp *.webp *.tiff *.gif);;All files (*)",
            )
            if not path:
                return
            try:
                source = upright(_PILImage.open(path)).convert("RGB")
            except (OSError, UnidentifiedImageError, _PILImage.DecompressionBombError) as exc:
                QMessageBox.warning(
                    self,
                    "Could not open image",
                    f"Failed to load {path!r}:\n\n{exc}",
                )
                return
            title = f"Banner preview — {_Path(path).name}"

        size_key = self._banner_size.currentData() or "small"
        bh, fs = scaled_banner_params(size_key, source.width)
        stamped = apply_tx_banner(
            source,
            _APP_VERSION,
            self._callsign.text().strip().upper(),
            self._banner_bg_color,
            self._banner_text_color,
            banner_height=bh,
            font_size=fs,
        )

        raw = stamped.tobytes("raw", "RGB")
        qimg = QImage(
            raw, stamped.width, stamped.height, stamped.width * 3,
            QImage.Format.Format_RGB888,
        )
        pix = QPixmap.fromImage(qimg)

        screen_geom = self.screen().availableGeometry()
        max_w = int(screen_geom.width() * 0.80)
        max_h = int(screen_geom.height() * 0.80)
        if pix.width() > max_w or pix.height() > max_h:
            pix = pix.scaled(
                max_w, max_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        lay = QVBoxLayout(dlg)
        caption = QLabel(
            f"{stamped.width}×{stamped.height} · {size_key} size "
            f"({bh} px / {fs} pt)"
        )
        caption.setStyleSheet("color: #888;")
        lay.addWidget(caption)
        img_label = QLabel()
        img_label.setPixmap(pix)
        img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(img_label)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(dlg.reject)
        btns.accepted.connect(dlg.accept)
        lay.addWidget(btns)
        dlg.exec()

    @Slot(bool)
    def _on_overdrive_toggled(self, enabled: bool) -> None:
        """Expand or contract the TX output gain slider range."""
        if enabled:
            self._output_gain_slider.setMaximum(200)
            self._output_gain_row_label.setText("TX output gain (0–200%, overdrive):")
        else:
            if self._output_gain_slider.value() > 100:
                self._output_gain_slider.setValue(100)
            self._output_gain_slider.setMaximum(100)
            self._output_gain_row_label.setText("TX output gain (0–100%):")

    @Slot()
    def _on_test_tone_clicked(self) -> None:
        """Disable the button immediately and emit the signal to main window."""
        self._tx_active = True
        self._update_test_tone_btn()
        self.test_tone_requested.emit()

    def _update_test_tone_btn(self) -> None:
        """Enable Test Tone whenever no TX is already in flight.

        Not gated on rig connection — see the comment where this button is
        built, and ``RadioPanel._update_test_tone_btn`` for the Radio-panel
        twin of this same button.
        """
        self._test_tone_btn.setEnabled(not self._tx_active)
        self._test_tone_btn.setText("Testing…" if self._tx_active else "Test Tone")

    # === TX lifecycle slots (connected by MainWindow before exec()) ===

    @Slot()
    def on_tx_started(self) -> None:
        """Called by MainWindow when any transmission begins."""
        self._tx_active = True
        self._update_test_tone_btn()

    @Slot()
    def on_tx_ended(self) -> None:
        """Called by MainWindow when a transmission completes, aborts, or errors."""
        self._tx_active = False
        self._update_test_tone_btn()

    @Slot(str)
    def on_tx_error(self, _message: str) -> None:
        """Called by MainWindow on TX error; restores button state."""
        self._tx_active = False
        self._update_test_tone_btn()

    # === Public API ===

    def result_config(self) -> AppConfig:
        """Build a new ``AppConfig`` from the current dialog state.

        Call after ``exec()`` returns ``QDialog.Accepted``.

        L4: ``currentData()`` returns ``None`` only if the combo has no
        items, which the dialog construction guarantees never happens —
        the ``or <fallback>`` patterns below are unreachable today.
        They're kept (and logged at WARNING when triggered) so a future
        widget refactor that genuinely empties a combo doesn't silently
        swap the user's selection for the fallback value.  Triggering
        any of these in normal operation is a bug worth investigating.
        """
        conn_mode_data = self._conn_mode_combo.currentData()
        if conn_mode_data is None:
            _log.warning(
                "Settings: conn_mode combo currentData() is None — "
                "falling back to MANUAL"
            )
            conn_mode = RigConnectionMode.MANUAL.value
        else:
            conn_mode = conn_mode_data

        # Serial port and baud come from the mode-specific widgets.  String
        # equality against RigConnectionMode values (StrEnum → str) keeps
        # this branch dense and immune to typos vs. bare literals (OP-28).
        if conn_mode == RigConnectionMode.SERIAL:
            serial_port = self._serial_port_combo.currentText().strip()
            baud_data = self._baud_rate_combo.currentData()
            if baud_data is None:
                _log.warning(
                    "Settings: SERIAL baud combo currentData() is None — "
                    "falling back to 9600"
                )
                baud_rate = 9600
            else:
                baud_rate = baud_data
        elif conn_mode == RigConnectionMode.RIGCTLD:
            serial_port = self._rigctld_serial_combo.currentText().strip()
            baud_data = self._rigctld_baud_combo.currentData()
            if baud_data is None:
                _log.warning(
                    "Settings: RIGCTLD baud combo currentData() is None — "
                    "falling back to 9600"
                )
                baud_rate = 9600
            else:
                baud_rate = baud_data
        else:
            serial_port = self._config.rig_serial_port
            baud_rate = self._config.rig_baud_rate

        return AppConfig(
            audio_input_device=self._input_combo.currentData(),
            audio_output_device=self._output_combo.currentData(),
            audio_input_host_api=self._input_combo.currentData(_HOST_API_ROLE) or "",
            audio_output_host_api=self._output_combo.currentData(_HOST_API_ROLE) or "",
            sample_rate=self._sample_rate.currentData(),
            default_tx_mode=self._tx_mode.currentData(),
            rig_connection_mode=conn_mode,
            rigctld_host=self._rigctld_host.text().strip(),
            rigctld_port=self._rigctld_port.value(),
            rigctld_ptt_type=self._rigctld_ptt_type_combo.currentData() or "default",
            tci_host=self._tci_host.text().strip(),
            tci_port=self._tci_port.value(),
            flex_host=self._flex_host.text().strip(),
            flex_port=self._flex_port.value(),
            flex_slice=self._flex_slice.value(),
            show_waterfall=self._config.show_waterfall,
            ptt_delay_s=self._ptt_delay.value(),
            rig_model_id=self._custom_model_id.value(),
            rig_serial_port=serial_port,
            rig_baud_rate=baud_rate,
            auto_launch_rigctld=self._auto_launch.isChecked(),
            **self._serial_conf_values(),
            rig_serial_protocol=self._serial_protocol_combo.currentText(),
            rig_civ_address=self._civ_address_spin.value(),
            rig_ptt_line=self._ptt_line_combo.currentData() or "DTR",
            rig_kenwood_rts_high=self._kenwood_rts_check.isChecked(),
            rig_tune_mode_policy=self._tune_mode_policy_for(conn_mode),
            audio_input_gain=self._input_gain_slider.value() / 100.0,
            audio_output_gain=self._output_gain_slider.value() / 100.0,
            tx_output_overdrive=self._overdrive_check.isChecked(),
            test_tone_freq_lo=self._test_tone_lo_spin.value(),
            test_tone_freq_hi=self._test_tone_hi_spin.value(),
            rx_weak_signal_mode=self._weak_signal_check.isChecked(),
            rx_watchdog_timeout_s=self._watchdog_spin.value(),
            apply_final_slant_correction=self._final_slant_check.isChecked(),
            incremental_decode=self._incremental_check.isChecked(),
            cw_id_enabled=self._cw_enabled.isChecked(),
            cw_id_wpm=self._cw_wpm.value(),
            cw_id_tone_hz=self._cw_tone_hz.value(),
            callsign=self._callsign.text().strip().upper(),
            operator_name=self._operator_name.text().strip(),
            grid_square=self._grid_square.text().strip().upper(),
            qth=self._qth.text().strip(),
            images_save_dir=self._save_dir.text(),
            auto_save=self._auto_save.isChecked(),
            autosave_rx_audio=self._autosave_rx_audio_check.isChecked(),
            rx_audio_format=self._rx_audio_format.currentData() or "wav",
            autosave_tx=self._autosave_tx.isChecked(),
            autosave_filename_pattern=self._autosave_pattern.text(),
            autosave_file_format=self._autosave_format.currentData() or "png",
            tx_banner_enabled=self._banner_enabled.isChecked(),
            tx_banner_bg_color=self._banner_bg_color,
            tx_banner_text_color=self._banner_text_color,
            tx_banner_size=self._banner_size.currentData() or "small",
            check_for_updates=self._check_updates_setting.isChecked(),
            dismissed_update_version=self._config.dismissed_update_version,
            first_launch_seen=self._config.first_launch_seen,
            # v0.4 logbook + logging.  logbook_db_path has no UI (it's
            # an advanced hand-edit-the-TOML override) but must be
            # carried through or a settings save would reset it.
            auto_log_qsos=self._auto_log_check.isChecked(),
            rx_capture_prompt=self._rx_capture_combo.currentData() or "always",
            logbook_db_path=self._config.logbook_db_path,
            # TOML-only, like logbook_db_path above: no widget sets it, so
            # it MUST be carried through or saving Settings wipes the
            # operator's extra gallery folders (and the remote gallery's,
            # which reads the same field).
            gallery_extra_dirs=self._config.gallery_extra_dirs,
            log_level=self._log_level_combo.currentData() or "INFO",
            # v0.6.7: UDP QSO log broadcast (ported from cwrobot).
            udp_log_host=self._udp_log_host.text().strip() or "127.0.0.1",
            udp_log_port=self._udp_log_port.value(),
            udp_log_format=self._udp_log_format.currentData() or "wsjtx",
            # v0.6 (Phase 2b): remote web access.  These MUST be carried
            # through or a settings save resets them to defaults (the
            # TOML-only-phase bug).  The LAN checkbox maps to the bind
            # address; see ``_remote_bind_host`` for hand-set ones.
            remote_enabled=self._remote_enabled.isChecked(),
            remote_host=self._remote_bind_host(),
            remote_port=self._remote_port.value(),
            remote_token=self._remote_token.text().strip(),
            remote_extra_hosts=[
                h.strip()
                for h in self._remote_extra_hosts.text().split(",")
                if h.strip()
            ],
            remote_tx_enabled=self._remote_tx.isChecked(),
        )

    @property
    def rigctld_process(self) -> subprocess.Popen | None:
        """Return the rigctld subprocess if we launched one."""
        return self._rigctld_proc


_ports_cache: list = []
_ports_cache_time: float = 0.0
_PORTS_CACHE_TTL_S: float = 5.0


def _is_loopback_host(host: str) -> bool:
    """True if binding *host* keeps the remote server on this computer."""
    host = host.strip()
    if host.lower() in ("", "localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _list_serial_ports() -> list:
    """Return available serial ports, cached for ``_PORTS_CACHE_TTL_S`` seconds.

    Calling ``comports()`` on every Settings open can take 100–200 ms on
    Linux with many USB devices and runs on the GUI thread. The 5-second
    TTL is short enough to pick up a device plugged in while the dialog is
    open (user closes, plugs in cable, reopens), while avoiding repeated
    enumeration when the dialog is quickly dismissed and re-opened.

    Falls back to an empty list (and logs a warning) if enumeration fails.
    """
    import time as _time

    global _ports_cache, _ports_cache_time
    now = _time.monotonic()
    if now - _ports_cache_time < _PORTS_CACHE_TTL_S:
        return _ports_cache
    try:
        _ports_cache = list(serial.tools.list_ports.comports())
    except Exception:  # noqa: BLE001
        _log.warning("Could not enumerate serial ports", exc_info=True)
        _ports_cache = []
    _ports_cache_time = now
    return _ports_cache


__all__ = ["SettingsDialog"]
