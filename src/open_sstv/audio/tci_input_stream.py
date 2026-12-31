# SPDX-License-Identifier: GPL-3.0-or-later
"""TCI audio input worker — drop-in replacement for InputStreamWorker.

Receives RX audio from a ``TciConnection`` (binary WebSocket frames using
the 64-byte TCI v2.0 header) and emits ``chunk_ready(np.ndarray[float32])``
on a 50 ms Qt timer, exactly matching the public signal/slot interface of
``InputStreamWorker``.

Negotiates float32 mono 48 kHz with the server before subscribing via
``audio_start:0;``.  ``TciConnection`` decodes the header, converts any
int16/float32 payload to float32, and downmixes stereo to mono before
invoking registered audio callbacks, so the chunk that arrives here is
always a clean float32 mono array ready to pass to RxWorker.

The audio callback runs on the WebSocket recv thread.  Like the PortAudio
RT callback, it must be fast and non-blocking — it pushes samples onto a
bounded queue and returns immediately.  The 50 ms QTimer drains the queue
on the worker thread and emits chunk_ready.
"""
from __future__ import annotations

import logging
import queue
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal, Slot

from open_sstv.radio.tci import subscribe_rx_audio

_log = logging.getLogger(__name__)

_QUEUE_MAXSIZE: int = 256
_POLL_INTERVAL_MS: int = 50

#: v0.4.0 audit medium #12: how long the drain timer tolerates an empty
#: queue while subscribed before declaring the stream dead.  The
#: PortAudio worker has a device watchdog for exactly this failure
#: class; without one here, a server whose audio pipeline stalls while
#: its control channel stays alive (rig poll keeps succeeding) left the
#: app in "Capturing" forever, silently recording nothing for a
#: monitoring station.  Matches InputStreamWorker's outer 6 s bound.
_STALL_TIMEOUT_S: float = 6.0


