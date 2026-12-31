# SPDX-License-Identifier: GPL-3.0-or-later
"""Top-level Qt main window.

Composes the TX panel (left), RX panel (right), three worker threads
(TX playback, RX audio capture, RX decode), a menu bar (File > Settings /
Quit), optional rig polling on a 1 Hz QTimer, and auto-save of decoded
images to the configured directory.

Threading
---------

Five threads total:

* GUI thread — owns the window, the two panels, and Qt's event loop.
* TX worker thread — owns ``TxWorker``, runs encode + ``play_blocking``.
* RX audio thread — owns ``InputStreamWorker``, runs PortAudio + queue
  drain timer.
* RX decode thread — owns ``RxWorker``, runs ``Decoder.feed`` on
  flushed batches.
* Rig poll thread — owns ``_RigPollWorker``, runs blocking get_freq /
  get_mode / get_strength calls so the GUI never stalls on serial I/O.

Splitting audio capture from decoding is deliberate: a slow decode
pass must not stall the PortAudio queue drain. Each worker runs on a
dedicated ``QThread`` with its own event loop, and signals cross the
boundaries via Qt's automatic queued connections.

Signal flow
-----------

TX (unchanged from Phase 1)::

    tx_panel.transmit_requested        ──> tx_worker.transmit
    tx_panel.stop_requested            ──> _on_stop_requested (direct, UI thread)
    tx_panel.export_to_audio_requested ──> _on_export_to_audio_requested
        spawns OfflineEncodeWorker on its own QThread (one-shot)
    tx_worker.transmission_*           ──> _on_tx_*        ──> tx_panel
    tx_worker.error                    ──> _on_tx_error    ──> status bar

RX::

    rx_panel.capture_requested  ──> _on_capture_requested (UI thread)
        (True)  ──> audio_worker.start
        (False) ──> audio_worker.stop

    audio_worker.started    ──> rx_panel.set_capturing(True)
    audio_worker.stopped    ──> rx_worker.flush + rx_panel.set_capturing(False)
    audio_worker.chunk_ready──> rx_worker.feed_chunk
    audio_worker.error      ──> _on_rx_error  ──> status bar

    rx_panel.clear_requested           ──> rx_worker.reset + rx_panel.clear
    rx_panel.decode_audio_file_requested ──> _on_decode_audio_file_requested
        spawns OfflineDecodeWorker on its own QThread (one-shot)
    rx_worker.image_started ──> rx_panel.show_image_started
    rx_worker.image_complete──> rx_panel.show_image_complete
    rx_worker.error         ──> _on_rx_error

The ``stopped → flush`` wire is what makes the tail of an in-flight
image decode even when the user clicks Stop mid-transmission: the
audio worker drains its queue before emitting ``stopped``, and
``RxWorker.flush`` forces any buffered scratch samples through the
decoder one last time.

Lifecycle
---------

``closeEvent`` tears everything down in a safe order: stop TX, stop RX
audio capture, flush the decoder, quit and join all three worker
threads, and finally close the rig.
"""
from __future__ import annotations

import datetime
import io
import logging
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

_log = logging.getLogger(__name__)

#: Back-off between attempts to restart RX capture after the input device
#: was lost (2026-10 stability audit).  After the last entry, it keeps
#: retrying at that interval indefinitely: an unattended station should
#: start receiving again whenever the device comes back, without anyone
#: clicking Start.
_AUDIO_RECOVERY_DELAYS_S: tuple[int, ...] = (5, 10, 20, 40, 60)

#: Worker threads that wouldn't stop in time at shutdown, kept referenced
#: until the process exits.
#:
#: The 2026-10 stability audit measured both earlier approaches with a
#: thread busy in numpy:
#:
#: * ``QThread.terminate()`` (the old offline / connect fallback) never
#:   stopped it.  5 runs in 6 the process then aborted with "QThread:
#:   Destroyed while thread is still running" (exit 134), and 1 in 6 it hung
#:   outright, the GIL having been taken away with its owner.
#: * ``setParent(None)`` alone (the old TX / audio / RX / poll policy) aborted
#:   5 runs in 5.  It only postponed the qFatal to interpreter shutdown,
#:   when PySide destroys the still-running ``QThread``.
#:
#: What works, 5 runs in 5, is to detach, keep the ``(thread, worker)`` pair
#: referenced here, and have ``app.main`` leave with ``os._exit()`` whenever
#: this list isn't empty, so finalization never destroys a live thread.
_DETACHED_AT_SHUTDOWN: list[tuple[object, object]] = []


def _detach_running_thread(thread: QThread, worker: object, label: str) -> None:
    """Hand a thread that won't stop to the process instead of killing it."""
    _log.warning(
        "%s did not stop in time at shutdown; detaching it to exit "
        "without terminate()", label,
    )
    thread.setParent(None)
    _DETACHED_AT_SHUTDOWN.append((thread, worker))