class TciInputStreamWorker(QObject):
    """Receive RX audio from a TCI server and feed it to RxWorker.

    Drop-in for ``InputStreamWorker``: same signals, same ``start``/``stop``
    slots.  The ``device``, ``sample_rate``, and ``blocksize`` arguments to
    ``start`` are accepted but ``device`` and ``blocksize`` are ignored —
    TCI delivers audio at the server-negotiated sample rate with its own
    block size.

    Usage::

        worker = TciInputStreamWorker(tci_rig)
        worker.moveToThread(thread)
        thread.started.connect(lambda: worker.start())
        worker.chunk_ready.connect(rx_worker.feed_chunk)
        thread.start()
    """

    chunk_ready = Signal(object)   # np.ndarray[float32]
    started = Signal()
    stopped = Signal()
    error = Signal(str)
    stream_error = Signal(str)     # emitted on connection loss
    #: The rate of the audio that follows, emitted before the first
    #: ``chunk_ready`` and again whenever the server switches rate.
    sample_rate_changed = Signal(int)
    #: Ends every ``stop()`` call, running or not — see the matching
    #: signal on ``InputStreamWorker`` (v0.6.14 audit UI-M6).
    stop_finished = Signal()

    def __init__(self, tci_rig: object, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._rig = tci_rig  # TciRig — we use .connection
        #: ``(samples, sample_rate)`` — the rate travels with each chunk, so
        #: a change takes effect at the right point in the stream.
        self._queue: queue.Queue[tuple[np.ndarray, int]] = queue.Queue(
            maxsize=_QUEUE_MAXSIZE
        )
        self._stream_rate: int | None = None
        self._timer: QTimer | None = None
        self._running: bool = False
        self._dropped_chunks: int = 0
        # v0.4.0 audit low #15: the counter is incremented on the
        # WebSocket recv thread and reset/read on the worker thread —
        # same race InputStreamWorker fixed with its drop lock (H5).
        self._drop_lock = threading.Lock()
        # v0.4.0 audit medium #12: stall watchdog state.  Written only
        # on the worker thread (start() and the drain timer), so no
        # lock is needed.
        self._last_chunk_monotonic: float = 0.0
        self._stall_reported: bool = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def sample_rate(self) -> int:
        return self._rig.connection.sample_rate

    # === slots ===

    @Slot(object, int, int)
    def start(
        self,
        device: object = None,  # noqa: ARG002 — not used for TCI
        sample_rate: int = 48_000,  # noqa: ARG002 — server dictates rate
        blocksize: int = 1024,  # noqa: ARG002
    ) -> None:
        """Subscribe to TCI RX audio and start the drain timer."""
        if self._running:
            self.error.emit("TCI input stream already running; stop first")
            return

        with self._drop_lock:
            self._dropped_chunks = 0
        self._running = True
        self._last_chunk_monotonic = time.monotonic()
        self._stall_reported = False
        self._stream_rate = None

        # Drain stale chunks from a previous session.
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

        conn = self._rig.connection
        conn.register_audio_callback(self._audio_callback)
        try:
            # Negotiate format (48 kHz, float32, mono), subscribe, and mark
            # the subscription (H6).  Shared with the TX unkey-retry
            # re-subscribe (v0.6.14 sweep).
            subscribe_rx_audio(conn)
        except Exception as exc:  # noqa: BLE001
            conn.unregister_audio_callback(self._audio_callback)
            self._running = False
            self.error.emit(f"TCI start audio failed: {exc}")
            self.stopped.emit()
            return

        self._timer = QTimer()
        self._timer.setInterval(_POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._drain_queue)
        self._timer.start()

        self.started.emit()

    @Slot()
    def stop(self) -> None:
        """Unsubscribe from TCI audio and flush pending chunks.

        Emits ``stopped`` only if a subscription was running, and
        ``stop_finished`` always (v0.6.14 audit UI-M6).
        """
        try:
            self._stop_subscription()
        finally:
            self.stop_finished.emit()

    def _stop_subscription(self) -> None:
        if not self._running:
            return

        self._running = False

        if self._timer is not None:
            self._timer.stop()
            self._timer.deleteLater()
            self._timer = None

        conn = self._rig.connection
        conn.unregister_audio_callback(self._audio_callback)
        try:
            conn.send("audio_stop:0;")
        except Exception:  # noqa: BLE001
            pass
        # H6: clear the subscription flag regardless of whether the stop
        # command actually reached the server — from the client's point
        # of view we are no longer interested in RX audio.
        conn.mark_rx_audio_subscribed(False)

        # M14: discard any chunks the recv thread enqueued just before
        # unregister.  Previously we called ``_drain_queue`` here, which
        # emitted ``chunk_ready`` for those stale samples and reseeded a
        # downstream RxWorker that ``_swap_audio_worker`` had already
        # reset — corrupting the next decode.  Audio that's <100 ms old
        # is not worth saving across a worker swap; drop the queue
        # silently instead.
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

        with self._drop_lock:
            dropped = self._dropped_chunks
        if dropped > 0:
            self.error.emit(f"TCI input overflow: dropped {dropped} chunks")

        self.stopped.emit()

    # === internal ===

    def _audio_callback(self, samples: np.ndarray, sample_rate: int) -> None:
        """Called on the WebSocket recv thread for each binary audio frame.

        ``samples`` is already float32 mono, decoded by ``TciConnection``.
        Fast and non-blocking — mirrors the PortAudio RT callback contract.

        Mirrors the teardown guard from ``InputStreamWorker._audio_callback``:
        the recv thread can fire this callback after the worker's
        ``deleteLater`` has run (or during shutdown), at which point
        ``self._queue`` may already be cleared from ``__dict__`` by GC.
        ``getattr`` avoids an ``AttributeError`` that would otherwise be
        silently swallowed by ``TciConnection._dispatch_audio`` and mask
        the teardown race.
        """
        q = getattr(self, "_queue", None)
        if q is None:
            return
        try:
            q.put_nowait((samples, sample_rate))
        except queue.Full:
            lock = getattr(self, "_drop_lock", None)
            if lock is None:
                return
            with lock:
                self._dropped_chunks += 1

    @Slot()
    def _drain_queue(self) -> None:
        drained = 0
        while True:
            try:
                chunk, rate = self._queue.get_nowait()
            except queue.Empty:
                break
            if rate != self._stream_rate:
                self._stream_rate = rate
                self.sample_rate_changed.emit(rate)
            self.chunk_ready.emit(chunk)
            drained += 1

        # v0.4.0 audit medium #12: data-flow watchdog.  A TCI server
        # whose audio pipeline stalls while the control channel stays
        # healthy produces no chunks — the rig poll keeps succeeding,
        # so nothing else notices.  Mirror InputStreamWorker's device
        # watchdog: after _STALL_TIMEOUT_S of silence, report a stream
        # error so MainWindow's device-lost handling can stop the
        # capture and tell the operator instead of "Capturing" forever.
        if drained > 0:
            self._last_chunk_monotonic = time.monotonic()
            return
        if (
            self._running
            and not self._stall_reported
            and time.monotonic() - self._last_chunk_monotonic > _STALL_TIMEOUT_S
        ):
            self._stall_reported = True
            _log.warning(
                "TCI audio stream stalled: no chunks for %.0f s with the "
                "control channel still up",
                _STALL_TIMEOUT_S,
            )
            self.stream_error.emit(
                "TCI audio stream stalled — no audio from the server for "
                f"{_STALL_TIMEOUT_S:.0f} s"
            )


__all__ = ["TciInputStreamWorker"]