from PySide6.QtCore import (
    QEventLoop,
    QMetaObject,
    QObject,
    Qt,
    QThread,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from open_sstv import __version__
from open_sstv.audio.devices import (
    AudioDevice,
    find_input_device_by_name,
    find_output_device_by_name,
)
from open_sstv.audio.file_io import flac_missing_text
from open_sstv.audio.input_stream import (
    DEFAULT_BLOCKSIZE,
    InputStreamWorker,
)
from open_sstv.audio.pipewire_route import PipeWireSink, find_pipewire_sink_by_name
from open_sstv.audio.tci_input_stream import TciInputStreamWorker
from open_sstv.config.schema import AppConfig
from open_sstv.config.store import last_corrupt_backup, load_config, save_config
from open_sstv.core.modes import Mode
from open_sstv.fsutil import atomic_write_bytes
from open_sstv.image_io import upright
from open_sstv.logbook import QSO, LogbookCoordinator, QsoLoggingError, UdpQsoLogger
from open_sstv.logbook.coordinator import mode_display_name
from open_sstv.radio.band_plan import (
    FLEX_PROTOCOL,
    RIGCTLD_PROTOCOL,
    TCI_PROTOCOL,
    mode_family,
    resolve_tune_mode,
)
from open_sstv.radio.base import ManualRig, Rig, RigConnectionMode
from open_sstv.radio.exceptions import RigCommandError, RigError
from open_sstv.radio.rigctld import RigctldClient, is_safe_rigctld_arg
from open_sstv.radio.rigctld_launcher import (
    launch_rigctld,
    serial_conf_from,
    stop_rigctld,
)
from open_sstv.radio.serial_rig import create_serial_rig
from open_sstv.remote import (
    MIN_TOKEN_LEN,
    ComposeService,
    ControlPlane,
    EventHub,
    GalleryService,
    RemoteServer,
    normalise_hosts,
    token_is_strong,
)
from open_sstv.templates import TokenContext, build_autosave_filename, run_migration
from open_sstv.ui.audio_level_strip import AudioLevelStrip
from open_sstv.ui.first_launch_dialog import FirstLaunchDialog
from open_sstv.ui.gallery_dialog import GalleryDialog
from open_sstv.ui.log_qso_dialog import LogQsoDialog
from open_sstv.ui.logbook_dialog import LogbookDialog
from open_sstv.ui.offline_workers import OfflineDecodeWorker, OfflineEncodeWorker
from open_sstv.ui.radio_panel import RadioPanel
from open_sstv.ui.rx_panel import RxPanel
from open_sstv.ui.settings_dialog import SettingsDialog
from open_sstv.ui.tx_panel import TxPanel
from open_sstv.ui.update_banner import UpdateBanner
from open_sstv.ui.update_checker import UpdateCheckerWorker
from open_sstv.ui.waterfall_widget import WaterfallWindow
from open_sstv.ui.workers import RxWorker, TxWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from PIL.Image import Image as PILImage


class _RigPollWorker(QObject):
    """Polls the rig for frequency, mode, and S-meter on a dedicated thread.

    The ``poll`` slot blocks on serial/socket I/O; by running on its own
    ``QThread`` it cannot freeze the GUI regardless of connection quality.
    The GUI thread fires the 1 Hz ``_rig_poll_timer``; that timer's
    ``timeout`` signal is connected here via a queued connection so the
    actual blocking call happens on this object's thread.
    """

    poll_result = Signal(int, str, int)  # (freq_hz, mode_name, strength_db)
    poll_error = Signal()
    #: Emitted exactly once when ``_POLL_FAIL_THRESHOLD`` consecutive polls
    #: fail.  ``MainWindow`` stops the timer and reverts to disconnected state.
    radio_disconnected = Signal()
    #: Emitted when a band-plan ``tune()`` call fails — a rejected/timed-out
    #: CAT command, or a frequency readback that doesn't match what was
    #: requested.  Payload is a human-readable reason for the status bar.
    tune_failed = Signal(str)

    #: How many consecutive poll failures trigger the auto-disconnect signal.
    _POLL_FAIL_THRESHOLD: int = 3

    #: Retry budget for the post-tune frequency readback (~300 ms total).
    #: TCI/FlexRadio's get_freq() reflects an async server push rather than
    #: set_freq() itself, so the very first read can beat that round trip
    #: and read the pre-tune value — retrying a couple of times absorbs the
    #: race instead of misreporting it as a rejected command. Costs nothing
    #: on the success path: the loop returns on the first matching read.
    _FREQ_SETTLE_RETRIES: int = 2
    _FREQ_SETTLE_DELAY_S: float = 0.15
    #: Tolerance instead of exact equality, so a step-quantizing rig (e.g.
    #: one that snaps to the nearest 10 Hz) doesn't false-fail — band-plan
    #: entries are tens of kHz apart at minimum, so this can't mask a
    #: genuine rejection.
    _FREQ_TOLERANCE_HZ: int = 10

    def __init__(self) -> None:
        super().__init__()
        self._rig: Rig = ManualRig()
        self._consecutive_errors: int = 0
        #: v0.6.14 audit (UI low): at most one poll queued or running.  The
        #: 1 Hz timer used to queue a poll every second regardless, so a
        #: slow rig (2 s CAT timeouts) piled them up — and the backlog kept
        #: running after TX started, interleaving CAT reads with PTT on the
        #: same port (the OP-47 failure).  ``claim_poll`` (GUI thread) and
        #: the end of ``poll`` (this thread) hand the flag back and forth.
        self._poll_lock = threading.Lock()
        self._poll_pending: bool = False
        #: Set from the GUI thread for the whole TX; a poll that was already
        #: queued when TX began returns without touching the rig.
        self._suspended = threading.Event()
        #: Latches once per rig so an unsupported S-meter is logged a single
        #: time instead of once per second.
        self._strength_unsupported: bool = False

    def set_rig(self, rig: Rig) -> None:
        """Swap the rig reference. GIL-safe for a plain attribute store."""
        self._rig = rig
        self._consecutive_errors = 0
        self._strength_unsupported = False

    def claim_poll(self) -> bool:
        """Reserve the single poll slot; ``False`` if one is still pending."""
        with self._poll_lock:
            if self._poll_pending:
                return False
            self._poll_pending = True
            return True

    def set_suspended(self, suspended: bool) -> None:
        """Suspend/resume polling for the duration of a TX. Thread-safe."""
        if suspended:
            self._suspended.set()
        else:
            self._suspended.clear()

    @Slot()
    def poll(self) -> None:
        """Read freq/mode/strength from the rig. Blocks; runs on worker thread."""
        try:
            if not self._suspended.is_set():
                self._poll_once()
        finally:
            with self._poll_lock:
                self._poll_pending = False

    def _poll_once(self) -> None:
        try:
            freq = self._rig.get_freq()
            mode_name, _ = self._rig.get_mode()
        except Exception:  # noqa: BLE001 — catch RigError + any raw OSError/termios.error
            self._consecutive_errors += 1
            self.poll_error.emit()
            if self._consecutive_errors == self._POLL_FAIL_THRESHOLD:
                self.radio_disconnected.emit()
            return
        # The S-meter is cosmetic and not every backend implements it (a
        # rigctld backend without a STRENGTH level answers ``RPRT -11``).
        # Polling it in the same try as freq/mode meant an unsupported
        # S-meter tripped the 3-strike auto-disconnect and dropped a rig
        # whose PTT and frequency control were working fine.  Failure here
        # is now non-fatal: report 0 and keep the connection.
        try:
            strength = self._rig.get_strength()
        except Exception as exc:  # noqa: BLE001 — optional reading, never fatal
            if not self._strength_unsupported:
                self._strength_unsupported = True
                _log.info(
                    "rig S-meter unavailable (%s) — continuing without it", exc
                )
            strength = 0
        self._consecutive_errors = 0
        self.poll_result.emit(freq, mode_name, strength)

    @Slot(int, str, int, bool)
    def tune(
        self,
        freq_hz: int,
        mode: str,
        passband_hz: int,
        mode_is_exact: bool = False,
    ) -> None:
        """Send a frequency + mode command to the rig.

        Runs on the rig-poll thread (queued from ``MainWindow._request_tune``
        signal) so it cannot race with the 1 Hz ``poll`` slot — both live on
        the same event loop.  Failures emit ``tune_failed`` so the GUI thread
        can surface them; the poll cycle still catches any persistent
        connection problem within 3 s independently.

        With ``mode_is_exact`` false (the default, a "voice" tune) mode is
        only re-sent if the current mode's **sideband family** differs from
        the target's.  This preserves data-variant modes (IC-7300 ``USB-D``,
        Yaesu ``USB-DATA``, Kenwood / Hamlib ``PKTUSB``, …) when the
        band-plan entry's family matches what the user is already on, so a
        band-plan pick doesn't clobber the rig's data routing and re-enable
        the speech processor.

        With ``mode_is_exact`` true — set when the "Data/Pkt" policy
        resolved to a real data mode like ``PKTUSB`` — the comparison is by
        the full mode string instead: the rig is switched unless it is
        *already* on exactly that mode, because ``PKTUSB`` and ``USB`` share
        a family and the family check would otherwise never move an operator
        off plain USB into the data mode they asked for.

        Band-edge crossings that flip sideband (e.g. 20 m USB → 40 m LSB)
        still switch correctly under either rule.

        The frequency-set, mode-change, and frequency-verification steps each
        catch their own exception independently instead of sharing one
        ``try`` — a frequency-verification failure must never suppress the
        mode change, and vice versa.  This matters because ``get_freq()``
        isn't a synchronous radio query on every backend: TCI and FlexRadio
        return a locally-cached value that a background thread updates from
        an async server push, not from ``set_freq()`` itself, so a readback
        taken immediately after ``set_freq()`` can (often does) read the
        pre-tune value.  ``_verify_freq_settled`` retries briefly to absorb
        that race instead of misreporting it as a rejected command — and
        because it runs *after* the mode change here, a genuine or false
        frequency failure can never block the mode change from happening.
        """
        errors: list[str] = []

        freq_set_ok = True
        try:
            self._rig.set_freq(freq_hz)
        except Exception as exc:  # noqa: BLE001 — same tolerance as poll()
            freq_set_ok = False
            errors.append(f"set frequency: {exc}")

        if mode:
            try:
                try:
                    current_mode, _ = self._rig.get_mode()
                except Exception as exc:  # noqa: BLE001 — same tolerance as poll()
                    _log.debug("tune: get_mode failed, assuming mode switch needed: %s", exc)
                    current_mode = ""
                if mode_is_exact:
                    needs_switch = current_mode.strip().upper() != mode.strip().upper()
                else:
                    needs_switch = mode_family(current_mode) != mode_family(mode)
                if needs_switch:
                    self._rig.set_mode(mode, passband_hz)
            except Exception as exc:  # noqa: BLE001 — same tolerance as poll()
                errors.append(f"set mode: {exc}")

        if freq_set_ok:
            freq_error = self._verify_freq_settled(freq_hz)
            if freq_error is not None:
                errors.append(str(freq_error))

        if errors:
            # M10: log so failures are visible in OPEN_SSTV_DEBUG=1, and emit
            # tune_failed so the GUI thread can also show it to the user —
            # previously this was logged only, and the "Tuning to…" status
            # message wasn't corrected, so a rejected tune looked identical
            # to a successful one.  Persistent connection loss is still
            # surfaced via the next poll cycle within ~3 s.
            reason = "; ".join(errors)
            _log.warning(
                "tune to %d Hz (%s) failed: %s", freq_hz, mode or "mode unchanged", reason
            )
            self.tune_failed.emit(reason)

    def _verify_freq_settled(self, freq_hz: int) -> Exception | None:
        """Read back the frequency after ``set_freq()``, tolerating a brief
        settle delay on async-cached backends (TCI, FlexRadio).

        Returns ``None`` on a match (or on a ``0`` readback, meaning this
        backend doesn't report frequency at all — e.g. ``SerialPttRig``) or
        the exception describing the failure otherwise.  Retries up to
        ``_FREQ_SETTLE_RETRIES`` times with ``_FREQ_SETTLE_DELAY_S`` between
        reads before giving up; a read that raises outright (a real I/O or
        protocol error, not a stale cache) is reported immediately without
        retrying.
        """
        actual_freq = 0
        for attempt in range(self._FREQ_SETTLE_RETRIES + 1):
            try:
                actual_freq = self._rig.get_freq()
            except Exception as exc:  # noqa: BLE001 — same tolerance as poll()
                return exc
            if not actual_freq or abs(actual_freq - freq_hz) <= self._FREQ_TOLERANCE_HZ:
                return None
            if attempt < self._FREQ_SETTLE_RETRIES:
                time.sleep(self._FREQ_SETTLE_DELAY_S)
        return RigCommandError(
            f"radio still at {actual_freq} Hz — frequency change rejected "
            "(check VFO/dial lock, memory mode, or band-edge limits)"
        )


class _RigConnectWorker(QObject):
    """One-shot: runs rig.open() + rig.ping() on a background thread.

    Prevents the GUI from freezing for up to ~4 s on unresponsive radios
    (OP2-02).  Caller supplies a ``threading.Event``; when set the worker
    silently discards any pending emit so a timeout or cancel can win the
    race without a spurious success/error reaching the GUI.
    """

    succeeded = Signal(object)  # emits the connected Rig instance
    failed = Signal(str)        # emits a human-readable error message

    def __init__(self, rig: Rig, cancel: threading.Event) -> None:
        super().__init__()
        self._rig = rig
        self._cancel = cancel

    def _close_quietly(self) -> None:
        """Best-effort close of a rig we opened but nobody will use."""
        try:
            self._rig.close()
        except Exception:  # noqa: BLE001 — already abandoned; never raise
            pass

    @Slot()
    def run(self) -> None:
        try:
            self._rig.open()
            if self._cancel.is_set():
                # v0.4.0 audit high #7: the GUI timeout/cancel won the
                # race but open() succeeded anyway — close what we just
                # opened or it leaks for the process lifetime (a leaked
                # exclusive COM handle on Windows makes every subsequent
                # Connect fail until the app restarts; a leaked TCI
                # socket keeps a recv daemon thread alive per attempt).
                self._close_quietly()
                return
            self._rig.ping()
            if self._cancel.is_set():
                self._close_quietly()
                return
            # Log the outcome: a successful connect left no trace at all, so
            # a bug report's log couldn't show whether the rig ever attached.
            _log.info("rig connected: %s", getattr(self._rig, "name", self._rig))
            self.succeeded.emit(self._rig)
        except RigError as exc:
            _log.warning("rig connect failed: %s", exc, exc_info=True)
            try:
                self._rig.close()
            except Exception:  # noqa: BLE001
                pass
            if not self._cancel.is_set():
                self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            _log.warning("rig connect failed (unexpected): %s", exc, exc_info=True)
            try:
                self._rig.close()
            except Exception:  # noqa: BLE001
                pass
            if not self._cancel.is_set():
                self.failed.emit(str(exc))


class _RigConnectRelay(QObject):
    """Receives _RigConnectWorker signals on the GUI thread.

    Plain Python callables (lambdas) have no QObject thread affinity, so
    PySide6 cannot guarantee which thread delivers a QueuedConnection event
    to them — in practice the delivery lands on the worker thread, where
    every widget mutation in on_success/on_error is silently dropped and
    QTimer.stop() is called from the wrong thread.

    This relay is a QObject that is never moved off the GUI thread.
    AutoConnection from the worker thread therefore automatically promotes
    to QueuedConnection and the slots execute on the GUI event loop.
    """

    def __init__(
        self,
        on_success: Callable[[Rig], None],
        on_error: Callable[[str], None],
        thread: QThread,
        timer: QTimer,
        cancel: threading.Event,
    ) -> None:
        super().__init__()
        self._on_success = on_success
        self._on_error = on_error
        self._thread = thread
        self._timer = timer
        self._cancel = cancel

    @Slot(object)
    def on_succeeded(self, rig: Rig) -> None:
        if self._cancel.is_set():
            # v0.6.14 sweep: the worker saw no cancel and emitted, but the
            # timeout / Cancel won the race before this queued slot ran.
            # Nobody will adopt this rig — close it, or the port leaks (an
            # exclusive COM handle on Windows blocks every later Connect).
            # Off the GUI thread: a serial close can block on the backend.
            def _close() -> None:
                try:
                    rig.close()
                except Exception:  # noqa: BLE001 — abandoned; never raise
                    pass

            _log.info("rig connect succeeded after timeout/cancel — closing it")
            threading.Thread(target=_close, name="sstv-rig-late-close", daemon=True).start()
            return
        self._cancel.set()  # prevent late timeout from also calling on_error
        self._timer.stop()
        self._thread.quit()
        self._on_success(rig)

    @Slot(str)
    def on_failed(self, message: str) -> None:
        if self._cancel.is_set():
            return
        self._cancel.set()
        self._timer.stop()
        self._thread.quit()
        self._on_error(message)


class MainWindow(QMainWindow):
    """The Phase 2 main window: TX + RX side-by-side, three worker threads."""

    #: How long to wait for rig.open()+ping() before giving up (seconds).
    _CONNECT_TIMEOUT_S: float = 5.0

    #: Private signals used to dispatch ``start``/``stop`` calls onto
    #: the audio worker thread. We can't just call
    #: ``self._audio_worker.start(...)`` directly — that would run the
    #: PortAudio open on the UI thread. Emitting via signals means Qt's
    #: auto-connect promotes the call to a ``QueuedConnection`` and the
    #: slot executes on the worker thread's event loop.
    _request_start_capture = Signal(object, int, int)
    _request_stop_capture = Signal()
    #: Routes the "Clear" action to RxWorker.reset() via a queued connection
    #: so the reset runs on the RX decode thread, not the GUI thread.
    _request_rx_reset = Signal()
    #: Fires on app close to stop the RxWorker's wall-clock watchdog QTimer
    #: on its owning thread. Without it, the timer is still active when
    #: ``_rx_thread.quit()`` returns and the later destructor on the GUI
    #: thread prints "QObject::killTimer: Timers cannot be stopped from
    #: another thread".
    _request_rx_shutdown = Signal()
    #: Dispatch TX calls to the TX worker thread via queued connection.
    #: Direct method calls from the GUI thread would run on the wrong thread.
    _request_transmit = Signal(object, object)  # (PIL.Image, Mode)
    _request_test_tone = Signal()
    #: v0.6 (Phase 3c): a remote confirm() marshals here (from a request
    #: thread) onto the GUI thread, which re-checks the control-plane state
    #: and then keys the rig via ``_request_transmit`` — the "web is just
    #: another Send button" seam.  Carries (image_id, mode-value).
    _remote_tx_request = Signal(str, str)
    #: Gates the RX decoder on/off during TX (queued → RxWorker thread).
    _request_rx_gate = Signal(bool)
    #: Settings-change dispatchers — queued to RxWorker so decoder rebuilds
    #: happen on the worker thread, never racing with feed_chunk.
    _rx_weak_signal_changed = Signal(bool)
    _rx_watchdog_timeout_changed = Signal(int)
    _rx_incremental_decode_changed = Signal(bool)
    _rx_sample_rate_changed = Signal(int)
    #: OP-09: cover the previously-direct-call settings too so every
    #: per-worker setting flows through a queued connection on its
    #: receiver's event loop.  Symmetry > convenience.
    _rx_final_slant_correction_changed = Signal(bool)
    _tx_sample_rate_changed = Signal(int)
    #: Relays a band-plan tune request from the GUI thread to the rig-poll
    #: thread.  Qt auto-promotes cross-thread connections to QueuedConnection,
    #: so ``_RigPollWorker.tune`` executes on its own event loop — safely
    #: serialised with the 1 Hz ``poll`` slot on the same thread.
    # (freq_hz, rig_mode, passband_hz, mode_is_exact)
    _request_tune = Signal(int, str, int, bool)
    #: GUI → rig-poll thread, emitted only when ``claim_poll`` succeeded.
    _request_rig_poll = Signal()
    #: Triggers the one-shot update check on the update worker thread.
    _request_update_check = Signal()

    def __init__(
        self,
        rig: Rig | None = None,
        output_device: AudioDevice | PipeWireSink | int | None = None,
        input_device: AudioDevice | int | None = None,
        config: AppConfig | None = None,
        parent: QMainWindow | None = None,
        *,
        config_corrupt_backup: Path | None = None,
        config_unreadable: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Open-SSTV")
        # v0.3.5: default geometry tuned so the TX panel opens wide
        # enough for exactly 4 template gallery cards in a row at the
        # 140 px max thumbnail width with the 8 px flow-layout gutter.
        # Initial splitter sizes apply the 640 / 540 split (see below);
        # users can resize freely after launch and the gallery flow
        # layout reflows to fit more or fewer cards per row.
        self.resize(1280, 720)

        # Only consult ``last_corrupt_backup()`` (below) when we actually
        # loaded the config from disk.  An injected config (tests,
        # embedded use) has no corrupt-backup relationship, and reading
        # the process-global would otherwise surface a stale result from
        # an unrelated prior ``load_config`` call.
        loaded_config_from_disk = config is None
        self._config = config if config is not None else load_config()

        # Rig starts as ManualRig (no-op). The user clicks "Connect Rig"
        # in the radio panel to establish a live rigctld link; the settings
        # dialog configures host/port.
        self._rig: Rig = rig if rig is not None else ManualRig()

        # Resolve saved device names from config to real AudioDevice objects.
        # If the caller passed explicit devices, use those; otherwise look up
        # what the user last selected in Settings.
        # OP-18: track whether a saved-but-missing device fell back to the
        # system default so we can surface a status-bar notice once the
        # status bar exists later in __init__.
        self._missing_devices: list[str] = []
        explicit_output_device = output_device is not None
        if output_device is None:
            output_device = find_output_device_by_name(
                self._config.audio_output_device,
                host_api=self._config.audio_output_host_api or None,
            )
            # Not a PortAudio/ALSA device by that name — try a PipeWire
            # sink (e.g. a user's virtual "Radio" routing sink). PortAudio
            # only exposes those under its JACK host API, which is unsafe
            # to write to directly (see audio/pipewire_route.py); TxWorker
            # routes a PipeWireSink via pactl instead of opening it as a
            # PortAudio device.
            if output_device is None:
                output_device = find_pipewire_sink_by_name(
                    self._config.audio_output_device
                )
            if output_device is None and self._config.audio_output_device:
                self._missing_devices.append(
                    f"output '{self._config.audio_output_device}'"
                )
        if input_device is None:
            input_device = find_input_device_by_name(
                self._config.audio_input_device,
                host_api=self._config.audio_input_host_api or None,
            )
            if input_device is None and self._config.audio_input_device:
                self._missing_devices.append(
                    f"input '{self._config.audio_input_device}'"
                )
        self._input_device = input_device
        self._rigctld_proc: subprocess.Popen | None = None
        self._waterfall_window: WaterfallWindow | None = None
        self._capture_running: bool = False
        self._last_abort_was_watchdog: bool = False
        #: Set by _on_audio_device_lost so _on_rx_stopped can re-show the
        #: disconnect message instead of clobbering it with "Capture stopped."
        self._last_rx_disconnect_msg: str = ""
        #: Set by _on_rx_audio_error when stream-open fails so _on_rx_stopped
        #: can re-show the error instead of overwriting with "Not listening…".
        self._last_rx_audio_error_msg: str = ""
        #: When True, RxWorker status_update signals are silently dropped so
        #: "Listening… Xs buffered" updates can't overwrite disconnect or stopped
        #: messages.  Cleared by _on_rx_started when the stream is confirmed up.
        self._suppress_rx_status_updates: bool = True
        #: Watchdog budget (seconds) of the most recently fired TX watchdog,
        #: forwarded by ``TxWorker.watchdog_fired``.  Used by
        #: ``_on_tx_aborted`` to format a precise "exceeded N s" message
        #: instead of hardcoding the value (the budget is now per-
        #: transmission, see ``_compute_playback_watchdog_s``).
        self._last_watchdog_duration_s: float = 0.0
        self._last_tx_was_test_tone: bool = False
        #: Whether the transmission currently in flight was started by the
        #: remote control plane.  _remote_tx_ended fires on ANY completion
        #: signal, so without this a *local* transmission finishing reset
        #: the plane out of TRANSMITTING.
        self._last_tx_was_remote: bool = False
        #: Set by _on_tx_error so _on_tx_aborted doesn't wipe the error
        #: message with "Transmission aborted." before the user can read it.
        self._tx_error_pending: bool = False
        #: H7: tracks the closure currently connected to
        #: ``RxWorker.reset_done`` so a rapid Start / Stop / Start can
        #: disconnect-by-reference instead of nuking all connections
        #: (which fires a noisy ``RuntimeWarning`` from PySide6 when
        #: there's nothing to disconnect).
        #: Armed by _set_capture / the audio-worker swap before asking the
        #: RxWorker to reset; consumed by _start_capture_after_reset when
        #: reset_done arrives.  Replaces a bare closure connected to
        #: reset_done: a plain callable has no QObject affinity, so PySide
        #: invoked it directly on the RX decode thread — running
        #: sd.query_devices() and writing _input_device from there.
        self._start_capture_armed: bool = False
        #: M16: set by ``_on_audio_device_lost`` so ``_start_once``
        #: knows to re-resolve the PortAudio index for the saved device
        #: name (USB replug typically reassigns the index).  Avoids the
        #: 50–500 ms ``sd.query_devices()`` GUI-thread freeze on every
        #: capture start in the common case where nothing changed.
        self._input_device_needs_relookup: bool = False
        #: v0.2.8: latest TX image captured (after banner compositing, before
        #: encoding) so it can be auto-saved on ``transmission_complete``
        #: when ``autosave_tx`` is enabled.  Cleared after each save so a
        #: follow-up test tone (which never emits ``tx_image_prepared``)
        #: cannot accidentally re-save the previous real transmission.
        self._last_tx_image: PILImage | None = None
        self._last_tx_mode: Mode | str | None = None
        #: Raw RX audio buffer set by ``_on_rx_audio_ready`` and consumed by
        #: ``_on_rx_image_complete``.  Both fire from the same worker ``_dispatch``
        #: call, so the audio is always available when the image handler runs.
        #: v0.6.14 audit: tagged with the live decode's mode and VIS, and
        #: only the live path consumes it, so an offline-decoded image that
        #: lands in between can never be saved with the live recording.
        self._pending_rx_audio: tuple | None = None  # (audio_f64, sample_rate, mode, vis)
        #: Same streak logic as ``_autosave_failing``, for RX audio saves.
        self._rx_audio_save_failing: bool = False
        #: True between ``_on_tx_started`` raising the RX gate and
        #: ``_schedule_rx_resume`` lifting it (v0.6.14 audit).
        self._rx_gate_raised: bool = False
        #: OP-47: remembers whether the 1 Hz rig-poll timer was running when
        #: TX started, so ``_unlock_rig_controls`` can resume it only if the
        #: rig is still connected. The poll is *suspended* for the duration
        #: of every TX — without this, CAT reads (get_freq / get_mode /
        #: get_strength) can interleave with PTT writes on the same serial
        #: port, which on Windows triggers a USB-CODEC renegotiation that
        #: drops both the virtual COM port and the rig's USB audio device.
        #: Same issue is why WSJT-X / JS8Call / MMSSTV all gate polling
        #: during TX.
        self._rig_poll_was_active: bool = False

        # --- Logbook (v0.4) ---
        #: Builds draft QSOs at TX/RX completion and owns the SQLite
        #: store (opened lazily on first use).  The lambda indirection
        #: matters: ``self._config`` is *replaced* on settings save, so
        #: a direct reference would go stale.
        self._logbook_coordinator = LogbookCoordinator(lambda: self._config)
        self._logbook_dialog: LogbookDialog | None = None
        #: v0.6 (Phase 1): embedded read-only remote gallery server, started
        #: on launch when ``remote_enabled`` and stopped in ``closeEvent``.
        #: The lambda keeps the service reading the live config across saves.
        self._remote_server: RemoteServer | None = None
        #: Live-event fan-out, created once and shared across server
        #: restarts so the RX→browser bridge always publishes to the
        #: hub the current server is draining.
        self._remote_hub = EventHub()
        self._remote_service = GalleryService(lambda: self._config)
        #: v0.6 (Phase 4): server-side compositor + in-memory staging store.
        #: Created here (not in RemoteServer) so the stage endpoint and the
        #: transmit path below share the same staged images.
        self._remote_compose = ComposeService(
            lambda: self._config,
            # v0.6.14 audit C-M4: %f / %b in remote-composed templates.
            frequency_getter=lambda: getattr(self, "_last_rig_freq_hz", None),
        )
        #: Throttle for the live RX preview push (monotonic seconds).
        self._remote_last_preview_t = 0.0
        #: v0.6 (Phase 3c): remote-TX control plane — the reference monitor
        #: for keying the rig from a browser.  Callbacks reference workers
        #: lazily (called at runtime, after they exist).  ``unkey`` is the
        #: thread-safe ``request_stop`` so the dead-man's-switch works even
        #: if the GUI loop stalls; ``transmit`` marshals onto the GUI thread
        #: via ``_remote_tx_request`` so the key-down is re-checked there.
        #: The RemoteServer's tick thread drives its dead-man's-switch.
        self._remote_control = ControlPlane(
            now=time.monotonic,
            transmit=lambda image_id, mode: self._remote_tx_request.emit(image_id, mode),
            unkey=self._remote_tx_unkey,
            enabled=lambda: self._config.remote_tx_enabled,
            # Remote TX is unattended: require a CAT rig that can be positively
            # keyed/unkeyed.  The no-op manual/VOX backend doesn't qualify —
            # the dead-man's-switch could only stop audio, not drop PTT.
            rig_ready=lambda: not isinstance(self._rig, ManualRig),
            # The plane owns remote TX authority, not the radio: without
            # this it granted a remote request while the local operator was
            # already transmitting.  The image queued behind the local one,
            # the local completion reset the plane to IDLE, and the worker
            # then keyed for the remote image with the plane reporting idle
            # — abort answering "busy", reclaim_local a no-op, and the
            # dead-man's-switch never armed.
            # v0.6.14 sweep: also busy for a TX dispatched but not yet
            # started (worker still idle, its queued slot not run) — read
            # via the thread-safe Event mirror, as this runs on the HTTP
            # thread.
            tx_busy=self._remote_tx_busy,
        )
        self._remote_tx_request.connect(
            self._on_remote_tx_request, Qt.ConnectionType.QueuedConnection
        )
        #: Persistent status-bar indicator, shown only while the remote
        #: server is running.  Rich-text so it doubles as a click-to-open
        #: link to the local gallery URL.
        self._remote_status_label = QLabel()
        self._remote_status_label.setTextFormat(Qt.TextFormat.RichText)
        self._remote_status_label.setOpenExternalLinks(True)
        self._remote_status_label.setVisible(False)
        self.statusBar().addPermanentWidget(self._remote_status_label)
        #: v0.5: detached image gallery window, lazily created on first
        #: Tools → Gallery… (Cmd/Ctrl+G).
        self._gallery_dialog: GalleryDialog | None = None
        #: Latest successful rig-poll frequency (Hz), or ``None`` when
        #: no rig is connected.  This is the QSO frequency snapshot: the
        #: poll is suspended during TX (OP-47), so at TX completion this
        #: still holds the pre-TX value — the frequency the contact
        #: actually happened on — and during RX it's ≤1 s old.  Reading
        #: a cache here instead of calling ``get_freq()`` at completion
        #: avoids a CAT read racing the poll thread on the serial port.
        self._last_rig_freq_hz: int | None = None
        #: In-flight capture dialog (window-modal, non-blocking) plus
        #: the context needed at save time: the decoded/transmitted PIL
        #: image (for deferred save-to-disk) and the original Mode (so
        #: a deferred save builds the same filename autosave would).
        #: ``None`` when no capture dialog is open; while one IS open,
        #: further completions are silently written as drafts instead
        #: of stacking dialogs.
        self._capture_context: tuple[LogQsoDialog, PILImage | None, object] | None = None
        #: Set at the top of ``closeEvent`` (audit #3): the shutdown
        #: drain can deliver one final queued ``image_complete``, and
        #: the capture flow must not run against a closing window /
        #: closed store.
        self._closing: bool = False
        #: True while auto-saves keep failing.  Only the first failure in a
        #: streak gets a modal dialog; see _autosave_image.
        self._autosave_failing: bool = False
        #: RX auto-resume after an involuntary device loss (2026-10 audit).
        #: Capture used to stop for good on a device loss, so a one-second
        #: USB glitch ended reception for the night on an unattended station.
        self._audio_recovery_active: bool = False
        self._audio_recovery_attempt: int = 0
        self._audio_recovery_reason: str = ""
        self._audio_recovery_timer = QTimer(self)
        self._audio_recovery_timer.setSingleShot(True)
        self._audio_recovery_timer.timeout.connect(self._attempt_audio_recovery)
        #: Set by ``closeEvent`` only once its teardown has actually run to
        #: completion.  Deliberately NOT ``_closing``: that one means "we are
        #: shutting down, stand down from new work" and is set by other code
        #: paths (and by tests) well before any teardown happens, so reusing
        #: it as the re-entry guard would skip teardown entirely and leave
        #: worker threads running into window destruction — a qFatal abort.
        self._teardown_complete: bool = False
        #: Set by ``close_without_prompts``: the app is quitting regardless.
        self._skip_close_prompts: bool = False
        #: Source file of the in-flight offline decode (audit #4): its
        #: mtime stamps the logbook draft instead of "now", and the
        #: draft gets no rig frequency.
        self._offline_decode_source: Path | None = None
        #: Rig whose teardown was deferred because a TX was still
        #: unwinding when the involuntary-disconnect handler ran
        #: (v0.4.0 audit high #1).  The TX worker's ``_unkey_with_retry``
        #: owns the backend until it reports idle; closing it (or
        #: killing rigctld) underneath the retry loop can leave the
        #: radio keyed.  Finished by ``_finish_deferred_rig_teardown``
        #: from the TX completion/abort handlers.
        self._deferred_rig_teardown: Rig | None = None
        #: v0.6.14 audit T-L3 / T-M1: transmissions dispatched to the TX
        #: worker whose ``transmission_finished`` hasn't arrived yet.  Rig
        #: controls lock when this goes above zero (at request time, not
        #: at ``transmission_started``) and unlock only when it returns to
        #: zero — i.e. when the worker is idle, unkey retries included.
        #: A property: every write also updates ``_tx_in_flight_evt``.
        self._tx_in_flight_evt = threading.Event()
        self._tx_requests_in_flight = 0
        #: Token for the 500 ms "let rigctld bind" delay after an auto-
        #: launch; a Cancel or a second Connect invalidates it (UI low).
        self._pending_rigctld_connect: object | None = None
        #: closeEvent's early emergency-unkey thread (T-L1), joined before
        #: the rig is finally closed.
        self._close_unkey_thread: threading.Thread | None = None

        # --- Menu bar ---
        self._build_menu_bar()

        # In-flight connect-thread state — cleared by _on_connect_thread_finished
        # and _abort_connect.  All five point at the same logical "current
        # connect attempt"; they are always set and cleared together.
        self._connect_cancel: threading.Event | None = None
        self._connect_thread: QThread | None = None
        self._connect_worker: _RigConnectWorker | None = None
        self._connect_timeout_timer: QTimer | None = None
        self._connect_relay: _RigConnectRelay | None = None
        #: v0.6.14 sweep: (thread, worker, relay) of superseded attempts
        #: whose thread is still blocked in open() — see
        #: ``_retire_connect_attempt``.
        self._retired_connects: list[tuple[QThread, object, object]] = []
        #: v0.6.14 sweep: a connect that succeeded while a TX was in
        #: flight, adopted once the TX worker is idle — see
        #: ``_defer_success_during_tx``.
        self._deferred_connect_success: (
            tuple[Rig, Callable[[Rig], None]] | None
        ) = None

        # In-flight offline encode/decode workers.  Stored as instance
        # attributes (not locals) for the same reason as _connect_worker:
        # PySide6 signal connections only hold a weak ref to the receiver,
        # so a local-variable worker is garbage-collected the moment the
        # slot returns — before QMetaObject.invokeMethod can dispatch the
        # queued call.  The result is a silent failure: status bar shows
        # "Encoding…" then nothing.  See v0.3.10 changelog.
        self._offline_encode_thread: QThread | None = None
        self._offline_encode_worker: OfflineEncodeWorker | None = None
        self._offline_decode_thread: QThread | None = None
        self._offline_decode_worker: OfflineDecodeWorker | None = None

        # --- Radio panel (toolbar strip above TX/RX) ---
        self._radio_panel = RadioPanel(self)
        self._radio_panel.set_callsign(self._config.callsign)
        self._radio_panel.connect_requested.connect(self._on_rig_connect)
        self._radio_panel.disconnect_requested.connect(self._on_rig_disconnect)
        self._radio_panel.cancel_requested.connect(self._on_connect_cancel)
        # Band-plan tune: relay from GUI thread → rig-poll thread via queued
        # connection so the CAT write runs on the same thread as poll(), which
        # prevents them from racing on a shared serial port or WebSocket.
        self._radio_panel.tune_requested.connect(self._on_tune_requested)

        # Run v0.2 → v0.3 template migration once at startup.  Safe to call
        # every launch — it returns immediately if templates are already
        # present (already_populated).  Runs before TxPanel so the gallery
        # has templates to load on first launch.
        try:
            run_migration()
        except Exception as exc:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).warning("Template migration failed: %s", exc)

        # Push callsign and full config to TX panel so the gallery can render
        # token-resolved thumbnails on startup.
        self._tx_panel = TxPanel(
            default_mode=self._config.default_tx_mode,
            app_config=self._config,
            parent=self,
        )
        self._tx_panel.set_callsign(self._config.callsign)
        # v0.6.14 audit C-M4: the rig-poll cache feeds %f / %b at render.
        self._tx_panel.set_frequency_getter(
            lambda: getattr(self, "_last_rig_freq_hz", None)
        )

        # --- Panels inside a horizontal splitter ---
        self._rx_panel = RxPanel(self)
        # Always-on audio strip (vertical TX/RX gain sliders + RX level
        # meter) glued to the right edge of the RX panel — a fixed-width
        # sibling inside a wrapper, so it never becomes its own splitter
        # pane the user has to size.
        self._level_strip = AudioLevelStrip(self)
        rx_container = QWidget(self)
        rx_hbox = QHBoxLayout(rx_container)
        rx_hbox.setContentsMargins(0, 0, 0, 0)
        rx_hbox.setSpacing(0)
        rx_hbox.addWidget(self._rx_panel, stretch=1)
        rx_hbox.addWidget(self._level_strip)
        # Seed the strip from the persisted config (same values the
        # Settings dialog shows).  set_tx_overdrive first so the TX
        # slider ceiling is right before set_tx_gain clamps into it.
        self._level_strip.set_tx_overdrive(self._config.tx_output_overdrive)
        self._level_strip.set_tx_gain(self._config.audio_output_gain)
        self._level_strip.set_rx_gain(self._config.audio_input_gain)
        # Debounced disk write for the strip's gain sliders: the live value
        # reaches the worker on every tick, but the TOML file is only
        # rewritten once the slider has been still for ~400 ms.
        self._gain_persist_timer = QTimer(self)
        self._gain_persist_timer.setSingleShot(True)
        self._gain_persist_timer.setInterval(400)
        self._gain_persist_timer.timeout.connect(self._persist_audio_gain)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.addWidget(self._tx_panel)
        splitter.addWidget(rx_container)
        # v0.3.5: bias the initial split toward the TX panel so its
        # template gallery shows 4 cards in a row out of the box —
        # 4 × 140 px thumbnails + 3 × 8 px gutters + flow / panel
        # margins ≈ 632 px, so 640 gives a small buffer.  Stretch
        # factors stay equal so subsequent window resizes grow both
        # panels symmetrically.
        splitter.setSizes([640, 540])
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)

        # Stack radio panel + splitter into the central widget.
        central = QWidget(self)
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        # Hidden until the update checker finds a newer release.
        self._update_banner = UpdateBanner(central)
        self._update_banner.dismissed.connect(self._on_update_banner_dismissed)
        # Status-bar fallback: shown whenever the banner is not, so the
        # notice never disappears completely.  Built lazily on first update.
        self._update_link: QLabel | None = None
        central_layout.addWidget(self._update_banner)
        central_layout.addWidget(self._radio_panel)
        central_layout.addWidget(splitter, stretch=1)
        self.setCentralWidget(central)

        # --- TX worker on its own thread ---
        self._tx_thread = QThread(self)
        self._tx_thread.setObjectName("sstv-app-tx-worker")
        self._tx_worker = TxWorker(
            rig=self._rig,
            output_device=output_device,
            sample_rate=self._config.sample_rate,
            ptt_delay_s=self._config.ptt_delay_s,
        )
        # v0.1.33: seed worker state from the persisted config BEFORE
        # moveToThread so the workers are born in the state the user
        # left them in.  Prior to this, ``_apply_config`` only ran on
        # Settings dialog save, so the first launch after a fresh edit
        # ignored every field that doesn't have a constructor kwarg
        # (output gain, CW ID, TX banner, etc).  User-reported as "the
        # app does not respect previously set mic gain levels."
        # Direct setter calls while the worker is still on the GUI
        # thread avoid the queued-signal-during-teardown segfault that
        # emitting via ``_apply_config`` from ``__init__`` produced.
        self._tx_worker.set_output_gain(self._config.audio_output_gain)
        self._tx_worker.set_cw_id(
            self._config.cw_id_enabled,
            self._config.callsign,
            self._config.cw_id_wpm,
            self._config.cw_id_tone_hz,
        )
        self._tx_worker.set_tx_banner(
            self._config.tx_banner_enabled,
            self._config.callsign,
            self._config.tx_banner_bg_color,
            self._config.tx_banner_text_color,
            self._config.tx_banner_size,
        )
        # L-2: two-tone test frequencies from Settings (defaults 700/1900 Hz).
        self._tx_worker.set_test_tone_freqs(
            self._config.test_tone_freq_lo,
            self._config.test_tone_freq_hi,
        )
        # v0.6.14 audit T-M5: re-resolve the configured device by name at
        # every TX start (not for an explicitly injected device).
        if not explicit_output_device:
            self._tx_worker.set_output_device_name(
                self._config.audio_output_device,
                host_api=self._config.audio_output_host_api or None,
            )
        self._tx_worker.moveToThread(self._tx_thread)
        # Standard Qt cleanup pattern: when the thread finishes, schedule
        # the worker for deletion. Without this the worker is left as an
        # orphaned QObject on a dead thread, and Qt's queued-connection
        # machinery hits "current thread's event dispatcher has already
        # been destroyed" warnings during app shutdown.
        self._tx_thread.finished.connect(self._tx_worker.deleteLater)
        self._tx_thread.start()

        # --- RX audio worker on its own thread ---
        self._audio_thread = QThread(self)
        self._audio_thread.setObjectName("sstv-app-rx-audio")
        self._audio_worker = InputStreamWorker()
        self._audio_worker.moveToThread(self._audio_thread)
        self._audio_thread.finished.connect(self._audio_worker.deleteLater)
        self._audio_thread.start()

        # --- RX decode worker on its own thread ---
        self._rx_thread = QThread(self)
        self._rx_thread.setObjectName("sstv-app-rx-decode")
        self._rx_worker = RxWorker(
            sample_rate=self._config.sample_rate,
            weak_signal=self._config.rx_weak_signal_mode,
            watchdog_timeout_s=self._config.rx_watchdog_timeout_s,
            final_slant_correction=self._config.apply_final_slant_correction,
            incremental_decode=self._config.incremental_decode,
        )
        # v0.1.33: seed RX input gain from config BEFORE moveToThread
        # (see matching TX block above for the full rationale).  This is
        # the direct user-reported symptom — "the app does not respect
        # previously set mic gain levels" — because audio_input_gain
        # wasn't a RxWorker constructor kwarg and the only code path
        # that pushed it to the worker was ``_apply_config``, which
        # only fired when the user re-opened Settings.
        self._rx_worker.set_input_gain(self._config.audio_input_gain)
        # v0.6.14 audit UI-M2: what the RxWorker was last told, so
        # _apply_config only sends (and the worker only rebuilds its
        # decoder for) values that actually changed.  _rx_decoder_rate is
        # also the rate the capture stream runs at, which the waterfall
        # needs for its frequency axis.
        self._rx_applied_weak_signal: bool = self._config.rx_weak_signal_mode
        self._rx_applied_incremental: bool = self._config.incremental_decode
        self._rx_decoder_rate: int = self._config.sample_rate
        self._rx_worker.moveToThread(self._rx_thread)
        self._rx_thread.finished.connect(self._rx_worker.deleteLater)
        self._rx_thread.start()

        # --- Wire TX signals ---
        # panel → flag-setter on GUI thread, then dispatch via queued signal
        self._tx_panel.transmit_requested.connect(self._on_transmit_requested)
        self._tx_panel.stop_requested.connect(self._on_stop_requested)
        # v0.3.13: removed the ``template_composited → set_v3_template_active``
        # wire.  The banner stamp no longer cares whether a v0.3 template is
        # active — if it's enabled in Settings, it always stamps.  The
        # ``template_composited`` signal still fires on selection change in
        # case future code wants to listen, it's just no longer plumbed to
        # the worker's banner gating.
        # v0.3.10: Export to Audio button → offline encode worker.
        self._tx_panel.export_to_audio_requested.connect(
            self._on_export_to_audio_requested
        )
        # v0.4: [Logbook…] button on the QSO bar — same destination as
        # Tools → Logbook… (Cmd/Ctrl+L).
        self._tx_panel.logbook_requested.connect(self._open_logbook)
        # v0.6.7: [External Log] button — UDP-only QSO broadcast, does not touch
        # the local logbook database.
        self._tx_panel.udp_log_requested.connect(self._on_udp_log_requested)
        self._radio_panel.test_tone_requested.connect(self._on_test_tone_requested)
        # Private dispatch signals → worker slots (QueuedConnection across thread)
        self._request_transmit.connect(self._tx_worker.transmit)
        self._request_test_tone.connect(self._tx_worker.transmit_test_tone)
        self._request_rx_gate.connect(self._rx_worker.set_tx_active)
        self._tx_worker.transmission_started.connect(self._on_tx_started)
        self._tx_worker.transmission_progress.connect(self._tx_panel.show_tx_progress)
        self._tx_worker.transmission_progress.connect(self._on_tx_progress)
        self._tx_worker.transmission_complete.connect(self._on_tx_complete)
        self._tx_worker.transmission_aborted.connect(self._on_tx_aborted)
        # v0.6 (Phase 3c): whenever a transmission ends, return the remote
        # control plane to idle (a no-op unless a remote TX was in flight).
        # v0.6.14 audit UI-M7: on the one terminal signal, so a remote TX
        # that fails before keying (only ``error``) can't leave the plane
        # stuck TRANSMITTING.
        self._tx_worker.transmission_finished.connect(self._on_tx_finished)
        # v0.2.8: stash the composited TX image (banner already applied) so
        # ``_on_tx_complete`` can auto-save it when ``autosave_tx`` is on.
        self._tx_worker.tx_image_prepared.connect(self._on_tx_image_prepared)
        self._tx_worker.watchdog_fired.connect(self._on_watchdog_fired)
        self._tx_worker.error.connect(self._on_tx_error)
        self._tx_worker.error_occurred.connect(self._handle_worker_error)
        self._tx_worker.rig_disconnected.connect(self._on_radio_disconnected)
        self._tx_worker.rig_not_transmitting.connect(self._on_rig_not_transmitting)

        # --- Wire RX signals ---
        # Private start/stop dispatch signals → audio worker slots.
        # Cross-thread, so Qt auto-promotes these to QueuedConnection
        # and the PortAudio open runs on the audio worker thread.
        self._request_start_capture.connect(self._audio_worker.start)
        self._request_stop_capture.connect(self._audio_worker.stop)
        self._request_rx_reset.connect(self._rx_worker.reset)
        # Queued with this window as receiver so it runs on the GUI thread:
        # reset_done is emitted from the RX decode thread.
        self._rx_worker.reset_done.connect(
            self._start_capture_after_reset, Qt.ConnectionType.QueuedConnection
        )
        self._request_rx_shutdown.connect(self._rx_worker.shutdown)
        # Settings dispatchers — connect BEFORE _apply_config is ever called.
        # Because rx_worker lives on rx_thread, Qt auto-promotes these to
        # QueuedConnection, so the decoder rebuilds happen on the worker thread.
        self._rx_weak_signal_changed.connect(self._rx_worker.set_weak_signal)
        self._rx_watchdog_timeout_changed.connect(self._rx_worker.set_watchdog_timeout)
        self._rx_incremental_decode_changed.connect(self._rx_worker.set_incremental_decode)
        self._rx_sample_rate_changed.connect(self._rx_worker.set_sample_rate)
        # OP-09: previously-direct calls now flow through queued signals too.
        self._rx_final_slant_correction_changed.connect(
            self._rx_worker.set_final_slant_correction
        )
        self._tx_sample_rate_changed.connect(self._tx_worker.set_sample_rate)

        # Panel -> window (we translate capture_requested into the
        # dispatch signals above, because ``start`` needs the device
        # argument the panel doesn't know about).
        self._rx_panel.capture_requested.connect(self._on_capture_requested)
        self._rx_panel.clear_requested.connect(self._on_rx_clear)
        self._rx_panel.image_saved.connect(self._on_rx_image_saved)
        self._rx_panel.rx_image_selected.connect(self._tx_panel.set_rx_image)
        # v0.3.10: Decode Audio button → offline decode worker.
        self._rx_panel.decode_audio_file_requested.connect(
            self._on_decode_audio_file_requested
        )
        # Audio strip: live gain pushes to the workers on every tick, and
        # a debounced persist to disk once the slider settles.  The worker
        # gain setters are the same ones _apply_config calls directly.
        self._level_strip.tx_gain_changed.connect(
            lambda g: self._tx_worker.set_output_gain(g)
        )
        self._level_strip.rx_gain_changed.connect(
            lambda g: self._rx_worker.set_input_gain(g)
        )
        self._level_strip.tx_gain_committed.connect(self._on_tx_gain_committed)
        self._level_strip.rx_gain_committed.connect(self._on_rx_gain_committed)

        # v0.4: gallery right-click → Log QSO… — deliberate logging for
        # monitoring stations (most decodes on a calling frequency are
        # other people's exchanges; this logs only the one that's yours).
        self._rx_panel.log_qso_requested.connect(self._on_gallery_log_qso)

        # Audio worker -> RX worker (chunks flow across the thread
        # boundary via queued connection; Qt handles the marshalling).
        self._audio_worker.chunk_ready.connect(self._rx_worker.feed_chunk)
        # Tail flush: when audio stops, force whatever's left in the
        # scratch buffer through the decoder so the last sub-second of
        # an in-flight image isn't discarded.
        self._audio_worker.stopped.connect(self._rx_worker.flush)
        # Audio -> UI.
        self._audio_worker.started.connect(self._on_rx_started)
        self._audio_worker.stopped.connect(self._on_rx_stopped)
        self._audio_worker.error.connect(self._on_rx_audio_error)
        self._audio_worker.stream_error.connect(self._on_audio_device_lost)

        # RX worker -> UI.
        self._rx_worker.image_started.connect(self._rx_panel.show_image_started)
        self._rx_worker.image_progress.connect(self._rx_panel.show_image_progress)
        self._rx_worker.rx_audio_ready.connect(self._on_rx_audio_ready)
        self._rx_worker.image_complete.connect(self._rx_panel.show_image_complete)
        self._rx_worker.image_complete.connect(self._on_rx_image_complete)
        self._rx_worker.status_update.connect(self._on_rx_status_update)
        self._rx_worker.error.connect(self._on_rx_error)
        self._rx_worker.error_occurred.connect(self._handle_worker_error)
        # v0.6 (Phase 2): mirror live RX to connected remote viewers. These
        # publish to the event hub (a no-op when no browser is connected),
        # so they add nothing to the decode path.  ``image_complete`` is
        # handled inside ``_on_rx_image_complete`` after auto-save.
        self._rx_worker.image_started.connect(self._remote_on_rx_started)
        self._rx_worker.image_progress.connect(self._remote_on_rx_progress)

        # --- Wire waterfall signals ---
        # Both workers emit audio chunks that the waterfall window consumes.
        # The window is created lazily on first show; we connect the signals
        # unconditionally so they can be routed when the window exists.
        self._rx_worker.waterfall_chunk.connect(self._on_rx_waterfall_chunk)
        self._tx_worker.tx_audio_chunk.connect(self._on_tx_waterfall_chunk)

        # Show waterfall on startup if it was open when the user last quit.
        if self._config.show_waterfall:
            QTimer.singleShot(0, lambda: self._on_toggle_waterfall(True))

        # --- Rig poll: lightweight 1 Hz timer on GUI thread dispatches to
        #     _RigPollWorker on its own thread so blocking serial/socket calls
        #     never stall the event loop. ---
        self._rig_poll_timer = QTimer(self)
        self._rig_poll_timer.setInterval(1000)

        self._rig_poll_thread = QThread(self)
        self._rig_poll_thread.setObjectName("sstv-app-rig-poll")
        self._rig_poll_worker = _RigPollWorker()
        self._rig_poll_worker.moveToThread(self._rig_poll_thread)
        self._rig_poll_thread.finished.connect(self._rig_poll_worker.deleteLater)
        self._rig_poll_thread.start()

        # Queued connection: timeout fires on GUI thread → slot runs on poll thread.
        self._rig_poll_timer.timeout.connect(self._on_rig_poll_tick)
        self._request_rig_poll.connect(self._rig_poll_worker.poll)
        self._rig_poll_worker.poll_result.connect(self._on_poll_result)
        self._rig_poll_worker.poll_error.connect(self._on_poll_error)
        self._rig_poll_worker.radio_disconnected.connect(self._on_radio_disconnected)
        self._rig_poll_worker.tune_failed.connect(self._on_tune_failed)
        # Band-plan tune relay: GUI thread emits _request_tune → rig-poll thread
        # executes tune().  Cross-thread → auto QueuedConnection.
        self._request_tune.connect(self._rig_poll_worker.tune)

        # --- Update checker on its own thread (one-shot HTTP GET at startup) ---
        self._update_thread = QThread(self)
        self._update_thread.setObjectName("sstv-app-update-checker")
        self._update_worker = UpdateCheckerWorker()
        self._update_worker.moveToThread(self._update_thread)
        self._update_thread.finished.connect(self._update_worker.deleteLater)
        self._update_thread.start()
        self._request_update_check.connect(self._update_worker.check)
        self._update_worker.update_available.connect(self._on_update_available)

        # --- Keyboard shortcuts ---
        # L (v0.3 audit): Ctrl+S/Cmd+S now lives on the File → Save
        # Received Image… menu action (see _build_menu_bar) so it's
        # discoverable; a duplicate QShortcut here would make the key
        # ambiguous and Qt would fire neither.

        # v0.1.33: the TX/RX panel-level defaults (sample-rate label,
        # default TX mode) were previously only applied through
        # ``_apply_config`` on Settings save.  Seeding them directly
        # here so the first launch already reflects the persisted
        # config without emitting queued cross-thread signals from
        # __init__ (which caused a teardown-race segfault in tests).
        self._tx_panel.set_sample_rate(self._config.sample_rate)
        self._tx_panel.set_default_mode(self._config.default_tx_mode)

        # M2 (v0.3 audit): a corrupt config used to reset every setting
        # (callsign, devices, rig setup) with only a log-file trace.
        # ``load_config`` now banishes the corpse to a ``.corrupt``
        # sibling; tell the user where it went so a hand-edit typo is
        # recoverable.  Deferred so the window paints first.
        # v0.6.14 audit C-H2: ``app.main`` loads the config once and passes
        # both the config and the backup path in; a second load here found
        # no file (already moved to ``.corrupt``) and the warning never showed.
        corrupt_backup = (
            last_corrupt_backup() if loaded_config_from_disk
            else config_corrupt_backup
        )
        if corrupt_backup is not None:
            QTimer.singleShot(
                0,
                lambda: QMessageBox.warning(
                    self,
                    "Settings could not be read",
                    "Your settings file was corrupt and has been reset to "
                    f"defaults.\n\nThe old file was saved to:\n{corrupt_backup}"
                    "\n\nIf you recently hand-edited it, fix the syntax "
                    "error there and copy it back. Otherwise, re-enter "
                    "your callsign and devices in Settings.",
                ),
            )

        # A settings file that exists but couldn't be opened (permissions, a
        # network home that wasn't mounted yet).  Say so before the user
        # re-enters everything; ``save_config`` keeps the original.
        if config_unreadable is not None:
            QTimer.singleShot(
                0,
                lambda: QMessageBox.warning(
                    self,
                    "Settings could not be read",
                    "Your settings file could not be opened, so Open-SSTV is "
                    f"using defaults for now:\n{config_unreadable}\n\n"
                    "To get your settings back, close Open-SSTV, make the "
                    "file readable and start it again.\n\n"
                    "If you change any settings now, the old file is kept "
                    "next to the new one with “.unreadable” in its name.",
                ),
            )

        # OP-18: surface saved-but-missing audio devices so the user
        # knows their previously-selected device fell back to system
        # default rather than silently using the wrong one.
        if self._missing_devices:
            self.statusBar().showMessage(
                f"Saved audio device(s) not found: {', '.join(self._missing_devices)}"
                " — using system default. Open Settings → Audio to reselect.",
                10000,
            )
        else:
            self.statusBar().showMessage("Ready")

        # v0.2.7: fresh install → prompt for callsign.  Deferred via
        # ``QTimer.singleShot(0, …)`` so the main window paints first
        # and the dialog layers on top.  ``load_config`` grandfathers
        # pre-v0.2.7 users by injecting ``first_launch_seen = True``
        # whenever a TOML file exists without the key, so upgraders
        # never see this dialog.
        if not self._config.first_launch_seen:
            QTimer.singleShot(0, self._show_first_launch_dialog)
        elif self._config.check_for_updates:
            # Fresh installs trigger the check from _show_first_launch_dialog
            # after the user dismisses the welcome dialog.
            QTimer.singleShot(2000, self._trigger_update_check)

        # v0.6 (Phase 1): bring up the read-only remote gallery server if
        # the operator opted in via TOML.  Never blocks launch.
        self._apply_remote_server()

    # === Remote gallery server (Phase 1) ===

    def _apply_remote_server(self) -> None:
        """Start / stop the embedded remote server to match the live config.

        Called at startup and again after every settings apply so toggling
        ``remote_enabled`` (or changing host/port/token) takes effect
        without a relaunch.  A bind failure (port in use, permission) is
        logged and surfaced to the status bar but never blocks the app —
        the desktop side keeps working with or without the server.
        """
        cfg = self._config
        want = bool(cfg.remote_enabled)
        running = self._remote_server is not None

        # Stop first if disabled, or if a running server's binding params
        # changed (simplest correct behaviour: stop-and-recreate).  The
        # configured token "" means "mint a random one", which never
        # equals the server's resolved token — so an unchanged blank token
        # must not count as a change, or the server would restart on every
        # settings save and churn the URL.
        srv = self._remote_server
        # v0.6.14 audit S-M2: a too-short configured token is ignored by the
        # server (it mints a random one), so treat it like blank here too —
        # otherwise it never matches and every settings save restarts.
        usable_token = cfg.remote_token if token_is_strong(cfg.remote_token) else ""
        token_changed = bool(usable_token) and srv is not None and srv.token != usable_token
        if running and srv is not None and (
            not want
            or srv.host != cfg.remote_host
            or srv.port != cfg.remote_port
            or srv.extra_hosts != normalise_hosts(cfg.remote_extra_hosts)
            or token_changed
        ):
            self._stop_remote_server()
            running = False

        if not want or running:
            return

        try:
            self._remote_server = RemoteServer(
                self._remote_service,
                host=cfg.remote_host,
                port=cfg.remote_port,
                token=cfg.remote_token,
                extra_hosts=cfg.remote_extra_hosts,
                hub=self._remote_hub,
                control=self._remote_control,
                compose=self._remote_compose,
            )
            self._remote_server.start()
        except OSError as exc:
            self._remote_server = None
            _log.warning("remote gallery server could not start: %s", exc)
            self.statusBar().showMessage(
                f"Remote gallery server failed to start on "
                f"{cfg.remote_host}:{cfg.remote_port} — {exc}",
                10000,
            )
            return
        # Log the bind only — the URL carries the token, and logs get
        # bundled into diagnostics exports.  The token-bearing URL still
        # goes to the (ephemeral, on-screen) status bar and indicator.
        _log.info("remote gallery server started on %s:%d", cfg.remote_host, cfg.remote_port)
        if self._remote_server.token_rejected:
            # S-M2: don't silently break an existing install's short token —
            # say why the link changed and where to fix it.
            self.statusBar().showMessage(
                f"Remote access token must be at least {MIN_TOKEN_LEN} plain-ASCII "
                "characters, so a random one is in use this session — open "
                f"Settings → Remote to set or regenerate it.  Link: {self._remote_server.url}",
                30000,
            )
        else:
            self.statusBar().showMessage(
                f"Remote gallery server running — open {self._remote_server.url}", 10000
            )
        self._show_remote_indicator(self._remote_server.url)

    def _show_remote_indicator(self, url: str) -> None:
        """Light the persistent status-bar indicator for a running server.

        The click-through link uses a loopback host so it always opens on
        this machine even when the server is bound to the LAN (0.0.0.0),
        while the tooltip shows the real bind URL for phones on the network.
        """
        import html  # noqa: PLC0415

        local = url.replace("0.0.0.0", "127.0.0.1")
        # v0.6.14 audit (Info): the URL embeds the operator-typed token —
        # escape it before it lands in a rich-text href.
        self._remote_status_label.setText(
            f'<a href="{html.escape(local, quote=True)}" '
            'style="color:#2fa36b; text-decoration:none">'
            "\N{LARGE GREEN CIRCLE} Remote on</a>"
        )
        self._remote_status_label.setToolTip(
            f"Remote gallery server is running.\n{url}\nClick to open in a browser."
        )
        self._remote_status_label.setVisible(True)

    def _stop_remote_server(self) -> None:
        """Stop the remote server if running (safe to call unconditionally)."""
        # Reclaim first: stopping the server also stops the tick thread that
        # drives the dead-man's-switch, so any in-flight remote TX must be
        # unkeyed and the lease dropped here rather than outliving its
        # watchdog across a stop/restart.
        self._remote_control.reclaim_local()
        # Always drop the indicator, even if there's no server object left
        # (e.g. a failed start already cleared it).
        self._remote_status_label.setVisible(False)
        if self._remote_server is None:
            return
        try:
            self._remote_server.stop()
        except Exception as exc:  # noqa: BLE001 — teardown must not raise
            _log.warning("remote gallery server stop failed: %s", exc)
        finally:
            self._remote_server = None

    # --- RX → remote live bridge (Phase 2) ---
    # These run on the GUI thread (queued signal delivery) and only take
    # short-lived locks / enqueue onto the event hub, so they never touch
    # or block the decode path.  The PNG encode is deferred to the request
    # thread in GalleryService.live_frame — never done here on the GUI.

    @Slot(object, int)
    def _remote_on_rx_started(self, mode: object, vis_code: int) -> None:
        self._remote_last_preview_t = 0.0  # force the first progress frame out
        self._remote_hub.publish({"type": "rx.started", "mode": str(mode)})

    @Slot(object, object, int, int, int)
    def _remote_on_rx_progress(
        self, image: object, mode: object, vis_code: int, lines: int, total: int
    ) -> None:
        # Throttle: the preview repaints a few times a second, not per line.
        now = time.monotonic()
        if now - self._remote_last_preview_t < 0.3:
            return
        self._remote_last_preview_t = now
        # Hand the service a private copy — the decoder keeps mutating the
        # original frame, and encoding happens later on the request thread.
        try:
            self._remote_service.set_live_image(image.copy())  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 — a bad frame must not break RX
            _log.debug("remote live-image copy failed: %s", exc)
        pct = int(lines / total * 100) if total else 0
        self._remote_hub.publish(
            {"type": "rx.progress", "mode": str(mode), "lines": lines,
             "total": total, "pct": pct}
        )

    # --- remote TX control bridge (Phase 3c) ---

    def _remote_tx_unkey(self, reason: str) -> None:
        """ControlPlane ``unkey`` callback — drop PTT and stop the rig.

        Ordering matters for safety.  We command PTT **off directly first**
        via ``emergency_unkey`` and only then ask the audio worker to stop.

        Why not rely on ``request_stop`` alone?  ``request_stop`` sets the
        stop flag and aborts PortAudio, then trusts the TX worker thread to
        unwind out of ``play_blocking`` and drop PTT in its ``finally``.  If
        that worker is wedged in a blocking ``stream.write()`` that the
        cross-thread ``abort()`` fails to interrupt (observed on a real USB
        CODEC), the ``finally`` never runs and the rig stays keyed until app
        close — the worst failure this app has.  The wedged worker holds no
        rig lock, so ``emergency_unkey`` can command the CAT backend
        directly, under its own lock, from this thread and unkey the
        transmitter within one tick regardless of the audio thread's state.

        Both calls are thread-safe and independent of the GUI event loop, so
        the dead-man's-switch fires even if the UI or the worker has stalled.
        ``request_stop`` still runs so the audio actually stops in the common
        (non-wedged) case; a redundant second ``set_ptt(False)`` from the
        worker's own unwind is harmless (idempotent).
        """
        _log.warning("remote TX unkey (%s) — dropping PTT + stopping TX", reason)
        self._tx_worker.emergency_unkey()  # PTT off NOW, independent of audio
        self._tx_worker.request_stop()     # then stop the audio (best-effort)

    @Slot(str, str)
    def _on_remote_tx_request(self, image_id: str, mode: str) -> None:
        """ControlPlane ``transmit`` landing on the GUI thread → key the rig.

        Re-checks the control-plane state here: if an abort or the dead-
        man's-switch moved it out of TRANSMITTING between confirm and now,
        we must NOT key.  Then resolve the id → gallery image and dispatch
        through the very same ``_request_transmit`` the local Send uses.
        """
        from PIL import Image  # noqa: PLC0415

        if self._remote_control.status().get("state") != "transmitting":
            return  # superseded by an abort / dead-man's-switch — don't key
        try:
            mode_enum = Mode(mode)
        except ValueError:
            _log.warning("remote TX: rejected unknown mode %r", mode)
            self._remote_tx_abandon()
            return
        if self._remote_compose.is_staged_id(image_id):
            # A browser-composed image, held in memory (no gallery/disk).
            img = self._remote_compose.staged_image(image_id)
            if img is None:
                _log.warning("remote TX: staged image %s expired", image_id)
                self._remote_tx_abandon()
                return
            what = "composed image"
        else:
            path = self._remote_service.image_path(image_id)
            if path is None:
                _log.warning("remote TX: image id %s no longer resolvable", image_id)
                self._remote_tx_abandon()
                return
            try:
                img = Image.open(path)
                img.load()
                img = upright(img)
            except Exception as exc:  # noqa: BLE001 — bad file must not key the rig
                _log.warning("remote TX: cannot load %s: %s", path, exc)
                self._remote_tx_abandon()
                return
            what = path.name
        # RE-CHECK the state a SECOND time, immediately before keying — the
        # image load above is the widest window in which an abort / reclaim
        # could have landed (workers.py clears its stop flag at TX entry, so
        # a request_stop that fired during the load would otherwise be lost).
        # Checking here shrinks that window to the microseconds between this
        # line and the emit.  (The residual — an abort in that microsecond
        # gap before the worker keys PTT — is bounded to a single image and
        # requires machine-precision timing; the dead-man's-switch cannot
        # hit it because confirm() just refreshed the heartbeat clock.)
        if self._remote_control.status().get("state") != "transmitting":
            return
        _log.info("remote TX: transmitting %s in %s", what, mode)
        self._last_tx_was_test_tone = False
        self._last_tx_was_remote = True
        self._begin_tx_request()
        self._request_transmit.emit(img, mode_enum)

    def _remote_tx_abandon(self) -> None:
        """A remote transmit couldn't proceed (bad image/mode) — return the
        control plane to idle and tell viewers, without keying anything."""
        self._remote_control.on_tx_finished()
        self._remote_hub.publish({"type": "tx.state", **self._remote_control.status()})

    @Slot()
    def _remote_tx_ended(self) -> None:
        """A transmission ended → return the control plane to idle.

        Only for a transmission the plane actually started.  This slot is
        connected to transmission_complete/aborted, which fire for *every*
        transmission, so an unguarded on_tx_finished() let a local TX
        finishing reset the plane out of TRANSMITTING — leaving a remote
        transmit that was still queued to key the rig with the plane
        reporting idle.  Normal completion does not unkey (the worker
        already stopped).
        """
        if not self._last_tx_was_remote:
            return
        self._last_tx_was_remote = False
        self._remote_control.on_tx_finished()

    # === Menu bar ===

    def _build_menu_bar(self) -> None:
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")

        settings_action = QAction("&Settings…", self)
        # NoRole prevents macOS from moving this into the app menu and
        # leaving File empty (which hides the entire menu).
        settings_action.setMenuRole(QAction.MenuRole.NoRole)
        settings_action.triggered.connect(self._open_settings)
        file_menu.addAction(settings_action)
        # Keep a reference so TX start/stop can enable/disable it.
        self._settings_action = settings_action

        file_menu.addSeparator()

        # L (v0.3 audit): the Ctrl+S/Cmd+S save-RX-image shortcut existed
        # since v0.1 but appeared nowhere in the UI — a menu item is the
        # discovery path (and shows the platform shortcut next to it).
        save_image_action = QAction("&Save Received Image…", self)
        save_image_action.setMenuRole(QAction.MenuRole.NoRole)
        save_image_action.setShortcut(QKeySequence.StandardKey.Save)
        save_image_action.triggered.connect(self._on_save_shortcut)
        file_menu.addAction(save_image_action)

        file_menu.addSeparator()

        # Offline encode / decode were briefly menu items in v0.3.9 but
        # moved to in-panel buttons in v0.3.10 ("Export to Audio" on the
        # TX panel, "Decode Audio" on the RX panel) — single discovery
        # path, and the encode side picks up the live TX-panel composite
        # (template + photo + QSO state) so the WAV matches what would
        # have been transmitted.

        quit_action = QAction("&Quit", self)
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        # v0.4: detached logbook window, per established ham-app
        # convention (MMSSTV / fldigi / WSJT-X all use one).
        tools_menu = mb.addMenu("&Tools")
        logbook_action = QAction("&Logbook…", self)
        # NoRole for the same macOS reason as Settings above.
        logbook_action.setMenuRole(QAction.MenuRole.NoRole)
        logbook_action.setShortcut(QKeySequence("Ctrl+L"))  # Cmd+L on macOS
        logbook_action.triggered.connect(self._open_logbook)
        tools_menu.addAction(logbook_action)
        self._logbook_action = logbook_action

        # v0.5: detached image gallery, paired with the logbook window.
        gallery_action = QAction("&Gallery…", self)
        gallery_action.setMenuRole(QAction.MenuRole.NoRole)
        gallery_action.setShortcut(QKeySequence("Ctrl+G"))  # Cmd+G on macOS
        gallery_action.triggered.connect(self._open_gallery)
        tools_menu.addAction(gallery_action)
        self._gallery_action = gallery_action

        view_menu = mb.addMenu("&View")
        waterfall_action = QAction("&Waterfall", self)
        waterfall_action.setCheckable(True)
        waterfall_action.setChecked(self._config.show_waterfall)
        waterfall_action.triggered.connect(self._on_toggle_waterfall)
        view_menu.addAction(waterfall_action)
        self._waterfall_action = waterfall_action

        help_menu = mb.addMenu("&Help")
        about_action = QAction("&About Open-SSTV", self)
        about_action.setMenuRole(QAction.MenuRole.NoRole)
        about_action.triggered.connect(self._show_about)
        help_menu.addAction(about_action)

    @Slot()
    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            "About Open-SSTV",
            f"<h3>Open-SSTV v{__version__}</h3>"
            "<p>Open-source SSTV transceiver for amateur radio.</p>"
            "<p>22 modes: Robot 36, Martin M1/M2/M3/M4, Scottie S1/S2/S3/S4/DX, "
            "PD-50/90/120/160/180/240/290, Wraase SC2-120/SC2-180, Pasokon P3/P5/P7.</p>"
            "<p>Created by Kevin &mdash; W0AEZ</p>"
            '<p><a href="https://bucknova.github.io/Open-SSTV/">'
            "bucknova.github.io/Open-SSTV</a> &middot; "
            '<a href="https://github.com/bucknova/Open-SSTV">'
            "github.com/bucknova/Open-SSTV</a></p>"
            "<p>GPL-3.0-or-later</p>",
        )

    # === Logbook (v0.4) ===

    @Slot()
    def _open_logbook(self) -> None:
        """Tools → Logbook… (Cmd/Ctrl+L): show the detached logbook window."""
        try:
            _ = self._logbook_coordinator.store  # force lazy open
        except Exception as exc:  # noqa: BLE001 — SchemaTooNew, locked file, …
            QMessageBox.warning(
                self,
                "Logbook unavailable",
                f"Could not open the logbook database:\n\n{exc}",
            )
            return
        if self._logbook_dialog is None:
            self._logbook_dialog = LogbookDialog(self._logbook_coordinator, parent=self)
            # v0.5: Logbook "Show in Gallery" → focus the gallery.
            self._logbook_dialog.show_in_gallery_requested.connect(
                self._on_show_in_gallery
            )
        else:
            self._logbook_dialog.refresh()
        self._logbook_dialog.show()
        self._logbook_dialog.raise_()
        self._logbook_dialog.activateWindow()

    @Slot()
    def _on_udp_log_requested(self) -> None:
        """[External Log] button: broadcast the current QSO bar over UDP.

        UDP-only — never touches the local logbook database (that's
        ``save_draft``'s per-image auto-capture flow, a separate
        concern).  Time is the moment of the click (UTC); mode is the TX
        panel's selected SSTV mode (v0.6.14 audit C-M8: it was a bare
        "SSTV", so loggers never got the SUBMODE).
        """
        qso_state = self._tx_panel.get_qso_state()
        callsign = qso_state.tocall.strip().upper()
        if not callsign:
            self.statusBar().showMessage(
                "UDP log: enter a ToCall on the QSO bar first", 5000
            )
            return
        rst_received, qth, grid = self._tx_panel.get_contact_fields()
        qso = QSO(
            direction="TX",
            callsign=callsign,
            time_utc=datetime.datetime.now(datetime.UTC),
            mode=mode_display_name(self._tx_panel.selected_mode()),
            frequency_hz=self._last_rig_freq_hz,
            rsv_sent=qso_state.rst,
            rsv_received=rst_received,
            name=qso_state.tocall_name,
            qth=qth,
            grid=grid,
            comment=qso_state.note,
        )
        logger = UdpQsoLogger(
            self._config.udp_log_host,
            self._config.udp_log_port,
            format=self._config.udp_log_format,
        )
        try:
            logger.log_qso(qso, self._logbook_coordinator.station_info())
        except QsoLoggingError as exc:
            self.statusBar().showMessage(f"UDP log failed: {exc}", 8000)
            return
        # UDP is fire-and-forget: a successful sendto() only means the
        # datagram left this machine, not that anything received it
        # (no ack, and an unconnected socket never sees ICMP
        # port-unreachable). "Sent" alone would read as delivery
        # confirmation the operator doesn't actually have.
        self.statusBar().showMessage(
            f"UDP log sent for {callsign} (not confirmed).", 5000
        )

    def _refresh_logbook_if_open(self) -> None:
        if self._logbook_dialog is not None and self._logbook_dialog.isVisible():
            self._logbook_dialog.refresh()

    @Slot()
    def _open_gallery(self) -> None:
        """Tools → Gallery… (Cmd/Ctrl+G): show the detached image gallery."""
        if self._gallery_dialog is None:
            self._gallery_dialog = GalleryDialog(
                self._logbook_coordinator,
                config_getter=lambda: self._config,
                parent=self,
            )
            # v0.5 cross-links: Gallery → Logbook row, and Gallery
            # "Re-send to TX" → load the image into the TX panel.
            self._gallery_dialog.open_qso_requested.connect(self._on_gallery_open_qso)
            self._gallery_dialog.resend_requested.connect(self._on_gallery_resend)
        else:
            self._gallery_dialog.refresh()
        self._gallery_dialog.show()
        self._gallery_dialog.raise_()
        self._gallery_dialog.activateWindow()

    @Slot(object)
    def _on_gallery_open_qso(self, qso: QSO) -> None:
        """Gallery → QSO: open the Logbook focused on this contact's row."""
        self._open_logbook()
        if self._logbook_dialog is not None and qso.id is not None:
            self._logbook_dialog.select_qso(qso.id)

    @Slot(object)
    def _on_gallery_resend(self, path: object) -> None:
        """Gallery "Re-send to TX": load the image into the TX panel."""
        from pathlib import Path  # noqa: PLC0415

        self._tx_panel.load_image(Path(path))  # type: ignore[arg-type]
        self.raise_()
        self.activateWindow()

    @Slot(object)
    def _on_show_in_gallery(self, path: object) -> None:
        """Logbook "Show in Gallery": open the Gallery focused on this image."""
        from pathlib import Path  # noqa: PLC0415

        self._open_gallery()
        if self._gallery_dialog is not None:
            self._gallery_dialog.focus_on_path(Path(path))  # type: ignore[arg-type]

    def _capture_qso(
        self,
        draft: QSO,
        preview_image: PILImage | None,
        mode: object,
        *,
        draft_when_busy: bool = True,
    ) -> None:
        """Dispatch a completion draft: modal dialog, or silent insert.

        ``auto_log_qsos`` writes everything silently.  When a capture
        dialog is already open, ``draft_when_busy`` decides the
        fallback: True (you're engaged — a partner's back-to-back
        image) → silent draft so nothing of *your* QSO is lost; False
        (third-party traffic on a monitored frequency) → drop with a
        status hint, because strangers' exchanges don't belong in the
        logbook — the image stays in the RX gallery for deliberate
        logging.  Logbook failures are status-bar noise, never
        dialogs: a broken logbook must not interrupt operating.
        """
        if self._closing:
            return  # audit #3: never capture during window teardown
        dialog_busy = (
            self._capture_context is not None
            and self._capture_context[0].isVisible()
        )
        if self._logbook_coordinator.auto_log or (dialog_busy and draft_when_busy):
            # Audit #2: the silent paths must persist the picture too.
            # Without this, an auto-logged or busy-drafted QSO keeps a
            # path-less row and the image is lost — TX images
            # immediately (they never enter the gallery), RX images at
            # gallery eviction or app exit.
            if draft.image_path is None and preview_image is not None:
                draft.image_path = self._autosave_image(
                    preview_image, mode, draft.direction, status_verb="Saved"
                )
            try:
                saved = self._logbook_coordinator.save_draft(draft)
            except Exception as exc:  # noqa: BLE001
                _log.warning("logbook draft save failed: %s", exc)
                self.statusBar().showMessage(f"Logbook write failed: {exc}", 8000)
                return
            who = saved.callsign or "draft"
            self.statusBar().showMessage(
                f"Logged {who} QSO — edit in Tools → Logbook (Ctrl+L)", 5000
            )
            self._refresh_logbook_if_open()
            return
        if dialog_busy:
            self.statusBar().showMessage(
                "Log dialog already open — image kept in the gallery "
                "(right-click it to log)",
                5000,
            )
            return
        self._open_capture_dialog(draft, preview_image, mode)

    def _open_capture_dialog(
        self, draft: QSO, preview_image: PILImage | None, mode: object
    ) -> None:
        """Open the window-modal LogQsoDialog for *draft*."""
        if (
            self._capture_context is not None
            and self._capture_context[0].isVisible()
        ):
            # The gallery path can't normally reach here (window
            # modality blocks the gallery while a capture dialog is
            # up), but guard against racing completions anyway.
            self.statusBar().showMessage("Finish the open log dialog first", 5000)
            return
        dlg = LogQsoDialog(draft, preview_image=preview_image, parent=self)
        self._capture_context = (dlg, preview_image, mode)
        dlg.finished.connect(self._on_capture_dialog_finished)
        # Window-modal + non-blocking: the RX-resume timer, rig unlock,
        # and decoder all keep running behind the dialog.
        dlg.open()

    @Slot(int)
    def _on_capture_dialog_finished(self, result: int) -> None:
        """Persist (or discard) the capture dialog's QSO.

        Esc / Cancel writes nothing — that's the contract that makes a
        noise-triggered RX completion cost one keypress.  On save, an
        image that was never auto-saved is written to the images dir
        now: a logbook row should keep its picture even when auto-save
        is off, and the row stores the path per the v0.4 plan.
        """
        ctx = self._capture_context
        self._capture_context = None
        if ctx is None:
            return
        dlg, preview_image, mode = ctx
        dlg.deleteLater()
        if result != int(LogQsoDialog.DialogCode.Accepted):
            return
        qso = dlg.result_qso()
        if qso.image_path is None and preview_image is not None:
            qso.image_path = self._autosave_image(
                preview_image, mode, qso.direction, status_verb="Saved"
            )
        try:
            saved = self._logbook_coordinator.save_draft(qso)
        except Exception as exc:  # noqa: BLE001
            _log.warning("logbook save failed: %s", exc)
            QMessageBox.warning(
                self,
                "Logbook save failed",
                f"The QSO could not be written to the logbook:\n\n{exc}",
            )
            return
        who = saved.callsign or "draft"
        self.statusBar().showMessage(f"Logged {who} ({saved.mode})", 5000)
        self._refresh_logbook_if_open()

    @Slot(object, object)
    def _on_gallery_log_qso(self, image: object, mode: object) -> None:
        """RX-gallery *Log QSO…*: deliberately log a kept decode.

        Bypasses both the capture gating (an explicit click always
        means "log this one") and the auto-log silent path (the user
        asked for the form, not a background draft).  The frequency
        snapshot is the *current* poll cache — right while you're
        still on frequency, stale if you QSYed since the decode; same
        for the timestamp, which is log-time rather than decode-time
        because gallery thumbnails don't carry their decode clock.
        Close enough for the log-right-after-the-QSO workflow this
        exists for.
        """
        pil_image: PILImage = image  # type: ignore[assignment]
        draft = self._logbook_coordinator.build_rx_draft(
            mode=mode,
            frequency_hz=self._last_rig_freq_hz,
        )
        self._open_capture_dialog(draft, pil_image, mode)

    def _trigger_update_check(self) -> None:
        """Dispatch the one-shot update check to the worker thread."""
        self._request_update_check.emit()

    @Slot(str, str)
    def _on_update_available(self, version: str, url: str) -> None:
        """Announce a newer release: banner, plus a status-bar fallback link.

        The banner is skipped for a version the operator already closed;
        the status-bar link then remains as the quiet notice.
        """
        import html  # noqa: PLC0415

        # v0.6.14 audit S-L7: both values came off the network into
        # link-opening rich-text labels — escape them (the worker also
        # fences the URL to our releases page).
        if self._update_link is None:
            self._update_link = QLabel()
            self._update_link.setOpenExternalLinks(True)
            self._update_link.setContentsMargins(0, 0, 8, 0)
            self.statusBar().addPermanentWidget(self._update_link)
        self._update_link.setText(
            f'<a href="{html.escape(url, quote=True)}">'
            f"Open-SSTV {html.escape(version)} available</a>"
        )
        if self._config.dismissed_update_version == version:
            self._update_link.show()
        else:
            self._update_link.hide()
            self._update_banner.show_update(version, url)

    @Slot(str)
    def _on_update_banner_dismissed(self, version: str) -> None:
        """Remember the dismissed version and fall back to the status link."""
        if self._update_link is not None:
            self._update_link.show()
        self._config.dismissed_update_version = version
        try:
            save_config(self._config)
        except OSError as exc:
            _log.debug("could not persist dismissed update version: %s", exc)

    @Slot()
    def _show_first_launch_dialog(self) -> None:
        """Prompt the operator for their callsign on a truly fresh install.

        Scheduled via ``QTimer.singleShot(0, …)`` from ``__init__`` so
        this fires on the next event-loop tick — the main window has
        already painted by that point and the modal layers on top
        instead of preceding the UI.

        Either button dismisses the dialog permanently:

        * *Save* with a non-empty callsign → persist it, push to the
          radio and TX panels, mark ``first_launch_seen``.
        * *Save* with an empty field, or *Skip for now* → leave the
          existing callsign untouched (which on a fresh install is
          also empty), mark ``first_launch_seen`` anyway so we don't
          re-prompt on the next launch.

        If ``save_config`` fails (read-only config dir, etc.) the
        status bar carries the failure — we don't block startup and
        we don't re-raise, the user just gets the dialog again next
        launch.
        """
        dlg = FirstLaunchDialog(self)
        accepted = dlg.exec() == FirstLaunchDialog.DialogCode.Accepted
        typed = dlg.callsign() if accepted else ""
        # v0.3.4: optional operator-info fields. Only persist on Accept;
        # on Skip we leave the existing values (empty for fresh install)
        # untouched so the user isn't surprised by partial state.
        typed_name = dlg.operator_name() if accepted else ""
        typed_grid = dlg.grid_square() if accepted else ""
        typed_qth = dlg.qth() if accepted else ""

        self._config.first_launch_seen = True
        # M5: only honour the update-checker checkbox when the user
        # clicked Save.  On Skip we leave every preference untouched —
        # previously the typed callsign was discarded (correct intent
        # "dismiss without saving") but ``check_updates_enabled`` was
        # read unconditionally, so a user who typed their callsign,
        # unchecked the updates box, and clicked Skip lost their
        # callsign AND saved the unchecked preference.  Asymmetric.
        if accepted:
            self._config.check_for_updates = dlg.check_updates_enabled()
            if typed:
                self._config.callsign = typed
            if typed_name:
                self._config.operator_name = typed_name
            if typed_grid:
                self._config.grid_square = typed_grid
            if typed_qth:
                self._config.qth = typed_qth

        try:
            save_config(self._config)
        except OSError as exc:
            self.statusBar().showMessage(
                f"Welcome settings could not be saved to disk: {exc}", 8000
            )
            return

        if self._config.check_for_updates:
            QTimer.singleShot(1000, self._trigger_update_check)

        if typed:
            # Push the newly-set callsign into the panels that embed
            # it (TX banner, CW ID, image editor overlay default).
            self._radio_panel.set_callsign(typed)
            self._tx_panel.set_callsign(typed)
            self.statusBar().showMessage(f"Callsign set to {typed}.", 5000)

    @Slot()
    def _open_settings(self) -> None:
        # Capture current gain so Cancel can revert any live-pushed value.
        _original_output_gain = self._config.audio_output_gain
        dlg = SettingsDialog(
            self._config,
            rig_connected=self._radio_panel.connected,
            tx_image=self._tx_panel.current_image,
            parent=self,
        )
        # S-M2: let the Remote tab show a QR for the token the running server
        # generated, so a blank (auto) token is scannable too.
        if self._remote_server is not None:
            dlg.set_remote_live_token(self._remote_server.token)
        # Route Test Tone from the dialog through the same path as the Radio
        # panel button (queued signal → TxWorker on its own thread).
        dlg.test_tone_requested.connect(self._on_test_tone_requested)
        # Keep the dialog's button in sync with live TX state while it's open.
        self._tx_worker.transmission_started.connect(dlg.on_tx_started)
        self._tx_worker.transmission_complete.connect(dlg.on_tx_ended)
        self._tx_worker.transmission_aborted.connect(dlg.on_tx_ended)
        self._tx_worker.error.connect(dlg.on_tx_error)
        # Store lambda references so the finally block can disconnect them
        # explicitly — you can't disconnect an anonymous lambda by identity.
        _gain_lambda = lambda gain: self._tx_worker.set_output_gain(gain)  # noqa: E731
        _revert_lambda = lambda: self._tx_worker.set_output_gain(_original_output_gain)  # noqa: E731
        # Live-push TX gain on each slider tick (no disk write).
        dlg.output_gain_changed.connect(_gain_lambda)
        # Revert the live gain if the user cancels.
        dlg.rejected.connect(_revert_lambda)
        try:
            result = dlg.exec()
        finally:
            # Disconnect ALL wired signals immediately.  The dialog is about
            # to go out of scope; if tx_worker → dlg connections linger,
            # PySide6's C++ side holds a stale reference and the
            # QDialogWrapper destructor segfaults during Python finalization
            # (atexit → destroyQCoreApplication → PySide::destructionVisitor
            # on an already-freed Python wrapper).  The try/finally guarantees
            # the disconnects fire even if exec() raises.
            # tx_worker → dlg (emitter outlives dialog)
            self._tx_worker.transmission_started.disconnect(dlg.on_tx_started)
            self._tx_worker.transmission_complete.disconnect(dlg.on_tx_ended)
            self._tx_worker.transmission_aborted.disconnect(dlg.on_tx_ended)
            self._tx_worker.error.disconnect(dlg.on_tx_error)
            # dlg → self (emitter dies with dialog, but disconnect for symmetry)
            dlg.test_tone_requested.disconnect(self._on_test_tone_requested)
            dlg.output_gain_changed.disconnect(_gain_lambda)
            dlg.rejected.disconnect(_revert_lambda)

        if result == SettingsDialog.DialogCode.Accepted:
            old_input_device = self._config.audio_input_device
            old_sample_rate = self._config.sample_rate

            self._config = dlg.result_config()
            # Adopt any rigctld process the dialog launched before trying to
            # persist, so a save failure doesn't orphan the process.
            #
            # H2: previously this assignment overwrote ``self._rigctld_proc``
            # unconditionally — if the main window already owned a rigctld
            # (auto-launched on Connect), the old process was leaked: still
            # holding the serial port and TCP socket until the OS reaped it.
            # Kill the existing one first so adoption replaces rather than
            # orphans.
            if dlg.rigctld_process is not None:
                if self._rigctld_proc is not None:
                    self._kill_rigctld()
                self._rigctld_proc = dlg.rigctld_process
            # Always apply to in-memory state so the session works even if
            # the disk write fails.
            self._apply_config()
            try:
                save_config(self._config)
            except OSError as exc:
                # M6 (v0.3 audit): a save failure used to be a transient
                # status-bar message that was easy to miss — the settings
                # applied in memory, then silently reverted on the next
                # launch, which reads as "the app forgot my settings".
                # A modal makes the disk problem impossible to overlook.
                # OP2-18: if rigctld was just adopted, say it's running
                # despite the save failure.
                rigctld_note = (
                    "\n\nrigctld is running — disconnect the rig to stop it."
                    if self._rigctld_proc is not None
                    else ""
                )
                QMessageBox.warning(
                    self,
                    "Settings not saved",
                    "Your changes are active for this session but could "
                    f"not be written to disk:\n\n{exc}\n\nThey will be "
                    "lost when the app closes. Check the config "
                    f"directory's permissions and free space.{rigctld_note}",
                )
                return

            # If audio input device or sample rate changed while capture is
            # active, the running stream is still using the old settings.
            # Notify the user — we don't auto-restart because that would
            # discard any partially decoded in-flight image.
            audio_restart_needed = (
                self._config.audio_input_device != old_input_device
                or self._config.sample_rate != old_sample_rate
            )
            if audio_restart_needed and self._capture_running:
                self.statusBar().showMessage(
                    "Audio settings changed — restart capture to apply.", 5000
                )
            else:
                self.statusBar().showMessage("Settings saved.", 3000)

    # === Offline encode / decode (in-panel buttons) ===
    #
    # Both workers live on their own one-shot QThread and are stored as
    # instance attributes (``self._offline_{encode,decode}_{thread,worker}``)
    # rather than locals.  This matters: PySide6 signal connections hold
    # only a weak ref to the receiver QObject, so a local-variable worker
    # would be garbage-collected the moment the slot returns — before
    # ``QMetaObject.invokeMethod`` could dispatch the queued call.  Symptom
    # in v0.3.9 was a silent failure: status bar showed "Encoding…" then
    # nothing.  Cleanup happens in ``_on_offline_{encode,decode}_thread_finished``.
    # Re-entrant clicks while a worker is in flight are dropped to avoid
    # interleaving two encodes / decodes on top of each other.

    @Slot()
    def _on_decode_audio_file_requested(self) -> None:
        """RX panel → Decode Audio: pick a WAV/FLAC, decode off-thread.

        On success the resulting image lands in the gallery via the same
        ``_on_rx_image_complete`` path used for live RX, so the user
        sees it appear in the thumbnail strip and can save / drag-out
        normally.  On failure the status bar carries the explanation.
        """
        if self._offline_decode_thread is not None:
            # Previous decode still in flight — ignore re-entrant click.
            self.statusBar().showMessage(
                "Decode already in progress — wait for it to finish.", 3000
            )
            return

        path, _filter = QFileDialog.getOpenFileName(
            self,
            "Decode SSTV audio file",
            self._config.images_save_dir or "",
            "Audio (*.wav *.flac);;All files (*)",
        )
        if not path:
            return

        self.statusBar().showMessage(f"Decoding {Path(path).name}…")

        # Audit #4: remember the source file so the logbook draft can be
        # stamped with the recording's own clock instead of "now".
        self._offline_decode_source = Path(path)

        thread = QThread(self)
        thread.setObjectName("offline-decode-thread")
        # Constructor-args pattern: path lives on the worker before
        # thread.start, so we don't need QMetaObject.invokeMethod /
        # Q_ARG to ship it across the thread boundary.
        worker = OfflineDecodeWorker(path)
        # Strong refs survive past the end of this slot so the worker
        # isn't GC'd before thread.started → worker.run fires.
        self._offline_decode_thread = thread
        self._offline_decode_worker = worker

        worker.image_complete.connect(self._rx_panel.show_image_complete)
        # Audit #4: offline decodes route through a wrapper that strips
        # the live-rig context — the rig's current dial frequency says
        # nothing about a WAV recorded last month.
        worker.image_complete.connect(self._on_offline_image_complete)
        worker.image_complete.connect(self._on_offline_decode_complete)
        worker.error.connect(self._on_offline_decode_error)
        # One-shot cleanup: worker.finished → thread.quit → instance-attr
        # release in _on_offline_decode_thread_finished + deleteLater.
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_offline_decode_thread_finished)

        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        thread.start()

    @Slot()
    def _on_offline_decode_thread_finished(self) -> None:
        """Release strong refs to the offline-decode worker + thread."""
        self._offline_decode_thread = None
        self._offline_decode_worker = None

    @Slot(object, object, int)
    def _on_offline_decode_complete(
        self, image: object, mode: object, vis_code: int  # noqa: ARG002
    ) -> None:
        """Status-bar confirmation for the offline-decode path.

        ``image_complete`` is already wired to the gallery via the live-RX
        slots; this hook only adds the user-visible status line so the
        operation feels distinct from a passive live decode arriving in
        the background.
        """
        mode_name = getattr(mode, "value", str(mode))
        self.statusBar().showMessage(
            f"Decoded {mode_name} from file.", 5000
        )

    @Slot(str)
    def _on_offline_decode_error(self, message: str) -> None:
        """Surface decode failures via the status bar (5 s timeout)."""
        self.statusBar().showMessage(f"Decode failed: {message}", 5000)

    @Slot(object, object)
    def _on_export_to_audio_requested(self, image: PILImage, mode: Mode) -> None:
        """TX panel → Export to Audio: ask for a path, encode off-thread.

        The TX panel hands us the same composited image its Transmit
        button would emit (template + photo + QSO overlays already
        applied), so the resulting WAV contains exactly what would have
        gone over the air — including the legacy TX banner strip when
        the user has it enabled in Settings.  Banner gating mirrors
        ``TxWorker.transmit`` (the live-TX path): banner stamps whenever
        ``tx_banner_enabled`` is True.  v0.3.13 removed the previous
        "skip banner when v0.3 template active" gate — per user
        feedback, banner-on means banner-always-on regardless of
        template.
        """
        if self._offline_encode_thread is not None:
            # Previous encode still in flight — ignore re-entrant click.
            self.statusBar().showMessage(
                "Encode already in progress — wait for it to finish.", 3000
            )
            return

        # Banner stamp — same gating as TxWorker.transmit.  The live-TX path
        # runs this inside TxWorker after the panel has emitted the image;
        # the export-to-audio path bypasses TxWorker, so we have to apply
        # it here or the WAV would lack the banner that live TX includes.
        # v0.3.10 shipped without this; v0.3.12 added the gated form;
        # v0.3.13 removed the template-active gate.
        if self._config.tx_banner_enabled:
            try:
                from open_sstv.core.banner import (
                    apply_tx_banner,
                    scaled_banner_params,
                )
                _bh, _fs = scaled_banner_params(
                    self._config.tx_banner_size, image.width
                )
                image = apply_tx_banner(
                    image,
                    __version__,
                    self._config.callsign,
                    self._config.tx_banner_bg_color,
                    self._config.tx_banner_text_color,
                    banner_height=_bh,
                    font_size=_fs,
                )
            except Exception as exc:  # noqa: BLE001
                # Same recovery as TxWorker: surface failure to the user
                # and bail out rather than silently encoding without a banner.
                self.statusBar().showMessage(
                    f"TX banner failed: {exc}", 5000
                )
                QMessageBox.warning(
                    self, "Export failed", f"TX banner failed: {exc}"
                )
                return

        # Suggest a sensible default filename based on callsign + mode +
        # timestamp; lands in the configured images-save dir by default.
        save_dir = self._config.images_save_dir or str(Path.home())
        callsign = self._config.callsign or "open-sstv"
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        mode_slug = mode.value.replace(" ", "_")
        suggested = str(Path(save_dir) / f"{callsign}_{mode_slug}_{timestamp}.wav")

        output_path, _filter = QFileDialog.getSaveFileName(
            self,
            "Save encoded audio as",
            suggested,
            "WAV audio (*.wav);;All files (*)",
        )
        if not output_path:
            return
        # Ensure .wav suffix even if the user typed something else; the
        # wave module silently writes whatever path we give it.
        if not output_path.lower().endswith(".wav"):
            output_path = output_path + ".wav"

        self.statusBar().showMessage(
            f"Encoding as {mode.value}…"
        )

        thread = QThread(self)
        thread.setObjectName("offline-encode-thread")
        # Constructor-args pattern: image + mode + path live on the
        # worker before thread.start, so we don't need
        # QMetaObject.invokeMethod / Q_ARG to ship them across — and
        # in fact PySide6 6.11's Q_ARG cannot marshal PIL.Image or
        # the Mode StrEnum across a queued invocation.
        worker = OfflineEncodeWorker(
            image, mode, self._config.sample_rate, output_path
        )
        # Strong refs survive past the end of this slot so the worker
        # isn't GC'd before thread.started → worker.run fires.
        self._offline_encode_thread = thread
        self._offline_encode_worker = worker

        worker.encode_complete.connect(self._on_offline_encode_complete)
        worker.error.connect(self._on_offline_encode_error)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_offline_encode_thread_finished)

        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        thread.start()

    @Slot()
    def _on_offline_encode_thread_finished(self) -> None:
        """Release strong refs to the offline-encode worker + thread."""
        self._offline_encode_thread = None
        self._offline_encode_worker = None

    @Slot(str, float, object)
    def _on_offline_encode_complete(
        self, output_path: str, duration_s: float, mode: object
    ) -> None:
        """Status-bar confirmation for the offline-encode path."""
        mode_name = getattr(mode, "value", str(mode))
        self.statusBar().showMessage(
            f"Wrote {Path(output_path).name} — {mode_name}, {duration_s:.1f} s",
            5000,
        )

    @Slot(str)
    def _on_offline_encode_error(self, message: str) -> None:
        """Surface encode failures via a QMessageBox (more visible than status bar
        because encode failures usually mean the user picked an unloadable
        image or hit a permission error on the output path)."""
        self.statusBar().showMessage(f"Encode failed: {message}", 5000)
        QMessageBox.warning(self, "Encode failed", message)

    @Slot(float)
    def _on_tx_gain_committed(self, gain: float) -> None:
        """Audio-strip TX slider settled — persist the new gain to disk.

        The live value is already on the worker (tx_gain_changed →
        set_output_gain); this only writes it through so it survives a
        relaunch and shows up in Settings.  The disk write is debounced
        so a wheel-scroll or held arrow key can't hammer the config file.
        """
        self._config.audio_output_gain = gain
        self._gain_persist_timer.start()

    @Slot(float)
    def _on_rx_gain_committed(self, gain: float) -> None:
        """Audio-strip RX slider settled — persist the new gain to disk."""
        self._config.audio_input_gain = gain
        self._gain_persist_timer.start()

    @Slot()
    def _persist_audio_gain(self) -> None:
        try:
            save_config(self._config)
        except OSError as exc:
            self.statusBar().showMessage(
                f"Gain change could not be saved to disk: {exc}", 5000
            )

    def _apply_config(self) -> None:
        """Push the current ``_config`` into all live workers and UI elements.

        Called both on a successful settings save and on a disk-write failure
        so the session always reflects the user's latest choices.
        """
        self._radio_panel.set_callsign(self._config.callsign)
        self._tx_panel.set_callsign(self._config.callsign)
        self._tx_panel.set_default_mode(self._config.default_tx_mode)
        # v0.3: push full config so template gallery can re-render thumbnails
        # with updated callsign / grid / op-name token values.
        self._tx_panel.set_app_config(self._config)
        new_output = find_output_device_by_name(
            self._config.audio_output_device,
            host_api=self._config.audio_output_host_api or None,
        ) or find_pipewire_sink_by_name(self._config.audio_output_device)
        self._tx_worker.set_output_device(new_output)
        self._tx_worker.set_output_device_name(
            self._config.audio_output_device,
            host_api=self._config.audio_output_host_api or None,
        )
        self._tx_worker.set_output_gain(self._config.audio_output_gain)
        self._tx_worker.set_ptt_delay(self._config.ptt_delay_s)
        new_input = find_input_device_by_name(
            self._config.audio_input_device,
            host_api=self._config.audio_input_host_api or None,
        )
        self._input_device = new_input
        if new_input is None and self._config.audio_input_device:
            # v0.6.14 audit UI-M3: the saved device is unplugged (Settings
            # now keeps it as "(not connected)").  Look it up again at the
            # next capture start so plugging it back in is enough.
            self._input_device_needs_relookup = True
        self._rx_worker.set_input_gain(self._config.audio_input_gain)
        # Keep the always-on audio strip in sync with a Settings save
        # (overdrive first so the TX ceiling is right before the clamp).
        self._level_strip.set_tx_overdrive(self._config.tx_output_overdrive)
        self._level_strip.set_tx_gain(self._config.audio_output_gain)
        self._level_strip.set_rx_gain(self._config.audio_input_gain)
        # Emit via queued signals so decoder rebuilds happen on the worker
        # thread, not the GUI thread (H-02 fix; OP-09 extended to cover
        # set_final_slant_correction too).
        #
        # v0.6.14 audit UI-M2: the two settings that rebuild the decoder
        # are sent only when they changed.  Re-sending them on every OK
        # destroyed whatever image was being received.
        if self._config.rx_weak_signal_mode != self._rx_applied_weak_signal:
            self._rx_applied_weak_signal = self._config.rx_weak_signal_mode
            self._rx_weak_signal_changed.emit(self._config.rx_weak_signal_mode)
        self._rx_watchdog_timeout_changed.emit(self._config.rx_watchdog_timeout_s)
        self._rx_final_slant_correction_changed.emit(
            self._config.apply_final_slant_correction
        )
        if self._config.incremental_decode != self._rx_applied_incremental:
            self._rx_applied_incremental = self._config.incremental_decode
            self._rx_incremental_decode_changed.emit(self._config.incremental_decode)
        self._tx_worker.set_tx_banner(
            self._config.tx_banner_enabled,
            self._config.callsign,
            self._config.tx_banner_bg_color,
            self._config.tx_banner_text_color,
            self._config.tx_banner_size,
        )
        self._tx_worker.set_cw_id(
            self._config.cw_id_enabled,
            self._config.callsign,
            self._config.cw_id_wpm,
            self._config.cw_id_tone_hz,
        )
        # L-2: refresh test-tone frequencies from the just-saved config.
        self._tx_worker.set_test_tone_freqs(
            self._config.test_tone_freq_lo,
            self._config.test_tone_freq_hi,
        )
        # Propagate sample rate to both workers (takes effect on the next
        # encode/capture start).  Both go via queued signals so the
        # change lands on the receiving worker's own event loop (OP-09).
        self._tx_sample_rate_changed.emit(self._config.sample_rate)
        # v0.6.14 audit UI-M2: the RX decoder must run at the rate the
        # capture stream delivers.  Rebuilding it at the new rate while
        # the stream kept the old one desynced every line.  With capture
        # running, leave both alone: _begin_capture syncs the decoder
        # before the next stream opens (the caller tells the user to
        # restart capture).
        if not self._capture_running:
            self._sync_rx_sample_rate()
        # TX panel needs the rate too so the progress-bar elapsed/total
        # seconds label is correct at 44.1 kHz (OP-06).
        self._tx_panel.set_sample_rate(self._config.sample_rate)
        # v0.6 (Phase 3c): if remote transmit was just turned off, reclaim
        # control now (unkeying any in-flight remote TX) instead of waiting
        # for the control plane's continuous gate check to catch it.
        if not self._config.remote_tx_enabled:
            self._remote_control.reclaim_local()
        # v0.6 (Phase 1): start/stop/restart the remote server to match
        # the freshly-saved config (the service reads the live config, so
        # host/port/token changes are picked up on restart).
        self._apply_remote_server()

    def _effective_rx_sample_rate(self) -> int:
        """The rate the next capture stream will deliver.

        PortAudio opens at the configured rate.  A TCI server dictates its
        own (the worker negotiates 48 kHz), so the configured rate means
        nothing for TCI input.
        """
        if isinstance(self._audio_worker, TciInputStreamWorker):
            try:
                return int(self._audio_worker.sample_rate)
            except Exception:  # noqa: BLE001 — connection already gone
                _log.debug("TCI sample rate unavailable", exc_info=True)
        return int(self._config.sample_rate)

    def _sync_rx_sample_rate(self) -> None:
        """Bring the RX decoder and the waterfall to the capture rate.

        Only call while no capture stream is running.  The rate change is
        a queued signal to the RX thread.  Callers that reset the decoder
        afterwards (``_begin_capture``, ``_swap_audio_worker``) emit it
        first, so the rebuild lands before the reset and the first chunk.
        (v0.6.14 audit UI-M2, and the waterfall Low: its rate was set once
        at creation and never followed Settings or a switch to TCI.)
        """
        rate = self._effective_rx_sample_rate()
        if rate != self._rx_decoder_rate:
            self._rx_decoder_rate = rate
            self._rx_sample_rate_changed.emit(rate)
        if self._waterfall_window is not None:
            self._waterfall_window.set_sample_rate(rate)

    @Slot(int)
    def _on_tci_sample_rate_changed(self, rate: int) -> None:
        """The TCI server delivers audio at *rate*; the decoder follows itself."""
        if rate == self._rx_decoder_rate:
            return
        _log.info("TCI audio rate changed: %d -> %d Hz", self._rx_decoder_rate, rate)
        self._rx_decoder_rate = rate
        if self._waterfall_window is not None:
            self._waterfall_window.set_sample_rate(rate)

    # === TX slots ===

    @Slot(object, object)
    def _on_transmit_requested(self, image: PILImage, mode: Mode) -> None:
        """Set the test-tone flag and dispatch via queued signal to TX thread."""
        # The operator at the radio always wins: taking the local Send
        # reclaims control from any remote holder (and unkeys a remote TX).
        self._remote_control.reclaim_local()
        self._last_tx_was_test_tone = False
        self._last_tx_was_remote = False
        self._begin_tx_request()
        self._request_transmit.emit(image, mode)

    @Slot()
    def _on_test_tone_requested(self) -> None:
        """Set the test-tone flag and dispatch via queued signal to TX thread."""
        self._remote_control.reclaim_local()  # local keying wins over remote
        self._last_tx_was_test_tone = True
        self._last_tx_was_remote = False
        self._begin_tx_request()
        self._request_test_tone.emit()

    @Slot()
    def _on_stop_requested(self) -> None:
        """Local Stop — the operator at the radio always wins.

        Reclaims the remote lease as well as stopping the transmission:
        without that, the remote client kept its lease and could request +
        confirm a fresh image immediately, overriding the very stop the
        operator just pressed.
        """
        self._remote_control.reclaim_local()
        self._tx_worker.request_stop()

    @Slot(int, int)
    def _on_tx_progress(self, samples_played: int, samples_total: int) -> None:
        """Status-bar countdown for the test tone, and TX progress to remote
        viewers so the browser can show an elapsed/remaining bar."""
        # Feed the browser's ON AIR progress bar, but only for a remote-driven
        # transmission (the control plane is TRANSMITTING only then — a local
        # Send leaves it IDLE, so this stays quiet for local TX).
        if samples_total > 0 and self._remote_control.status().get("state") == "transmitting":
            rate = self._config.sample_rate or 48000
            self._remote_hub.publish({
                "type": "tx.progress",
                "elapsed_s": round(samples_played / rate, 2),
                "total_s": round(samples_total / rate, 2),
            })
        if not self._last_tx_was_test_tone or samples_total <= 0:
            return
        remaining_s = max(
            0, int((samples_total - samples_played) / self._config.sample_rate)
        )
        self.statusBar().showMessage(
            f"Transmitting test tone… {remaining_s}s remaining"
        )

    @Slot()
    def _on_tx_started(self) -> None:
        self._tx_panel.set_transmitting(True)
        if self._last_tx_was_test_tone:
            self._tx_panel.set_status("Transmitting test tone…")
            self.statusBar().showMessage("Transmitting test tone…")
        else:
            self._tx_panel.set_status("Transmitting…")
            self.statusBar().showMessage("Transmitting")
        # Lock rig controls for the duration of the transmission so the user
        # can't swap or disconnect the rig while PTT is keyed.  Normally
        # already locked at request time (T-L3); idempotent.
        self._lock_rig_controls_for_tx()
        # Gate the RX decoder to prevent self-decode through loopback (R-2).
        self._rx_gate_raised = True  # v0.6.14 audit: see _schedule_rx_resume
        self._request_rx_gate.emit(True)
        self._rx_panel.set_status("RX paused during TX.")

    @property
    def _tx_requests_in_flight(self) -> int:
        return self._tx_in_flight_count

    @_tx_requests_in_flight.setter
    def _tx_requests_in_flight(self, count: int) -> None:
        # GUI thread only.  v0.6.14 sweep: mirror "> 0" into an Event so
        # the remote control plane (HTTP thread) can read it safely.
        self._tx_in_flight_count = count
        if count > 0:
            self._tx_in_flight_evt.set()
        else:
            self._tx_in_flight_evt.clear()

    def _remote_tx_busy(self) -> bool:
        """``ControlPlane.tx_busy``: called on the HTTP thread.

        Busy while any TX is dispatched (GUI bookkeeping, via the Event
        mirror) or the worker is not idle.  v0.6.14 sweep: the worker-idle
        check alone answered "not busy" for a local TX whose queued
        ``transmit`` slot hadn't started yet, so a remote request could be
        granted and queue behind it.
        """
        return self._tx_in_flight_evt.is_set() or not self._tx_worker.wait_for_idle(0.0)

    def _begin_tx_request(self) -> None:
        """Bookkeeping for one TX dispatched to the worker (GUI thread).

        v0.6.14 audit T-L3: lock Disconnect/Settings *now*, not at
        ``transmission_started`` — the ``set_ptt(True)`` round-trip (up to
        a 2 s CAT timeout) used to leave Disconnect clickable while the rig
        was being keyed.  T-L2: tell the worker a request is queued so a
        Stop pressed before the slot runs still cancels it.
        """
        self._tx_worker.note_tx_requested()
        self._tx_requests_in_flight += 1
        self._lock_rig_controls_for_tx()

    def _lock_rig_controls_for_tx(self) -> None:
        self._radio_panel.set_tx_active(True)
        self._settings_action.setEnabled(False)
        # OP-47: suspend the 1 Hz rig-status poll while TX is active.
        # Otherwise get_freq / get_mode / get_strength reads race against
        # the PTT write on the same serial port. pyserial's lock serialises
        # them at the Python level, but on Windows the rapid CAT + PTT
        # interleave while the radio is mid-transmit causes the USB CODEC
        # (IC-7300, IC-705, FT-991A etc.) to renegotiate and drop both
        # the virtual COM port *and* the USB audio device — which surfaces
        # to the user as "the radio dropped out and I got a connection
        # error". RX works fine before this point because no concurrent
        # writer exists. Remember the pre-TX state so we only resume if
        # the rig was connected to begin with.
        # Only *record* "was active" when it is: the lock now runs at both
        # request and start, and the second call must not overwrite True.
        if self._rig_poll_timer.isActive():
            self._rig_poll_was_active = True
            self._rig_poll_timer.stop()
        # v0.6.14 audit (UI low): a poll already queued on the poll thread
        # must not run during TX either.
        self._rig_poll_worker.set_suspended(True)

    def _maybe_unlock_rig_controls(self) -> None:
        """Unlock only once no dispatched TX is still in flight (T-M1).

        complete / aborted / error can arrive while the worker is still
        unkeying (error) or with another request queued behind them; the
        final unlock comes from ``_on_tx_finished``.
        """
        if self._tx_requests_in_flight <= 0:
            self._unlock_rig_controls()

    @Slot()
    def _on_tx_finished(self) -> None:
        """The worker is idle: exactly one per dispatched TX (T-M1, UI-M7)."""
        self._tx_requests_in_flight = max(0, self._tx_requests_in_flight - 1)
        # An error with no following abort (encode / PTT / device refusal)
        # must not swallow the *next* abort's status message.
        self._tx_error_pending = False
        self._maybe_unlock_rig_controls()
        # Lift the RX gate here too — a no-op if complete/aborted already
        # did, or if the TX never keyed (the gate was never raised).
        self._schedule_rx_resume()
        self._remote_tx_ended()

    def _unlock_rig_controls(self) -> None:
        """Re-enable rig UI after TX completes, aborts, or errors.

        Also resumes the 1 Hz rig-status poll if it was running at TX
        start (suspended in ``_on_tx_started`` — see OP-47 comment there).
        If the rig was disconnected mid-TX, the poll timer stays stopped;
        the existing disconnect path (``_on_rig_disconnect``) is what
        clears it, and re-starting here would poll a dead port.
        """
        # v0.4.0 audit high #1: if an involuntary disconnect happened
        # mid-TX, its backend teardown was deferred so the worker's
        # unkey retries kept a live rig.  The completion/abort signal
        # that brought us here fires only after _run_tx fully unwound
        # (unkey included) — safe to finish the teardown now.
        self._finish_deferred_rig_teardown()
        self._radio_panel.set_tx_active(False)
        self._settings_action.setEnabled(True)
        self._rig_poll_worker.set_suspended(False)
        # Only resume polling if the rig is still a real backend. If the
        # user (or a disconnect handler) swapped back to ManualRig during
        # TX, restarting the timer would poll a no-op backend and also
        # override the disconnect intent.
        if self._rig_poll_was_active and not isinstance(self._rig, ManualRig):
            self._rig_poll_timer.start()
        self._rig_poll_was_active = False
        # v0.6.14 sweep: adopt a rig whose connect finished mid-TX.
        if self._tx_requests_in_flight <= 0:
            self._run_deferred_connect_success()

    def _schedule_rx_resume(self) -> None:
        """Lift the RX gate 50 ms after TX ends.

        The brief delay lets any trailing RF (and the PortAudio callback
        that was already queued) drain before the decoder resumes, so no
        TX-period audio bleeds into the next RX attempt.  The gate-off
        also calls RxWorker.reset() so the counter and decoder start clean.
        """
        # v0.6.14 audit: lift the gate only if _on_tx_started raised it.
        # A TX that failed before transmission_started never gated RX, and
        # lifting anyway reset the decoder, destroying a decode in progress.
        # The error and complete/abort paths may both get here; the flag
        # makes the second call a no-op.
        if not self._rx_gate_raised:
            return
        self._rx_gate_raised = False

        def _lift() -> None:
            # OP2-19: guard against post-close firing — isVisible() is False
            # once closeEvent has run, so the callback becomes a no-op.
            # And if a new TX raised the gate again within the 50 ms, leave
            # it raised.
            if self.isVisible() and not self._rx_gate_raised:
                self._request_rx_gate.emit(False)

        # ``self`` as the context object: Qt drops the callback if the
        # window is destroyed within the 50 ms (a bare callable then ran on
        # a deleted MainWindow and raised from the event loop).
        QTimer.singleShot(50, self, _lift)

    @Slot(object, object)
    def _on_tx_image_prepared(self, image: object, mode: object) -> None:
        """Stash the composited TX image (post-banner) for optional auto-save.

        Fired by ``TxWorker`` after the banner has been stamped but
        before encoding begins, so the saved file matches what's
        actually on the air.  Test-tone transmissions never emit this
        signal — the stash is cleared on every TX kickoff and after
        every save, so a follow-up test tone can't accidentally
        re-save the previous real image.
        """
        pil_image: PILImage = image  # type: ignore[assignment]
        self._last_tx_image = pil_image
        self._last_tx_mode = mode  # type: ignore[assignment]

    @Slot()
    def _on_tx_complete(self) -> None:
        self._tx_panel.set_transmitting(False)
        if self._last_tx_was_test_tone:
            self._last_tx_was_test_tone = False
            alc_msg = (
                "Test tone complete. "
                "If ALC didn't move, check: "
                "(1) Radio's USB MOD Level menu, "
                "(2) this app's TX gain slider, "
                "(3) computer output volume."
            )
            self._tx_panel.set_status(alc_msg)
            self.statusBar().showMessage(alc_msg, 10000)
        else:
            # v0.2.8: auto-save the transmitted image when enabled. We
            # save here (rather than in ``_on_tx_image_prepared``) so a
            # cancelled or errored TX doesn't produce a file that was
            # never actually put on the air.
            tx_image_path: Path | None = None
            if (
                self._config.autosave_tx
                and self._last_tx_image is not None
                and self._last_tx_mode is not None
            ):
                tx_image_path = self._autosave_image(
                    self._last_tx_image,
                    self._last_tx_mode,
                    "TX",
                    status_verb="TX saved",
                )
            # v0.4: draft a logbook entry for the completed TX.  The
            # QSO-state bar pre-fills the contact side; frequency comes
            # from the rig-poll cache (still holding the pre-TX value —
            # see _last_rig_freq_hz).  RSTr / QTH / Grid live off
            # QSOState (they aren't template tokens) and so arrive via
            # get_contact_fields — they feed the logbook draft exactly
            # like the rest of the bar, not just the UDP broadcast.
            if self._last_tx_image is not None and self._last_tx_mode is not None:
                qso_state = self._tx_panel.get_qso_state()
                rst_received, qth, grid = self._tx_panel.get_contact_fields()
                draft = self._logbook_coordinator.build_tx_draft(
                    mode=self._last_tx_mode,
                    frequency_hz=self._last_rig_freq_hz,
                    image_path=tx_image_path,
                    tocall=qso_state.tocall,
                    rst_sent=qso_state.rst,
                    to_name=qso_state.tocall_name,
                    note=qso_state.note,
                    rst_received=rst_received,
                    qth=qth,
                    grid=grid,
                )
                self._capture_qso(draft, self._last_tx_image, self._last_tx_mode)
            self._last_tx_image = None
            self._last_tx_mode = None
            self._tx_panel.set_status("Transmission complete.")
            self.statusBar().showMessage("Ready")
        self._maybe_unlock_rig_controls()
        self._schedule_rx_resume()

    @Slot(float)
    def _on_watchdog_fired(self, duration_s: float) -> None:
        """Watchdog tripped: record the fact so _on_tx_aborted can display
        a persistent message instead of the generic "Ready".

        ``duration_s`` is the budget (seconds) the firing timer was
        created with — stage 1 (encode) or stage 2 (per-transmission
        playback).  Forwarded from ``TxWorker.watchdog_fired`` so the
        UI message can quote the actual number.
        """
        self._last_abort_was_watchdog = True
        self._last_watchdog_duration_s = duration_s

    @Slot()
    def _on_tx_aborted(self) -> None:
        self._tx_panel.set_transmitting(False)
        # v0.2.8: drop any stashed image — aborted transmissions must
        # not be auto-saved on the next successful TX.
        self._last_tx_image = None
        self._last_tx_mode = None
        if self._tx_error_pending:
            # _on_tx_error already set the status and status bar message;
            # don't overwrite it — the error text is more useful than
            # "Transmission aborted." and the status bar already has an
            # 8-second timeout on the error string.
            self._tx_error_pending = False
        elif self._last_abort_was_watchdog:
            self._last_abort_was_watchdog = False
            msg = (
                f"TX watchdog: exceeded {self._last_watchdog_duration_s:.0f} s "
                "— rig unkeyed automatically"
            )
            self._tx_panel.set_status(msg)
            self.statusBar().showMessage(msg)
        else:
            if self._last_tx_was_test_tone:
                self._last_tx_was_test_tone = False
                self._tx_panel.set_status("Test tone stopped.")
            else:
                self._tx_panel.set_status("Transmission aborted.")
            self.statusBar().showMessage("Ready")
        self._maybe_unlock_rig_controls()
        self._schedule_rx_resume()

    @Slot(str)
    def _on_tx_error(self, message: str) -> None:
        self._last_tx_was_test_tone = False
        # v0.2.8: same reasoning as ``_on_tx_aborted`` — a failed TX
        # must not leak into the next successful one's auto-save.
        self._last_tx_image = None
        self._last_tx_mode = None
        self._tx_panel.set_transmitting(False)
        self._tx_panel.set_status(f"Error: {message}")
        self.statusBar().showMessage(message, 8000)
        self._tx_error_pending = True
        # v0.6.14 audit T-M1: NOT a terminal signal — the worker may still
        # be retrying the unkey.  Disconnect stays locked until
        # ``transmission_finished`` (see _maybe_unlock_rig_controls), and
        # RX stays gated until then too: resuming RX here decoded whatever
        # the receiver heard while the rig was still keyed.
        self._maybe_unlock_rig_controls()

    @Slot(str)
    def _on_rig_not_transmitting(self, message: str) -> None:
        """The rig says it's receiving while we transmit: tell the operator."""
        self._tx_panel.set_status(message)
        self.statusBar().showMessage(message, 15000)

    # === RX slots ===

    @Slot(bool)
    def _on_capture_requested(self, start: bool) -> None:
        """Translate the panel's Start/Stop toggle into worker calls.

        Emission goes via the private ``_request_start_capture`` /
        ``_request_stop_capture`` signals so the audio-worker slots
        actually run on the audio worker thread (queued connection)
        rather than on the GUI thread.

        On start, the audio capture is deferred until the RxWorker's
        ``reset_done`` fires (OP-05): emitting ``_request_rx_reset`` and
        ``_request_start_capture`` simultaneously from the GUI thread
        races on two different worker threads, and a pre-queued chunk
        from an already-warm device can reach ``feed_chunk`` before the
        reset slot runs.  The one-shot ``reset_done → start_capture``
        connection sequences the two steps deterministically.

        This is the user's own Start/Stop, so it takes over from any RX
        auto-resume in progress.
        """
        self._cancel_audio_recovery()
        if start:
            self._begin_capture()
        else:
            # Cancel any in-flight decode before stopping audio so the tail
            # flush triggered by audio_worker.stopped doesn't block the worker
            # thread for several seconds on a large buffer.
            self._rx_worker.request_cancel()
            self._request_stop_capture.emit()

    def _begin_capture(self) -> None:
        """Start capture: the Start button, and each RX auto-resume attempt."""
        # Clear any stale device-loss / stream-error state from the
        # previous session so _on_rx_started and _on_rx_stopped behave
        # correctly for this new attempt.
        self._last_rx_disconnect_msg = ""
        self._last_rx_audio_error_msg = ""
        # Defensive: if _on_rx_started never fired (e.g. stream-open
        # failed last time), the suppress flag may still be True.
        # Clear it here so the next status updates are visible.
        self._suppress_rx_status_updates = False
        # Reset the decoder + sample counter so each new capture session
        # starts from zero rather than accumulating across stop/restart
        # cycles (bug R-1: counter climbed past 127s with no image).
        # Defer the start-capture request until reset_done arrives so
        # the two worker threads are ordered correctly (OP-05).
        #
        # Arm the one-shot: reset_done is connected once, at
        # construction, to a real slot on this window, so it lands on
        # the GUI thread.  The flag makes it one-shot without the
        # connect/disconnect dance a closure needed — and without the
        # H7 failure where a second click before the first reset
        # completed left two closures connected and started capture
        # twice ("already running").
        self._start_capture_armed = True
        # v0.6.14 audit UI-M2: apply a sample-rate change deferred while
        # the previous stream ran.  Emitted before the reset so both land
        # on the RX thread, in order, ahead of the first chunk.
        self._sync_rx_sample_rate()
        self._request_rx_reset.emit()

    # --- RX auto-resume after a device loss (2026-10 stability audit) -----

    def _schedule_audio_recovery(self) -> None:
        """Arm the next attempt to restart capture, with back-off."""
        delays = _AUDIO_RECOVERY_DELAYS_S
        delay = delays[min(self._audio_recovery_attempt, len(delays) - 1)]
        self._audio_recovery_attempt += 1
        reason = self._audio_recovery_reason or "Audio input lost."
        msg = f"{reason} Retrying in {delay} s (attempt {self._audio_recovery_attempt})."
        self._rx_panel.set_status(msg)
        self.statusBar().showMessage(msg)
        self._audio_recovery_timer.start(delay * 1000)

    @Slot()
    def _attempt_audio_recovery(self) -> None:
        if not self._audio_recovery_active or self._closing or self._capture_running:
            return
        # Starting capture resets the decoder, which would lift the RX gate
        # while a TX is on the air.  Wait for the TX to end instead.
        if not self._tx_worker.wait_for_idle(timeout=0):
            self._audio_recovery_timer.start(5_000)
            return
        n = self._audio_recovery_attempt
        if n <= len(_AUDIO_RECOVERY_DELAYS_S) or n % 10 == 0:
            _log.info("RX audio recovery: attempt %d to restart capture", n)
        self._input_device_needs_relookup = True  # USB re-plug renumbers devices
        self._tx_worker.mark_output_device_stale()  # ...TX's index too
        self._begin_capture()
        # Success shows up as _on_rx_started.  A failure arrives as
        # error + stopped, and _on_rx_stopped schedules the next attempt.

    def _cancel_audio_recovery(self) -> None:
        self._audio_recovery_timer.stop()
        self._audio_recovery_active = False
        self._audio_recovery_attempt = 0
        self._audio_recovery_reason = ""

    @Slot()
    def _start_capture_after_reset(self) -> None:
        """``reset_done`` → start capture, on the GUI thread.

        Connected queued at construction, so this runs on the GUI thread
        however the RxWorker emitted it.  It used to be a bare closure,
        which PySide invokes directly in the emitting thread — i.e. the RX
        decode thread — where ``sd.query_devices()`` is a process-global
        PortAudio read that can run concurrently with the audio worker's
        own ``_pa_reset``, and where ``_input_device`` was being written
        while the GUI thread read it.

        Ignored unless a caller armed it, so an unrelated ``reset()`` (the
        Clear button, or the decoder's own watchdog) can't start capture.
        """
        if not self._start_capture_armed:
            return
        self._start_capture_armed = False
        # Re-enumerate only when the device is known to have changed
        # (_on_audio_device_lost sets the flag): sd.query_devices() can
        # block for 50-500 ms on macOS Core Audio after a USB event.
        if self._input_device_needs_relookup and self._config.audio_input_device:
            fresh = find_input_device_by_name(
                self._config.audio_input_device,
                host_api=self._config.audio_input_host_api or None,
            )
            if fresh is not None:
                self._input_device = fresh
            self._input_device_needs_relookup = False
        self._request_start_capture.emit(
            self._input_device, self._config.sample_rate, DEFAULT_BLOCKSIZE
        )

    @Slot()
    def _on_rx_started(self) -> None:
        if self._last_rx_disconnect_msg:
            # stream_error arrived at the GUI before this started signal —
            # the stream opened and immediately closed due to device loss.
            # Don't let this late started clobber the disconnect message.
            return
        self._capture_running = True
        self._suppress_rx_status_updates = False
        self._rx_panel.set_capturing(True)
        if self._audio_recovery_active:
            _log.info(
                "RX audio recovered after %d attempt(s)", self._audio_recovery_attempt
            )
            self._cancel_audio_recovery()
            self.statusBar().showMessage("Audio input recovered — capturing")
            return
        self.statusBar().showMessage("Capturing")

    @Slot()
    def _on_rx_stopped(self) -> None:
        self._capture_running = False
        self._suppress_rx_status_updates = True
        self._rx_panel.set_capturing(False)
        # No more audio chunks are coming — drop the input meter to silence.
        self._level_strip.reset_level()
        if self._last_rx_disconnect_msg:
            msg = self._last_rx_disconnect_msg
            self._last_rx_disconnect_msg = ""
            self._rx_panel.set_status(msg)
            self.statusBar().showMessage(msg)
        elif self._last_rx_audio_error_msg:
            # stream-open failed: keep the error visible instead of
            # overwriting with "Not listening…"
            msg = self._last_rx_audio_error_msg
            self._last_rx_audio_error_msg = ""
            self._rx_panel.set_status(msg)
            self.statusBar().showMessage(msg, 5000)
        else:
            self._rx_panel.set_status("Not listening — click Start to begin.")
            self.statusBar().showMessage("Ready")
        if self._audio_recovery_active and not self._closing:
            self._schedule_audio_recovery()

    @Slot(str)
    def _on_audio_device_lost(self, message: str) -> None:
        """Device-loss path: store message so _on_rx_stopped can re-show it."""
        self._last_rx_disconnect_msg = message
        self._suppress_rx_status_updates = True
        self._rx_panel.set_status(message)
        self.statusBar().showMessage(message)  # sticky — no timeout
        # M16: USB replug typically reassigns PortAudio device indices.
        # Signal _start_once that it must re-resolve the saved device
        # name on the next capture start.
        self._input_device_needs_relookup = True
        # Same for TX: re-resolve the output device before the next key-up
        # (v0.6.14 audit T-M5 — only after a loss, not on every TX).
        self._tx_worker.mark_output_device_stale()
        # An involuntary loss: keep trying to restart capture once the
        # stream has stopped (_on_rx_stopped), rather than waiting for
        # someone to click Start.
        if not self._closing:
            if not self._audio_recovery_active:
                self._audio_recovery_reason = message
            self._audio_recovery_active = True

    @Slot(str)
    def _on_rx_status_update(self, text: str) -> None:
        """Gate for RxWorker.status_update — suppressed when capture is idle.

        RxWorker emits "Listening… Xs buffered, waiting for signal." on a
        periodic timer.  Without this gate, those updates arrive at the GUI
        *after* _on_rx_stopped and overwrite the "Not listening" / disconnect
        messages that _on_rx_stopped just set.
        """
        if not self._suppress_rx_status_updates:
            self._rx_panel.set_status(text)

    @Slot()
    def _on_rx_clear(self) -> None:
        # Cancel any in-flight decode immediately (thread-safe flag set)
        # before the queued reset() slot clears the buffer on the worker thread.
        self._rx_worker.request_cancel()
        self._request_rx_reset.emit()
        self._rx_panel.set_status("Cleared — waiting for VIS header.")

    def _build_save_context(
        self, mode: object, direction: str
    ) -> TokenContext:
        """Build a :class:`TokenContext` from the current config + runtime.

        Centralised so RX auto-save, TX auto-save, and the manual save
        path all resolve the same token vocabulary against the same
        fixture-friendly clock.  ``mode`` may arrive as either a
        :class:`Mode` enum or a bare ``str`` (Qt unwraps ``StrEnum``
        through queued signals), so we normalise it here.
        """
        mode_name = mode.value if isinstance(mode, Mode) else str(mode)
        return TokenContext(
            callsign=self._config.callsign or "",
            mode=mode_name,
            direction=direction,  # type: ignore[arg-type]
            now_utc=datetime.datetime.now(datetime.UTC),
        )

    def _autosave_image(
        self,
        image: PILImage,
        mode: object,
        direction: str,
        *,
        status_verb: str = "Auto-saved",
    ) -> Path | None:
        """Resolve the filename template and write ``image`` to disk.

        Returns the saved path on success, ``None`` on failure.  Shared by
        the RX and TX auto-save call sites so both consume the same
        ``autosave_filename_pattern`` and ``autosave_file_format``
        config fields.

        2026-10 stability audit:

        * The image is encoded in memory and written with
          ``atomic_write_bytes``.  PIL used to write straight to the final
          path, so a full disk left a truncated image in the gallery.
        * ``ValueError`` is caught as well as ``OSError``.  PIL raises it
          for an unknown or unsuitable format, and it used to escape the
          slot, skipping the logbook draft that follows.
        * Only the first failure in a streak opens a modal dialog.  Later
          ones go to the status bar and the log, until a save succeeds.  A
          full disk on an unattended station used to stack one dialog per
          decoded image, and nobody, including the remote page, could see
          or dismiss them.
        """
        from PIL import Image  # noqa: PLC0415

        save_dir = Path(self._config.images_save_dir)
        ctx = self._build_save_context(mode, direction)
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
            path = build_autosave_filename(
                self._config.autosave_filename_pattern,
                save_dir,
                ctx,
                file_format=self._config.autosave_file_format,
            )
            fmt = Image.registered_extensions().get(path.suffix.lower())
            if fmt is None:
                raise ValueError(f"unknown image format {path.suffix!r}")
            buf = io.BytesIO()
            image.save(buf, format=fmt)
            atomic_write_bytes(path, buf.getvalue())
        except (OSError, ValueError) as exc:
            _log.error("auto-save failed: %s", exc)
            if not self._autosave_failing:
                self._autosave_failing = True
                QMessageBox.warning(
                    self,
                    "Save failed",
                    f"{exc}\n\nFurther auto-save failures will appear in "
                    "the status bar until a save succeeds.",
                )
            else:
                self.statusBar().showMessage(f"Auto-save failed: {exc}", 10_000)
            return None
        self._autosave_failing = False
        self.statusBar().showMessage(f"{status_verb} {path.name}", 3000)
        return path

    @Slot(object, object, int, int)
    def _on_rx_audio_ready(
        self, audio: object, mode: object, vis_code: int, sample_rate: int
    ) -> None:
        """Buffer raw RX audio until the companion image_complete signal fires.

        ``rx_audio_ready`` is emitted just before ``image_complete`` in the
        same ``_dispatch`` call on the worker thread, so both signals arrive
        on the GUI thread in order — the audio is always buffered by the time
        ``_on_rx_image_complete`` runs.
        """
        self._pending_rx_audio = (audio, sample_rate, mode, vis_code)

    @Slot(object, object, int)
    def _on_rx_image_complete(
        self, image: object, mode: object, vis_code: int, *, offline: bool = False
    ) -> None:
        """Auto-save a newly decoded image, then draft a logbook entry.

        Fires for live RX, offline WAV decode (via the
        ``_on_offline_image_complete`` wrapper), and watchdog-truncated
        partial images alike — all of them are receptions worth
        logging, and the capture dialog costs one Esc to dismiss when
        they aren't (noise trigger, test decode).
        """
        # v0.6.14 audit: only a live completion takes the live recording,
        # and only when it's for the same transmission (mode and VIS).
        # Offline decodes never record audio, so they leave the slot alone.
        pending_audio: tuple | None = None
        if not offline:
            pending = self._pending_rx_audio
            self._pending_rx_audio = None
            if pending is not None and pending[2] == mode and pending[3] == vis_code:
                pending_audio = (pending[0], pending[1])

        pil_image: PILImage = image  # type: ignore[assignment]
        save_path: Path | None = None
        if self._config.auto_save:
            save_path = self._autosave_image(pil_image, mode, "RX")

        audio_path: Path | None = None
        if self._config.autosave_rx_audio and pending_audio is not None:
            audio_arr, sr = pending_audio
            fmt = self._config.rx_audio_format
            audio_path = self._save_rx_audio(
                audio_arr, mode, sr, fmt, alongside=save_path
            )

        # v0.6 (Phase 2): the decode finished — clear the live preview and
        # tell connected remote viewers.  ``gallery.new`` only fires when a
        # file was actually written (the browser fetches it from the
        # gallery), so it's gated on auto-save having produced a path.
        self._remote_service.set_live_image(None)
        if save_path is not None:
            self._remote_hub.publish({"type": "gallery.new"})
        self._remote_hub.publish({"type": "rx.complete", "mode": str(mode)})

        # Audit #3: a stop-flush can deliver one last image_complete
        # during closeEvent's shutdown drain.  The image auto-save
        # above still runs (data preservation, matches v0.3), but the
        # capture flow must not — the logbook store is being closed
        # and a dialog would outlive the window.
        if self._closing:
            return

        # v0.4: capture the reception in the logbook — gated, because
        # SSTV calling frequencies are party lines and most of what a
        # monitoring station decodes is other people's exchanges.
        # "Engaged" = the TX panel's ToCall is filled in (you're
        # working someone).  auto_log_qsos overrides the gate and
        # drafts everything silently.
        engaged = bool(self._tx_panel.get_qso_state().tocall.strip())
        prompt_mode = self._config.rx_capture_prompt
        if not self._logbook_coordinator.auto_log and (
            prompt_mode == "never" or (prompt_mode == "in_qso" and not engaged)
        ):
            self.statusBar().showMessage(
                "Image decoded — right-click it in the gallery to log a QSO", 5000
            )
            return
        # Audit #4: live RX stamps the rig-poll frequency cache (≤1 s
        # old, None with no rig) and the current clock.  An offline
        # file decode gets NO frequency (the rig's dial says nothing
        # about a recording) and the file's modified time — the best
        # available stand-in for when the signal was actually on the
        # air.
        time_utc: datetime.datetime | None = None
        frequency_hz = self._last_rig_freq_hz
        if offline:
            frequency_hz = None
            if self._offline_decode_source is not None:
                try:
                    time_utc = datetime.datetime.fromtimestamp(
                        self._offline_decode_source.stat().st_mtime,
                        tz=datetime.UTC,
                    )
                except OSError:
                    time_utc = None  # file vanished — fall back to now
        draft = self._logbook_coordinator.build_rx_draft(
            mode=mode,
            frequency_hz=frequency_hz,
            image_path=save_path,
            audio_path=audio_path,
            time_utc=time_utc,
        )
        self._capture_qso(draft, pil_image, mode, draft_when_busy=engaged)

    @Slot(object, object, int)
    def _on_offline_image_complete(
        self, image: object, mode: object, vis_code: int
    ) -> None:
        """Offline-decode completions → capture flow minus live-rig context.

        Separate slot (rather than ``sender()`` sniffing) so the
        offline path is explicit at the connect site and directly
        testable (audit #4).
        """
        self._on_rx_image_complete(image, mode, vis_code, offline=True)

    def _save_rx_audio(
        self,
        audio_f64: object,
        mode: object,
        sample_rate: int,
        fmt: str,
        *,
        alongside: Path | None = None,
    ) -> Path | None:
        """Write *audio_f64* (float64, [-1,1]) to an audio file.

        *fmt* is ``"wav"`` (stdlib, 16-bit PCM) or ``"flac"`` (soundfile,
        lossless compressed — ~40% smaller than WAV at no quality cost).
        Both are lossless; lossy formats are excluded because compression
        artefacts degrade SSTV re-decode quality.

        If *alongside* is a path to an already-saved image, the audio file
        is written next to it with the same stem. Otherwise a filename is
        resolved from the save-directory template.

        Returns the written path, or ``None`` when nothing was written
        (empty buffer or save failure) — v0.4 stores it on the QSO row.
        """
        arr: np.ndarray = np.asarray(audio_f64, dtype=np.float64)
        if arr.size == 0:
            return None

        fmt = fmt.lower().lstrip(".")
        if fmt not in ("wav", "flac"):
            fmt = "wav"

        def _fail(message: str) -> None:
            # v0.6.14 audit: follow _autosave_image — one modal per failure
            # streak, then the status bar.  A full disk on an unattended
            # station used to stack one dialog per decoded image.
            # getattr: tests call this unbound on a minimal stand-in.
            _log.error("RX audio save failed: %s", message)
            if not getattr(self, "_rx_audio_save_failing", False):
                self._rx_audio_save_failing = True
                QMessageBox.warning(
                    self,
                    "Audio save failed",
                    f"{message}\n\nFurther audio save failures will appear "
                    "in the status bar until a save succeeds.",
                )
            else:
                self.statusBar().showMessage(f"Audio save failed: {message}", 10_000)

        if alongside is not None:
            out_path = alongside.with_suffix(f".{fmt}")
        else:
            save_dir = Path(self._config.images_save_dir)
            ctx = self._build_save_context(mode, "RX")
            try:
                save_dir.mkdir(parents=True, exist_ok=True)
                out_path = build_autosave_filename(
                    self._config.autosave_filename_pattern,
                    save_dir,
                    ctx,
                    file_format=fmt,
                )
            except OSError as exc:
                _fail(str(exc))
                return None

        # v0.6.14 audit: encode in memory, then atomic_write_bytes, like the
        # image auto-save.  Writing straight to the final path left a
        # truncated WAV/FLAC beside the image on a full disk.  This also
        # keeps H-4 (audit 4.7/v0.2.9) intact: the path never reaches
        # wave/soundfile as a str, so non-ASCII Windows paths go through
        # pathlib's wide-char API.
        try:
            buf = io.BytesIO()
            if fmt == "wav":
                pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(sample_rate)
                    wf.writeframes(pcm.tobytes())
            else:
                import soundfile as sf  # noqa: PLC0415 — lazy optional dep
                sf.write(buf, arr, sample_rate, subtype="PCM_16", format="FLAC")
            atomic_write_bytes(out_path, buf.getvalue())
        except ImportError:
            _fail(flac_missing_text())
            return None
        except (OSError, RuntimeError, ValueError, wave.Error) as exc:
            # RuntimeError: soundfile's LibsndfileError used to escape the
            # slot (v0.6.14 audit).
            _fail(str(exc))
            return None
        self._rx_audio_save_failing = False
        self.statusBar().showMessage(f"Audio saved {out_path.name}", 3000)
        return out_path

    @Slot(object, object)
    def _on_rx_image_saved(self, image: object, mode: object) -> None:
        """Save a decoded image to disk.

        If auto-save is enabled, writes directly to the configured save
        directory using the filename template. Otherwise, opens a
        ``QFileDialog`` so the user can choose where to save — but the
        template-resolved name is pre-populated so the user still gets
        their configured convention as the default.
        """
        pil_image: PILImage = image  # type: ignore[assignment]

        if self._config.auto_save:
            self._autosave_image(pil_image, mode, "RX", status_verb="Saved")
            return

        # Manual save: seed the dialog with the template-resolved name so
        # the user's filename convention is honoured by default, but they
        # can still override it (and pick a different directory / format).
        save_dir = Path(self._config.images_save_dir)
        ctx = self._build_save_context(mode, "RX")
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
            suggested = build_autosave_filename(
                self._config.autosave_filename_pattern,
                save_dir,
                ctx,
                file_format=self._config.autosave_file_format,
            )
        except OSError:
            suggested = save_dir / f"sstv.{self._config.autosave_file_format}"
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save decoded image",
            str(suggested),
            "PNG (*.png);;JPEG (*.jpg *.jpeg);;All files (*)",
        )
        if path_str:
            # v0.6.14 audit: PIL raised ValueError for an unknown extension
            # and it escaped the slot; the write also went straight to the
            # final path.  No extension means PNG (the first filter);
            # encode in memory and replace atomically, like auto-save.
            from PIL import Image  # noqa: PLC0415

            path = Path(path_str)
            if not path.suffix:
                path = path.with_suffix(".png")
            try:
                fmt = Image.registered_extensions().get(path.suffix.lower())
                if fmt is None:
                    raise ValueError(f"unknown image format {path.suffix!r}")
                buf = io.BytesIO()
                pil_image.save(buf, format=fmt)
                atomic_write_bytes(path, buf.getvalue())
                self.statusBar().showMessage(f"Saved {path.name}", 3000)
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Save failed", str(exc))

    @Slot()
    def _on_save_shortcut(self) -> None:
        """Ctrl+S: save the most recent decoded image."""
        self._rx_panel.save_current_image()

    @Slot(str)
    def _on_rx_error(self, message: str) -> None:
        self._rx_panel.set_status(f"RX: {message}")
        self.statusBar().showMessage(message, 5000)

    @Slot(str, object)
    def _handle_worker_error(self, slot_name: str, exc: object) -> None:
        """Centralized worker-error sink (M4 audit follow-up).

        TxWorker / RxWorker emit ``error_occurred(slot_name, exc)`` for
        failures that previously got logged-and-swallowed.  Surfacing them
        through one slot means we get:

        * a single place to log the full traceback (via ``exc_info=True``)
        * a consistent status-bar message format
        * an obvious target for tests to assert against

        ``slot_name`` identifies the worker entry point that raised so the
        log is grep-able; ``exc`` is the live exception object so the log
        captures the type and message and traceback without the worker
        having to stringify them.
        """
        _log.error(
            "Worker error in %s: %s", slot_name, exc, exc_info=exc if isinstance(exc, BaseException) else None,
        )
        self.statusBar().showMessage(f"{slot_name}: {exc}", 5000)

    @Slot(str)
    def _on_rx_audio_error(self, message: str) -> None:
        """Audio-worker error slot that survives the _on_rx_stopped overwrite.

        When stream-open fails, InputStreamWorker emits error then stopped in
        the same event-loop cycle.  _on_rx_stopped would clobber the error
        message with "Not listening…" before the user sees it.  We store the
        message here so _on_rx_stopped can re-show it in its elif branch.
        """
        formatted = f"RX: {message}"
        if not self._capture_running:
            # start-time failure — preserve for _on_rx_stopped
            self._last_rx_audio_error_msg = formatted
        self._rx_panel.set_status(formatted)
        self.statusBar().showMessage(message, 5000)

    # === Rig connect / disconnect / poll ===

    @Slot()
    def _on_rig_connect(self) -> None:
        """Create a rig backend from the current config and start polling.

        Dispatches to either a Direct Serial backend or a rigctld TCP
        client depending on ``rig_connection_mode``. For rigctld, if
        ``auto_launch_rigctld`` is enabled and a radio model is configured,
        spawns rigctld automatically before connecting.
        """
        mode = self._config.rig_connection_mode

        # v0.6.14 audit UI-H2 / UI low: one connect attempt at a time.  A
        # timed-out attempt's thread can still be blocked in open(); a
        # second attempt started then had its state wiped by the first
        # thread's ``finished`` (stuck "Connecting…", leaked open port).
        # Likewise a double-click during the rigctld auto-launch delay.
        if self._connect_in_progress():
            self.statusBar().showMessage(
                "A previous connection attempt is still finishing — "
                "try again in a moment.", 5000,
            )
            return

        # OP-28: dispatch via RigConnectionMode rather than string literals
        # so a future enum rename can't silently break one of the three
        # call sites that used to carry bare strings.
        if mode == RigConnectionMode.MANUAL:
            # Shouldn't normally reach here, but handle gracefully
            self.statusBar().showMessage(
                "Rig mode set to Manual — configure a connection in Settings first.", 5000,
            )
            return

        if mode == RigConnectionMode.SERIAL:
            self._connect_serial()
        elif mode == RigConnectionMode.TCI:
            self._connect_tci()
        elif mode == RigConnectionMode.FLEX:
            self._connect_flex()
        else:
            self._connect_rigctld()

    def _connect_in_progress(self) -> bool:
        """True while the *current* connect attempt is live.

        v0.6.14 sweep: this used to also refuse while any connect thread
        was still running — so a timed-out attempt whose thread stayed
        blocked in ``open()`` (a wedged serial driver, a black-holed TCP
        connect) locked the operator out of Connect until it returned,
        possibly forever.  A timed-out / cancelled attempt is over: its
        late success is closed by ``_RigConnectRelay.on_succeeded``, its
        ``finished`` is ignored by the sender check in
        ``_on_connect_thread_finished``, and its objects are kept alive in
        ``_retired_connects`` until its thread exits.
        """
        if (
            self._pending_rigctld_connect is not None
            or self._deferred_connect_success is not None
        ):
            return True
        if self._connect_thread is None:
            return False
        cancel = self._connect_cancel
        return cancel is None or not cancel.is_set()

    def _defer_success_during_tx(
        self, on_success: Callable[[Rig], None]
    ) -> Callable[[Rig], None]:
        """Wrap a connect success handler so it never runs mid-TX.

        v0.6.14 sweep: a connect that completes while a transmission is
        dispatched or on the air (e.g. Send pressed during the rigctld
        auto-launch delay) used to adopt the rig immediately — swapping
        ``tx_worker.set_rig`` / ``set_tci_connection`` and the RX audio
        worker under a TX whose ``transmit`` slot may still be queued, and
        restarting the rig poll that TX suspends (OP-47).  Adoption now
        waits for ``_unlock_rig_controls`` (worker idle, unkey included).
        """

        def _guarded(rig: Rig) -> None:
            if self._tx_requests_in_flight > 0:
                _log.info("rig connected during TX — attaching it after the TX ends")
                self._deferred_connect_success = (rig, on_success)
                self.statusBar().showMessage(
                    "Rig connected — it will be attached when the current "
                    "transmission ends.", 5000,
                )
                return
            on_success(rig)

        return _guarded

    def _run_deferred_connect_success(self) -> None:
        pending = self._deferred_connect_success
        self._deferred_connect_success = None
        if pending is not None:
            rig, on_success = pending
            on_success(rig)

    def _retire_connect_attempt(self) -> None:
        """Park the current attempt's thread/worker/relay until it exits.

        v0.6.14 sweep: a timed-out attempt's thread may still be inside
        ``worker.run()``; dropping the Python refs would destroy the C++
        worker mid-run (crash) and the relay before a queued late success
        reaches it (port leak).  ``_on_connect_thread_finished`` releases
        the entry when that thread exits.
        """
        thread = self._connect_thread
        if thread is not None:
            self._retired_connects.append(
                (thread, self._connect_worker, self._connect_relay)
            )
        self._connect_thread = None
        self._connect_cancel = None
        self._connect_worker = None
        self._connect_relay = None
        if self._connect_timeout_timer is not None:
            self._connect_timeout_timer.stop()
            self._connect_timeout_timer = None

    def _start_rig_connect_thread(
        self,
        rig: Rig,
        on_success: Callable[[Rig], None],
        on_error: Callable[[str], None],
    ) -> None:
        """Spin up a one-shot QThread to run rig.open() + rig.ping().

        Results are delivered via ``_RigConnectRelay``, a QObject that lives
        on the GUI thread.  AutoConnection from the worker thread promotes to
        QueuedConnection automatically, so on_success/on_error always execute
        on the GUI event loop — never on the worker thread where widget
        mutations would be silently dropped on macOS.

        A ``_CONNECT_TIMEOUT_S`` QTimer fires on_error with a "timed out"
        message if the rig never responds.  The cancel event lets the caller
        (cancel button, timeout, closeEvent) suppress any late emit.
        """
        # v0.6.14 sweep: a timed-out attempt may still own a thread blocked
        # in open(); park it rather than dropping its refs.
        if self._connect_thread is not None:
            self._retire_connect_attempt()
        on_success = self._defer_success_during_tx(on_success)
        cancel = threading.Event()
        self._connect_cancel = cancel

        worker = _RigConnectWorker(rig, cancel)
        thread = QThread(self)
        thread.setObjectName("rig-connect-thread")
        self._connect_thread = thread
        # Keep a strong Python reference to the worker so CPython's reference
        # counting doesn't destroy it (and its signal connections) between
        # _start_rig_connect_thread returning and the thread actually starting.
        # PySide6 signal connections only hold a *weak* reference to the
        # receiver object; if the last strong ref drops, the C++ QObject is
        # deleted and thread.started → worker.run becomes a dead connection.
        self._connect_worker = worker

        timeout_timer = QTimer(self)
        timeout_timer.setSingleShot(True)
        self._connect_timeout_timer = timeout_timer

        # Relay lives on the GUI thread (no moveToThread).  AutoConnection
        # from the worker thread → QueuedConnection → slots run on GUI thread.
        relay = _RigConnectRelay(on_success, on_error, thread, timeout_timer, cancel)
        self._connect_relay = relay

        # Connect all signals BEFORE moveToThread.  AutoConnection re-evaluates
        # at emit time (Qt docs), so QueuedConnection is still used for
        # cross-thread emits after the move.  Connecting first is cleaner and
        # avoids a window where the thread is running but signals are unwired.
        thread.started.connect(worker.run)
        worker.succeeded.connect(relay.on_succeeded)
        worker.failed.connect(relay.on_failed)
        # Do NOT connect worker.deleteLater or relay.deleteLater here.
        # worker.deleteLater called from thread.finished (worker thread) posts
        # a DeferredDelete to the exiting thread; Qt processes it when the
        # thread exits — before _on_connect_thread_finished clears the Python
        # ref.  That races with CPython's refcount destructor and produces a
        # QObjectWrapper use-after-free.  Python GC via ref-clearing in
        # _on_connect_thread_finished is the sole owner; deleteLater is not
        # needed.  thread.deleteLater is safe because thread lives on the GUI
        # thread and its DeferredDelete processes on the GUI event loop.
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_connect_thread_finished)

        worker.moveToThread(thread)

        def _on_timeout() -> None:
            if not cancel.is_set():
                cancel.set()
                thread.quit()
                on_error(
                    "Connection timed out — check that your radio is "
                    "connected and powered on."
                )

        timeout_timer.timeout.connect(_on_timeout)

        thread.start()
        timeout_timer.start(int(self._CONNECT_TIMEOUT_S * 1000))

    @Slot()
    def _on_connect_thread_finished(self) -> None:
        """Clear connect-thread state when the thread exits normally."""
        thread = self._connect_thread
        # v0.6.14 audit UI-H2: only the *current* attempt's thread may
        # clear the shared state — a stale thread finishing late must not
        # wipe a newer attempt's worker/relay/timer.
        sender = self.sender()
        if isinstance(sender, QThread) and sender is not thread:
            # A retired attempt's thread exited: release its objects.
            for entry in [e for e in self._retired_connects if e[0] is sender]:
                self._retired_connects.remove(entry)
                try:
                    sender.started.disconnect(entry[1].run)  # type: ignore[union-attr]
                except (RuntimeError, TypeError, AttributeError):
                    pass
            return
        worker = self._connect_worker
        # Explicitly break thread.started → worker.run before releasing Python
        # refs.  This removes Qt's internal connection record (which holds a
        # ref to worker) so Qt doesn't touch the object after Python GC frees
        # it when we set self._connect_worker = None below.
        if thread is not None and worker is not None:
            try:
                thread.started.disconnect(worker.run)
            except (RuntimeError, TypeError):
                pass
        self._connect_thread = None
        self._connect_cancel = None
        self._connect_worker = None
        self._connect_relay = None
        if self._connect_timeout_timer is not None:
            self._connect_timeout_timer.stop()
            self._connect_timeout_timer = None

    @Slot()
    def _on_connect_cancel(self) -> None:
        """User clicked Cancel during a connect attempt."""
        self._abort_connect()
        self._radio_panel.set_connected(False)
        self.statusBar().showMessage("Connection cancelled.", 3000)

    def _abort_connect(self) -> None:
        """Cancel any in-flight connect attempt and wait for its thread to stop.

        Safe to call when no connect is in flight (all refs will be None).
        Called from closeEvent to prevent QThread::~QThread() fatal() when
        the window is destroyed while the worker is still blocking in open().
        Uses objectName to find *all* lingering connect threads, handling the
        edge case where a timeout fired and the user started a second attempt
        before the first thread finished its blocking C call.
        """
        cancel = self._connect_cancel
        self._pending_rigctld_connect = None  # cancels a pending auto-launch connect
        # v0.6.14 sweep: park (not drop) the worker/relay — the thread may
        # still be inside worker.run(), and the relay must stay alive to
        # close a late success.  Released when the thread's finished fires.
        self._retire_connect_attempt()  # also stops the timeout timer
        if cancel is not None:
            cancel.set()
        # v0.6.14 sweep: a connect that succeeded mid-TX and is waiting to
        # be adopted is abandoned too — close it so the port doesn't leak.
        deferred = self._deferred_connect_success
        self._deferred_connect_success = None
        if deferred is not None:
            try:
                deferred[0].close()
            except Exception:  # noqa: BLE001 — abandoned; never raise
                pass

        for thread in self.findChildren(QThread):
            if thread.objectName() == "rig-connect-thread" and thread.isRunning():
                thread.quit()
                if not thread.wait(2000):
                    # Blocked in rig.open() (a serial open or TCP connect).
                    # Detach rather than terminate(): see
                    # _DETACHED_AT_SHUTDOWN.
                    worker = next(
                        (w for t, w, _r in self._retired_connects if t is thread),
                        None,
                    )
                    _detach_running_thread(thread, worker, "rig connect thread")

    def _connect_serial(self) -> None:
        """Create a direct serial rig backend and start polling.

        OP2-02: open() + ping() run on a background thread via
        ``_RigConnectWorker`` so the GUI never freezes for the CAT round-trip.
        """
        port = self._config.rig_serial_port
        if not port:
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                "No serial port configured — open Settings > Radio.", 5000,
            )
            return

        try:
            rig = create_serial_rig(
                protocol=self._config.rig_serial_protocol,
                port=port,
                baud_rate=self._config.rig_baud_rate,
                ci_v_address=self._config.rig_civ_address,
                ptt_line=self._config.rig_ptt_line,
                kenwood_rts_high=self._config.rig_kenwood_rts_high,
            )
        except RigError as exc:
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                f"Serial connection failed on {port} — {exc}", 5000,
            )
            return
        except Exception as exc:  # noqa: BLE001
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(f"Serial connection failed: {exc}", 5000)
            return

        protocol = self._config.rig_serial_protocol
        self._radio_panel.set_connecting()
        self.statusBar().showMessage(
            f"Connecting via {protocol} on {port}…"
        )

        def _on_success(connected_rig: Rig) -> None:
            if not self.isVisible():
                try:
                    connected_rig.close()
                except RigError:
                    pass
                return
            self._rig = connected_rig
            self._tx_worker.set_rig(connected_rig)
            self._rig_poll_worker.set_rig(connected_rig)
            self._radio_panel.set_connected(True)
            self._rig_poll_timer.start()
            self.statusBar().showMessage(
                f"Connected via {protocol} on {port}", 3000,
            )

        def _on_error(message: str) -> None:
            if not self.isVisible():
                return
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                f"Serial connection failed on {port} — {message}", 5000,
            )

        self._start_rig_connect_thread(rig, _on_success, _on_error)

    def _connect_rigctld(self) -> None:
        """Create a RigctldClient and start polling, optionally launching rigctld."""
        host = self._config.rigctld_host
        port = self._config.rigctld_port

        # Auto-launch rigctld if configured
        if (
            self._config.auto_launch_rigctld
            and self._config.rig_model_id > 0
            and self._rigctld_proc is None
        ):
            # OP-13: reject leading-dash values so a hand-edited config
            # can't slip an arbitrary rigctld flag into the argv.
            if not is_safe_rigctld_arg(self._config.rig_serial_port):
                self.statusBar().showMessage(
                    f"Refusing to launch rigctld with unsafe serial port "
                    f"{self._config.rig_serial_port!r} — "
                    "edit Settings → Radio → Serial port.",
                    8000,
                )
                return
            try:
                # v0.6.14 audit UI-H1: the shared launcher — PATH-only
                # absolute executable, start_new_session (OP2-14), and the
                # stderr drain (v0.4.0 audit high #2) every launch needs.
                self._rigctld_proc = launch_rigctld(
                    self._config.rig_model_id,
                    port,
                    self._config.rig_serial_port,
                    self._config.rig_baud_rate,
                    serial_conf_from(self._config),
                )
            except FileNotFoundError:
                self.statusBar().showMessage(
                    "rigctld not found — install Hamlib, or switch to Direct Serial in Settings", 5000,
                )
                return
            except Exception as exc:  # noqa: BLE001
                self.statusBar().showMessage(f"Failed to launch rigctld: {exc}", 5000)
                return
            # Give rigctld 500 ms to bind the port without freezing the GUI.
            # Show "Connecting…" (with Cancel) from now, and tie the delayed
            # connect to a token so Cancel / a second click can't race it.
            self._radio_panel.set_connecting()
            token = object()
            self._pending_rigctld_connect = token
            QTimer.singleShot(
                500, lambda: self._finish_pending_rigctld_connect(token, host, port)
            )
            return

        self._finish_rigctld_connect(host, port)

    def _finish_pending_rigctld_connect(self, token: object, host: str, port: int) -> None:
        if self._pending_rigctld_connect is not token:
            return  # cancelled (or superseded) during the launch delay
        self._pending_rigctld_connect = None
        self._finish_rigctld_connect(host, port)

    def _finish_rigctld_connect(self, host: str, port: int) -> None:
        """Attempt the actual socket connection to rigctld.

        Called either immediately (no auto-launch) or after a 500 ms
        ``QTimer.singleShot`` delay when rigctld was just spawned.

        OP2-02: client.open() + ping() are pushed to a background thread so
        the GUI is never frozen for the TCP connect + CAT round-trip.
        OP2-09: guard against post-close firing from the 500 ms singleShot.
        """
        if not self.isVisible():
            return
        client = RigctldClient(
            host=host, port=port, ptt_type=self._config.rigctld_ptt_type
        )
        self._radio_panel.set_connecting()
        self.statusBar().showMessage(f"Connecting to rigctld at {host}:{port}…")

        def _on_success(connected_rig: Rig) -> None:
            if not self.isVisible():
                try:
                    connected_rig.close()
                except RigError:
                    pass
                return
            self._rig = connected_rig
            self._tx_worker.set_rig(connected_rig)
            self._rig_poll_worker.set_rig(connected_rig)
            self._radio_panel.set_connected(True)
            self._rig_poll_timer.start()
            self.statusBar().showMessage(
                f"Connected to rigctld at {host}:{port}", 3000,
            )

        def _on_error(message: str) -> None:
            if not self.isVisible():
                return
            # v0.4.0 audit medium #9: if the rigctld we auto-launched
            # died at startup (wrong -m model, serial port held by
            # another program), keeping the dead Popen in
            # ``_rigctld_proc`` made the ``is None`` guard skip
            # auto-launch on every retry — the connection was
            # unrecoverable without restarting the app, even after the
            # user fixed the root cause.  ``poll()`` also reaps the
            # zombie.  A still-running daemon is left alone: the retry
            # will dial it again.
            proc = self._rigctld_proc
            if proc is not None and proc.poll() is not None:
                _log.warning(
                    "auto-launched rigctld exited with code %s — clearing "
                    "so the next Connect can respawn it",
                    proc.returncode,
                )
                self._rigctld_proc = None
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                f"Could not connect to rigctld at {host}:{port} — {message}",
                5000,
            )

        self._start_rig_connect_thread(client, _on_success, _on_error)

    def _connect_tci(self) -> None:
        """Create a TciRig + TciInputStreamWorker and start audio + CAT."""
        from open_sstv.radio.tci import TciRig

        host = self._config.tci_host
        port = self._config.tci_port
        rig = TciRig(host, port)

        self._radio_panel.set_connecting()
        self.statusBar().showMessage(f"Connecting to TCI server at {host}:{port}…")

        def _on_success(connected_rig: object) -> None:
            if not self.isVisible():
                try:
                    connected_rig.close()  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    pass
                return
            self._rig = connected_rig  # type: ignore[assignment]
            self._tx_worker.set_rig(connected_rig)  # type: ignore[arg-type]
            self._tx_worker.set_tci_connection(connected_rig.connection)  # type: ignore[union-attr]
            self._rig_poll_worker.set_rig(connected_rig)  # type: ignore[arg-type]
            # Hot-swap the audio worker to the TCI input stream.
            tci_audio = TciInputStreamWorker(connected_rig)
            self._swap_audio_worker(tci_audio)
            self._radio_panel.set_connected(True)
            self._rig_poll_timer.start()
            self.statusBar().showMessage(
                f"Connected to TCI at {host}:{port}", 3000
            )

        def _on_error(message: str) -> None:
            if not self.isVisible():
                return
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                f"TCI connection failed at {host}:{port} — {message}", 5000
            )

        self._start_rig_connect_thread(rig, _on_success, _on_error)

    def _connect_flex(self) -> None:
        """Connect a FlexRadio directly over the SmartSDR TCP API.

        Unlike TCI this is CAT only — the Flex's audio still arrives via
        DAX (or any sound device), so the audio worker is left alone.
        """
        from open_sstv.radio.flex import FlexRig

        host = self._config.flex_host.strip()
        port = self._config.flex_port
        slice_index = self._config.flex_slice
        if not host:
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                "No FlexRadio address configured — set it in Settings → Radio.",
                5000,
            )
            return

        rig = FlexRig(host, port, slice_index=slice_index)
        self._radio_panel.set_connecting()
        self.statusBar().showMessage(f"Connecting to FlexRadio at {host}:{port}…")

        def _on_success(connected_rig: object) -> None:
            if not self.isVisible():
                try:
                    connected_rig.close()  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    pass
                return
            self._rig = connected_rig  # type: ignore[assignment]
            self._tx_worker.set_rig(connected_rig)  # type: ignore[arg-type]
            self._rig_poll_worker.set_rig(connected_rig)  # type: ignore[arg-type]
            self._radio_panel.set_connected(True)
            self._rig_poll_timer.start()
            self.statusBar().showMessage(
                f"Connected to FlexRadio at {host}:{port} (slice {slice_index})",
                3000,
            )

        def _on_error(message: str) -> None:
            if not self.isVisible():
                return
            self._radio_panel.set_connection_error()
            self.statusBar().showMessage(
                f"FlexRadio connection failed at {host}:{port} — {message}", 5000
            )

        self._start_rig_connect_thread(rig, _on_success, _on_error)

    def _stop_audio_worker_bounded(self, worker: object, timeout_ms: int) -> bool:
        """Run *worker*'s ``stop()`` on its own thread; wait at most
        *timeout_ms* for it to finish.  Returns ``False`` on timeout.

        H8: BlockingQueuedConnection would freeze the GUI forever if
        stream.stop()/close() hangs, so this posts ``stop`` queued and
        pumps a nested event loop until the worker acknowledges or the
        timer fires.  Queued signals (and other housekeeping slots) keep
        running meanwhile.

        v0.6.14 audit UI-M6: the acknowledgement is ``stop_finished``,
        which every ``stop()`` call emits.  Waiting on ``stopped`` (only
        emitted when a stream was running) made every swap or quit with
        capture idle sit out the whole budget and then log a false "wedged
        worker" warning.  ``stop_finished`` also stays correct if a start
        is still queued ahead of the stop: the queue is FIFO, so the
        acknowledgement comes only after that stream has been stopped.
        """
        done_signal = getattr(worker, "stop_finished", None)
        if done_signal is None:  # duck-typed worker without the ack
            done_signal = worker.stopped  # type: ignore[attr-defined]
        done = threading.Event()

        def _on_done() -> None:
            done.set()

        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        # ``_on_done`` is direct: it only sets a thread-safe Event, and it has
        # to run before the queued ``loop.quit`` is posted.  When both were
        # queued, the loop could end first and a worker that had stopped was
        # reported as wedged.
        for slot, kind in (
            (_on_done, Qt.ConnectionType.DirectConnection),
            (loop.quit, Qt.ConnectionType.QueuedConnection),
        ):
            try:
                done_signal.connect(slot, kind)
            except Exception:  # noqa: BLE001 — worker already deleted
                pass
        QMetaObject.invokeMethod(
            worker,  # type: ignore[arg-type]
            "stop",
            Qt.ConnectionType.QueuedConnection,
        )
        timer.start(timeout_ms)
        if not done.is_set():
            loop.exec()
        timer.stop()
        for slot in (_on_done, loop.quit):
            try:
                done_signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        return done.is_set()

    def _swap_audio_worker(self, new_worker: object) -> None:
        """Hot-swap the audio input worker on the audio thread.

        Stops the current worker cleanly, disconnects its signals, moves the
        new worker to the audio thread, wires the same signal set, and
        re-starts capture if it was already running.

        Two correctness requirements drive the implementation:

        **C1 — stop before teardown.**  Simply calling ``deleteLater()`` on
        the old worker without first stopping it leaves the TCI subscription
        alive (``audio_stop:0;`` never reaches the server) and leaks the
        PortAudio stream.  ``QMetaObject.invokeMethod`` with
        ``BlockingQueuedConnection`` runs the ``stop`` slot on the audio
        thread and blocks the GUI thread until it completes, so the worker
        is fully quiesced before we touch its signal connections.

        **C2 — restore capture state.**  If RX was active when the swap was
        triggered (TCI connect/disconnect while capturing), the new worker
        must be started immediately after wiring so the user sees no
        interruption.  We snapshot ``_capture_running`` before teardown and
        re-emit ``_request_start_capture`` on the new worker afterward.
        """
        old = self._audio_worker

        # C1: stop the old worker on its own thread before disconnecting,
        # so the PortAudio stream and any TCI subscription are torn down
        # cleanly (audio_stop:0; reaches the server, stream.close() runs).
        #
        # H8: BlockingQueuedConnection would freeze the GUI forever if
        # stream.stop()/close() hangs — a known macOS Core Audio behaviour
        # after USB device removal.  Use a bounded wait instead: post the
        # stop() slot via QueuedConnection and pump the GUI event loop
        # until either the worker emits ``stopped`` or _SWAP_STOP_TIMEOUT_S
        # elapses.  On timeout we proceed with teardown anyway — the
        # wedged worker will leak its stream until process exit, but the
        # GUI doesn't hang and the user keeps control of the app.
        was_capturing = self._capture_running

        _SWAP_STOP_TIMEOUT_MS = 2000  # 2 s is generous for any real stop
        if not self._stop_audio_worker_bounded(old, _SWAP_STOP_TIMEOUT_MS):
            _log.warning(
                "Audio worker stop() did not complete within %d ms — "
                "proceeding with teardown; the wedged worker will leak "
                "its stream until process exit, but the GUI stays "
                "responsive.",
                _SWAP_STOP_TIMEOUT_MS,
            )

        # Disconnect old worker from consumers.
        for signal, slot in (
            (old.chunk_ready, self._rx_worker.feed_chunk),
            (old.stopped, self._rx_worker.flush),
            (old.started, self._on_rx_started),
            (old.stopped, self._on_rx_stopped),
            (old.error, self._on_rx_audio_error),
            (old.stream_error, self._on_audio_device_lost),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

        # Wire the new worker.
        new = new_worker  # type: ignore[assignment]
        new.moveToThread(self._audio_thread)
        new.chunk_ready.connect(self._rx_worker.feed_chunk)
        new.stopped.connect(self._rx_worker.flush)
        new.started.connect(self._on_rx_started)
        new.stopped.connect(self._on_rx_stopped)
        new.error.connect(self._on_rx_audio_error)
        new.stream_error.connect(self._on_audio_device_lost)
        if isinstance(new, TciInputStreamWorker):
            # Straight to the RX worker, from the same thread as
            # ``chunk_ready``, so the decoder switches rate exactly between
            # the last old-rate chunk and the first new-rate one.
            new.sample_rate_changed.connect(self._rx_worker.set_sample_rate)
            new.sample_rate_changed.connect(self._on_tci_sample_rate_changed)

        # Reconnect the dispatch signals to the new worker.
        self._request_start_capture.disconnect()
        self._request_stop_capture.disconnect()
        self._request_start_capture.connect(new.start)
        self._request_stop_capture.connect(new.stop)

        self._audio_worker = new  # type: ignore[assignment]

        # Schedule old worker deletion on the audio thread.
        try:
            old.deleteLater()
        except Exception:  # noqa: BLE001
            pass

        # H1: clear the RX decoder's accumulated state before the new
        # audio source starts feeding chunks.  PortAudio and TCI samples
        # have different clock domains; concatenating them through the
        # incremental decoder's _scratch / _total_samples / half-buffered
        # VIS would almost guarantee a corrupted first decode after a
        # hot-swap.  reset() is idempotent and safe to call when the
        # decoder is already idle.
        # RxWorker lives on the RX decode thread, so reset() must be asked
        # for, not called: the audio worker's ``stopped`` fans out to both
        # ``_rx_worker.flush`` (queued, RX thread) and this loop's quit
        # (GUI), so calling reset() directly here mutated the decoder's
        # buffers while a flush was still decoding on the other thread —
        # and, if no chunk had been fed yet, created the RX watchdog QTimer
        # with GUI affinity, after which Qt refuses to stop it from the
        # worker ("Timers cannot be stopped from another thread").
        #
        # C2: if capture was running before the swap, restart it — arming
        # the same one-shot _set_capture uses, so start_capture is ordered
        # after the reset instead of racing it on a second worker thread.
        self._start_capture_armed = bool(was_capturing)
        # The new source may run at a different rate (TCI dictates 48 kHz
        # whatever Settings says).  Rebuild the decoder before the reset.
        self._sync_rx_sample_rate()
        self._request_rx_reset.emit()

    # === Waterfall ===

    @Slot(bool)
    def _on_toggle_waterfall(self, checked: bool) -> None:
        """Show or hide the floating waterfall window."""
        if checked:
            if self._waterfall_window is None:
                self._waterfall_window = WaterfallWindow(self)
                # The rate the RX stream actually runs at (TCI dictates
                # its own), not the configured one.  v0.6.14 audit.
                self._waterfall_window.set_sample_rate(self._rx_decoder_rate)
                self._waterfall_window.closed.connect(
                    lambda: self._waterfall_action.setChecked(False)
                )
                self._waterfall_window.closed.connect(
                    lambda: self._set_waterfall_config(False)
                )
            self._waterfall_window.show()
            self._waterfall_window.raise_()
        else:
            if self._waterfall_window is not None:
                self._waterfall_window.hide()
        self._set_waterfall_config(checked)
        # Sender-side gate: skip cross-thread tx_audio_chunk signals when
        # the window is hidden so ~10 Hz signal overhead doesn't accumulate
        # across a multi-minute SSTV transmission.
        self._tx_worker.set_waterfall_active(checked)

    def _set_waterfall_config(self, visible: bool) -> None:
        """Persist the waterfall visibility — both in-memory and to TOML.

        H3: the View → Waterfall menu toggle previously only wrote to
        ``self._config`` in memory and ``closeEvent`` never called
        ``save_config()`` for that mutation, so a bare toggle was forgotten
        across restarts unless the user also opened (and OK'd) Settings.
        Saving here makes the menu toggle stick the same way Settings does.
        """
        self._config.show_waterfall = visible
        try:
            save_config(self._config)
        except Exception as exc:  # noqa: BLE001 — UI toggle never blocks
            _log.warning("Could not persist waterfall visibility: %s", exc)

    @Slot(object)
    def _on_rx_waterfall_chunk(self, chunk: object) -> None:
        # Drive the always-on input level meter.  ``chunk`` is the
        # post-input-gain audio RxWorker emits per feed_chunk (only while
        # capturing), so the meter reflects what the decoder actually sees.
        try:
            arr = np.asarray(chunk, dtype=np.float64)
            if arr.size:
                self._level_strip.set_input_level(float(np.abs(arr).max()))
        except (TypeError, ValueError):
            pass
        if self._waterfall_window is not None and self._waterfall_window.isVisible():
            self._waterfall_window.add_rx_column(chunk)

    @Slot(object)
    def _on_tx_waterfall_chunk(self, chunk: object) -> None:
        if self._waterfall_window is not None and self._waterfall_window.isVisible():
            self._waterfall_window.add_tx_column(chunk)

    @Slot()
    def _on_rig_disconnect(self) -> None:
        """Stop polling and tear down the rig link."""
        self._rig_poll_timer.stop()
        # v0.4: no rig → no trustworthy frequency for logbook drafts.
        self._last_rig_freq_hz = None
        old_rig = self._rig
        self._rig = ManualRig()
        self._tx_worker.set_rig(self._rig)
        self._tx_worker.set_tci_connection(None)
        self._rig_poll_worker.set_rig(self._rig)
        self._radio_panel.set_connected(False)
        # If we were using TCI, swap the audio worker back to PortAudio.
        if isinstance(self._audio_worker, TciInputStreamWorker):
            self._swap_audio_worker(InputStreamWorker())
        if not self._tx_worker.wait_for_idle(0.0) and not isinstance(old_rig, ManualRig):
            # v0.6.14 audit T-M1: a TX is still unwinding (e.g. retrying
            # its unkey) on this backend.  Closing it / killing rigctld now
            # destroys the unkey path — defer exactly like
            # _on_radio_disconnected; _unlock_rig_controls finishes it.
            self._deferred_rig_teardown = old_rig
        else:
            try:
                old_rig.close()
            except Exception:  # noqa: BLE001 — dead port raises OSError / termios.error
                _log.warning("rig close on disconnect failed", exc_info=True)
            # Stop rigctld if we launched it
            self._kill_rigctld()
        self.statusBar().showMessage("Rig disconnected.", 3000)

    @Slot()
    def _on_radio_disconnected(self) -> None:
        """USB unplug detected: stop polling and revert to disconnected state.

        Fired by ``_RigPollWorker`` after ``_POLL_FAIL_THRESHOLD`` consecutive
        poll failures.  Mirrors ``_on_rig_disconnect`` but shows a different
        status message so the user knows the disconnect was involuntary.
        """
        if isinstance(self._rig, ManualRig):
            return  # already disconnected — guard against a queued double-fire
        self._rig_poll_timer.stop()
        # v0.4: no rig → no trustworthy frequency for logbook drafts.
        self._last_rig_freq_hz = None
        old_rig = self._rig
        self._rig = ManualRig()
        self._tx_worker.set_rig(self._rig)
        self._tx_worker.set_tci_connection(None)
        self._rig_poll_worker.set_rig(self._rig)
        self._radio_panel.set_connected(False)
        # If we were using TCI, swap the audio worker back to PortAudio.
        if isinstance(self._audio_worker, TciInputStreamWorker):
            self._swap_audio_worker(InputStreamWorker())
        # Abort any in-flight TX immediately so audio doesn't continue
        # playing through Mac speakers after the USB device is gone.
        self._tx_worker.request_stop()
        if not self._tx_worker.wait_for_idle(0.0):
            # v0.4.0 audit high #1: a TX is still unwinding, and its
            # _unkey_with_retry is about to close/re-open THIS backend
            # to drop PTT.  Killing rigctld / closing the rig here
            # destroys that unkey path (rigctld dead before attempt 1;
            # serial close racing the retry's open→set_ptt) and can
            # leave the radio keyed after a recoverable glitch.  Defer:
            # the TX complete/abort handler finishes the teardown once
            # the worker reports idle.
            self._deferred_rig_teardown = old_rig
        else:
            self._kill_rigctld()
            try:
                old_rig.close()
            except Exception:  # noqa: BLE001 — dead port may raise termios.error
                pass
        self.statusBar().showMessage(
            "Radio disconnected — check USB connection", 8000
        )

    def _finish_deferred_rig_teardown(self) -> None:
        """Complete a rig teardown deferred by ``_on_radio_disconnected``.

        Called from the TX completion/abort handlers (which fire after
        ``_run_tx`` has fully unwound, unkey retries included) and from
        ``closeEvent`` after the worker threads join — whichever comes
        first.  No-op when nothing was deferred.
        """
        old_rig = self._deferred_rig_teardown
        if old_rig is None:
            return
        self._deferred_rig_teardown = None
        self._kill_rigctld()
        try:
            old_rig.close()
        except Exception:  # noqa: BLE001 — dead port may raise termios.error
            pass

    def _kill_rigctld(self) -> None:
        """Terminate any rigctld process we spawned.

        Defensive against a process that already exited on its own
        (e.g. rigctld rejected its CLI args and quit) — ``terminate()``
        / ``wait()`` / ``kill()`` can raise ``ProcessLookupError`` (POSIX)
        or generic ``OSError`` in that case.  We always clear
        ``_rigctld_proc`` so the next launch attempt starts fresh
        regardless of how the cleanup went (OP-19).
        """
        if self._rigctld_proc is None:
            return
        try:
            # Shared helper: terminate, escalate to kill(), and reap after
            # kill() (v0.4.0 audit low #14) so no zombie races a respawn.
            stop_rigctld(self._rigctld_proc)
        finally:
            self._rigctld_proc = None

    @Slot()
    def _on_rig_poll_tick(self) -> None:
        """1 Hz timer tick: queue a poll only if none is outstanding."""
        if self._rig_poll_worker.claim_poll():
            self._request_rig_poll.emit()

    @Slot()
    def _on_poll_error(self) -> None:
        """One failed poll (v0.6.14 audit UI-M1).

        Used to call ``set_connection_error`` directly, flipping the button
        to "Connect Rig" / "Connection lost" while the rig was still
        connected — and clicking it then *disconnected*.  A connected rig
        now only shows a degraded status; the 3-strike
        ``radio_disconnected`` path is what really disconnects.
        """
        if self._radio_panel.connected:
            self._radio_panel.set_link_degraded()
        else:
            self._radio_panel.set_connection_error()

    @Slot(int, str, int)
    def _on_poll_result(self, freq: int, mode_name: str, strength: int) -> None:
        """Receive a successful rig poll result from ``_RigPollWorker``.

        Called via queued connection from the poll worker thread; runs
        on the GUI thread. ``poll_error`` from the worker connects directly
        to ``_radio_panel.set_connection_error``.
        """
        # v0.4: cache for the logbook frequency snapshot (0 = ManualRig
        # placeholder, not a real reading).
        self._last_rig_freq_hz = freq if freq > 0 else None
        self._radio_panel.update_rig_status(freq, mode_name, strength)

    @Slot(int, str, int)
    def _on_tune_requested(self, freq_hz: int, mode: str, passband_hz: int) -> None:
        """Forward a band-plan tune request to the rig-poll thread.

        Shows a brief status-bar message on the GUI thread, then relays the
        command via ``_request_tune`` (a queued cross-thread signal) so the
        actual CAT write runs on the rig-poll thread alongside ``poll()``.

        The band-plan entry's *mode* is a plain ``"USB"``/``"LSB"``/``"FM"``
        literal; it's resolved through ``resolve_tune_mode`` against the
        user's "SSTV mode" policy (Settings → Radio) before being sent, so a
        "data" policy asks the rig for its data-mode variant instead of
        forcing plain USB/LSB: Yaesu ``DATA-U``/``DATA-L`` for Direct
        Serial, Hamlib ``PKTUSB``/``PKTLSB`` for rigctld, ``DIGU``/``DIGL``
        for TCI and FlexRadio.  Manual / PTT-only mode has no rig to set, so
        it sends the plain literal.  (TCI and Flex were added for #68.
        Before that they always got plain USB.)

        When the "data" policy actually produced a data-mode variant (the
        resolved string differs from the plain band-plan literal), the
        request is flagged *exact*: ``tune()`` must then switch the rig even
        though ``PKTUSB`` and ``USB`` share a sideband family, otherwise a
        user sitting on plain USB who picks "Data/Pkt" is never moved into
        it.  A "voice" tune stays family-matched so it preserves a data mode
        the operator dialled in themselves.
        """
        if freq_hz >= 1_000_000:
            freq_str = f"{freq_hz / 1_000_000:.3f} MHz"
        else:
            freq_str = f"{freq_hz / 1_000:.3f} kHz"
        voice_literal = mode
        if self._config.rig_connection_mode == RigConnectionMode.SERIAL:
            mode = resolve_tune_mode(
                mode, self._config.rig_serial_protocol, self._config.rig_tune_mode_policy
            )
        elif self._config.rig_connection_mode == RigConnectionMode.RIGCTLD:
            mode = resolve_tune_mode(
                mode, RIGCTLD_PROTOCOL, self._config.rig_tune_mode_policy
            )
        elif self._config.rig_connection_mode == RigConnectionMode.TCI:
            mode = resolve_tune_mode(
                mode, TCI_PROTOCOL, self._config.rig_tune_mode_policy
            )
        elif self._config.rig_connection_mode == RigConnectionMode.FLEX:
            mode = resolve_tune_mode(
                mode, FLEX_PROTOCOL, self._config.rig_tune_mode_policy
            )
        mode_is_exact = bool(mode) and mode != voice_literal
        self.statusBar().showMessage(f"Tuning to {freq_str} ({mode or 'mode unchanged'})…", 3000)
        self._request_tune.emit(freq_hz, mode, passband_hz, mode_is_exact)

    @Slot(str)
    def _on_tune_failed(self, reason: str) -> None:
        """Show a band-plan tune failure on the GUI thread.

        Connected to ``_RigPollWorker.tune_failed`` (cross-thread queued
        connection). Replaces the transient "Tuning to…" message — without
        this, a rejected frequency/mode change looked identical to success.
        """
        self.statusBar().showMessage(f"Tune failed: {reason}", 6000)

    # === lifecycle ===

    def _abort_offline_workers(self) -> None:
        """Drain any in-flight offline encode/decode threads before shutdown.

        Both offline worker QThreads are parented to MainWindow
        (``QThread(self)``), so if either is still running when the
        window's destructor walks its child list,
        ``QObjectPrivate::deleteChildren`` invokes ``~QThread()`` on a
        live thread and Qt aborts the process with
        ``QThread: Destroyed while thread is still running``.  The
        same can happen at Python interpreter shutdown via
        ``PySide::destroyQCoreApplication`` if any deferred-delete
        events for a recently-finished thread haven't been processed
        yet.

        Three-stage drain:

        1. ``thread.quit()`` to ask the worker thread's event loop to
           exit at the next opportunity.  No-op if the worker is
           mid-``encode()`` because the event loop is blocked on
           ``run()`` returning.
        2. ``thread.wait(timeout)`` — block the GUI thread briefly to
           let an in-flight encode/decode finish.  The result is
           discarded anyway (the window is closing), so this only buys
           a tidy exit.  It was 10 s per thread, which pushed the rest
           of shutdown back by up to 20 s; it's now 2 s.
        3. Detach a thread that's still running (see
           ``_DETACHED_AT_SHUTDOWN``).  This used to ``terminate()`` it,
           which can kill the thread while it holds the GIL and hang
           the whole process at exit (2026-10 stability audit).

        Same shape as the ``_abort_connect`` shutdown drain for the
        ``_RigConnectWorker``.  Safe to call when no worker is in
        flight (refs are already ``None``).
        """
        for attr_thread, attr_worker in (
            ("_offline_encode_thread", "_offline_encode_worker"),
            ("_offline_decode_thread", "_offline_decode_worker"),
        ):
            thread = getattr(self, attr_thread, None)
            if thread is None:
                continue
            try:
                thread.quit()
                if not thread.wait(2_000):
                    _detach_running_thread(
                        thread, getattr(self, attr_worker, None), attr_thread
                    )
            except RuntimeError:
                # Thread C++ object already destroyed (e.g. closeEvent
                # firing twice via aboutToQuit + the X button).
                pass
            setattr(self, attr_thread, None)
            setattr(self, attr_worker, None)

    def close_without_prompts(self) -> None:
        """Close because the app is quitting (signal, logout): never ask."""
        self._skip_close_prompts = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 — Qt API
        # closeEvent fires twice in ordinary use: once for the window's own
        # close, once from ``app.aboutToQuit`` (wired in app.py).  The first
        # pass stops the worker threads and deletes the worker QObjects, so
        # the second reaches freed C++ objects.  Individual statements below
        # carry ``except RuntimeError`` for this, but they cannot cover
        # everything — the disconnect loop resolves ``self._tx_worker`` while
        # building its iterable, outside the guard — and the error escaped as
        # a SystemError out of the Qt virtual override.  Nothing remains to
        # do on a second pass, so return before touching any of it.
        if self._teardown_complete:
            event.accept()
            return
        # Unsaved template edits get the same Save / Discard / Cancel prompt
        # as closing their editor.  Not once the app is already quitting
        # (``close_without_prompts``): it can't be cancelled then, and a
        # dialog would hold up the unkey below.
        if not self._skip_close_prompts and not self._tx_panel.close_editors():
            event.ignore()
            return
        # No more RX auto-resume attempts once shutdown starts.
        self._audio_recovery_timer.stop()
        self._audio_recovery_active = False

        # Audit #3: flag first.  The shutdown drain below can deliver
        # one final queued image_complete (stop-flush, RX watchdog);
        # the capture flow checks this and stands down instead of
        # opening dialogs / re-opening the logbook store mid-teardown.
        self._closing = True

        # Flush a pending debounced gain write so a slider nudge made just
        # before quitting isn't lost.
        if self._gain_persist_timer.isActive():
            self._gain_persist_timer.stop()
            self._persist_audio_gain()

        # v0.6 (Phase 3c): reclaim control first — unkeys any in-flight
        # remote TX and drops the lease.
        self._remote_control.reclaim_local()
        # 2026-10 audit: stop a *local* transmission now as well.  This used
        # to happen only after the remote-server stop (up to 7 s of joins),
        # the connect abort (2.5 s) and the offline-worker drain (20 s), so
        # quitting mid-TX could keep PTT keyed for half a minute.
        # request_stop() is thread-safe and returns at once.  The worker
        # unwinds and unkeys on its own thread while the rest of the
        # teardown runs, and wait_for_idle() further down confirms it.
        self._tx_worker.request_stop()
        # v0.6.14 audit T-L1: if the worker hasn't unwound within 0.5 s it
        # may be wedged — send PTT-off directly now rather than after the
        # remote-server / connect / offline-worker teardown below (which
        # could make the closing fallback run ~19 s late).  Daemon thread:
        # a dead-rig timeout can't hold the GUI; joined before rig.close().
        if not self._tx_worker.wait_for_idle(0.5):
            _log.warning(
                "closeEvent: TX still unwinding 0.5 s after stop — sending "
                "emergency PTT-off now"
            )
            self._close_unkey_thread = threading.Thread(
                target=self._tx_worker.emergency_unkey,
                name="sstv-app-emergency-unkey-early",
                daemon=True,
            )
            self._close_unkey_thread.start()
        self._stop_remote_server()

        # Abort any in-flight rig connect first — the QThread is a child of
        # this window and Qt calls fatal() if it is still running when the
        # parent is destroyed (OP2-02 regression fix).
        self._abort_connect()
        # Same reason for the offline encode/decode worker threads — they're
        # parented to MainWindow too, so a window-close mid-encode would
        # fatal() on ~QThread().  (v0.3.10 regression.)
        self._abort_offline_workers()

        # Stop rig polling first to avoid timer fires during teardown.
        self._rig_poll_timer.stop()

        # Disconnect inbound user signals first so a click that races
        # with shutdown can't queue fresh work onto a thread we're about
        # to tear down. Qt raises RuntimeError / TypeError if the
        # connection is already gone (e.g. closeEvent firing twice via
        # aboutToQuit + the X button), so we swallow both.
        for signal, slot in (
            (self._request_transmit, self._tx_worker.transmit),
            (self._request_test_tone, self._tx_worker.transmit_test_tone),
            (self._audio_worker.chunk_ready, self._rx_worker.feed_chunk),
        ):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

        # Abort any in-flight TX before tearing down the worker thread.
        # request_stop is explicitly thread-safe (threading.Event +
        # sounddevice.stop), so calling it from the UI thread is fine.
        self._tx_worker.request_stop()
        self.statusBar().showMessage("Closing…")
        # Give the TX worker up to 1 s to unwind out of play_blocking
        # (chunked-write path checks stop_event only between 0.1 s chunks).
        # thread.wait(3000) below would handle it anyway, but waiting here
        # first makes the shutdown ordering explicit and avoids the edge case
        # where the thread.quit() drains queued events before the worker exits.
        # v0.4.0 audit high #5: this must wait for the worker to be IDLE
        # (fully unwound, unkey done) — the old wait_for_stop waited on
        # the stop flag request_stop had just set, returning instantly.
        self._tx_worker.wait_for_idle(timeout=1.0)

        # Stop RX audio capture via the queued signal so the actual
        # PortAudio/QTimer teardown runs on the audio worker thread
        # (touching a QTimer across thread affinity is illegal and
        # raises warnings).
        #
        # M2: previously the stop emission was followed immediately by
        # ``_audio_thread.quit()`` later in this method; if quit posted
        # before the worker had drained the stop event, the thread's
        # event loop could exit without running stop() — leaving the
        # TCI ``audio_stop:0;`` unsent and the server still subscribed
        # when ``self._rig.close()`` ran below.  Mirror the H8 pattern:
        # wait for the worker to acknowledge with a bounded event loop
        # before letting the thread quit.  (v0.6.14 audit UI-M6: the ack is
        # ``stop_finished``, so an idle worker no longer costs 2 s and a
        # false "did not complete" warning on every quit.)
        if not self._stop_audio_worker_bounded(self._audio_worker, 2000):
            # Name the backend: this fires on every quit for some
            # Windows/MME setups, and the old message blamed TCI even for
            # PortAudio users, which sent at least one bug report down the
            # wrong path.  input_stream.stop() now logs which blocking call
            # ran long, so the two lines together identify the culprit.
            _backend = type(self._audio_worker).__name__
            _log.warning(
                "closeEvent: audio worker stop() did not complete in 2 s "
                "(worker=%s) — proceeding with shutdown anyway. See the "
                "'input stream teardown slow' line above for which PortAudio "
                "call blocked; on TCI this may mean audio_stop never reached "
                "the server.",
                _backend,
            )
        # Same reasoning for RxWorker's wall-clock watchdog QTimer —
        # it lives on the RX decode thread (created lazily in
        # ``_ensure_watchdog_timer``) and has no implicit stop path.
        # The queued shutdown slot runs before the event loop quits
        # below; without it, the timer is still active on worker-
        # thread destruction and the GUI-thread destructor emits
        # "QObject::killTimer: Timers cannot be stopped from another
        # thread".
        self._request_rx_shutdown.emit()

        self._tx_thread.quit()
        if not self._tx_thread.wait(3000):
            import logging as _logging
            import threading as _threading
            _logging.getLogger(__name__).warning(
                "TX worker thread did not finish within timeout — "
                "attempting emergency PTT unkey"
            )
            # Run emergency_unkey in a daemon thread with a join so a
            # dead-rig serial timeout can't freeze the GUI for the full
            # timeout while we're trying to quit (OP-08).  The thread is
            # daemon=True so even if the unkey itself hangs, the
            # interpreter exits cleanly.
            #
            # L8: bumped from 1.5 s to 3.0 s — the old budget was sized
            # to match the serial backend's own write timeout (1.0 s)
            # plus margin, but a USB-CAT chain can stack several layers
            # of timeout (driver, kernel, application) and 1.5 s wasn't
            # enough for the unkey to complete on slow USB hubs.  3 s
            # still feels snappy at app close, gives the unkey a real
            # chance to finish, and is well below the OS-imposed kill
            # latency Qt enforces on the main thread.
            t = _threading.Thread(
                target=self._tx_worker.emergency_unkey,
                name="sstv-app-emergency-unkey",
                daemon=True,
            )
            t.start()
            t.join(timeout=3.0)
            # v0.4.0 audit high #4: if the TX thread is STILL running
            # after the emergency unkey, detach it from this window —
            # it is a QThread(self) child, and ~QThread on a live
            # thread is a qFatal process abort at window destruction.
            # A leaked thread at exit beats an abort (same policy the
            # offline-worker drain documents).
            if not self._tx_thread.wait(500):
                _detach_running_thread(
                    self._tx_thread, self._tx_worker, "TX worker thread"
                )

        for thread, worker in (
            (self._audio_thread, self._audio_worker),
            (self._rx_thread, self._rx_worker),
            (self._rig_poll_thread, self._rig_poll_worker),
            (self._update_thread, self._update_worker),
        ):
            thread.quit()
            if not thread.wait(4000):
                # v0.4.0 audit high #4: same detach-over-abort policy as
                # the TX thread above — a wedged Core Audio stop() or a
                # long P7 decode must not turn quit into a qFatal.  (And
                # app.main must then os._exit(); see _DETACHED_AT_SHUTDOWN.)
                _detach_running_thread(
                    thread, worker, thread.objectName() or "worker thread"
                )

        # v0.4 (audit #3): close the logbook's SQLite connection only
        # now — every worker thread that could emit a completion has
        # been joined, so nothing can lazily re-open the store after
        # this point.  The logbook/capture dialogs are children of
        # this window; Qt tears them down.
        try:
            self._logbook_coordinator.close()
        except Exception:  # noqa: BLE001 — never block shutdown on the logbook
            pass

        # v0.5: best-effort thumbnail-cache housekeeping on the way out.
        if self._gallery_dialog is not None:
            try:
                self._gallery_dialog.prune_cache()
            except Exception:  # noqa: BLE001 — never block shutdown on the gallery
                pass

        # v0.4.1 (audit high #1): if a mid-TX disconnect deferred its
        # backend teardown and the app is quitting before the TX
        # completion signal was processed, finish it here — the TX
        # thread has joined (or been detached), so the unkey path is
        # no longer using the old rig.
        if self._close_unkey_thread is not None:
            self._close_unkey_thread.join(timeout=3.0)
        self._finish_deferred_rig_teardown()

        try:
            self._rig.close()
        except Exception:  # noqa: BLE001
            # Closing should never throw to the user — they're already
            # quitting.  Catch Exception (not just RigError): a dead USB
            # port raises raw OSError/termios.error, and an exception
            # escaping a Qt virtual override aborts shutdown midway,
            # leaving the app hung and the rigctld child orphaned.
            _log.warning("closeEvent: rig.close() failed", exc_info=True)
        self._kill_rigctld()
        # Teardown really did run to completion — only now is a second pass
        # safe to skip.
        self._teardown_complete = True
        super().closeEvent(event)


__all__ = ["MainWindow"]
