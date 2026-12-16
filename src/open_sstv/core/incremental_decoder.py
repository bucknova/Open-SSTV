# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-line streaming SSTV decoder — covers every mode in the app (default).

Enabled by default via ``AppConfig.incremental_decode = True``
(set to False to fall back to the legacy batch decoder).

Problem solved
--------------
The batch ``Decoder`` reprocesses the full growing audio buffer on every
flush: O(buffer²) total CPU.  For a 110-second Scottie S1 receive that
means ~18 flushes × average buffer of ~55 s ≈ 990 equivalent full-signal
passes.  For Martin M1 (~114 s) the same pattern meant the batch path was
falling behind real-time partway through the image on laptop-class
hardware.  This module replaces that with O(1 line period) per feed call —
a ~50× improvement on long modes and, for Martin M1, the difference
between "fine" and "slideshow".

Architecture
------------
``IncrementalDecoderBase`` owns the common machinery: a bounded sliding
audio window, line timing from the robust sync tracker
(``core.sync_tracker`` — the same one the batch decoder runs), per-line
window extraction with ``FILTER_MARGIN`` samples of sosfiltfilt padding,
and audio pruning down to the next expected line's leading edge.

Concrete backends cover every pixel-RGB and YCbCr mode we ship:

* ``ScottieIncrementalDecoder`` — ``BEFORE_RED`` Scottie family
  (S1 / S2 / DX / S3 / S4).  Sync lands mid-line; G and B offsets are
  negative relative to the sync pulse.
* ``MartinIncrementalDecoder`` — ``LINE_START`` Martin family
  (M1 / M2 / M3 / M4).  One sync + four porches + three equal GBR scans.
* ``PDIncrementalDecoder`` — ``LINE_START`` PD family
  (PD-50 / 90 / 120 / 160 / 180 / 240 / 290).  One sync + one porch +
  four equal scans (Y0 / Cr / Cb / Y1); each sync produces **two**
  output image rows.  YCbCr→RGB is done per-pair to match PIL's
  ``Image.frombytes("YCbCr", ...).convert("RGB")`` path exactly.
* ``WraaseIncrementalDecoder`` — ``LINE_START`` Wraase SC2 family
  (SC2-120 / SC2-180).  One sync + one porch + three back-to-back RGB
  scans (no inter-channel gaps).
* ``PasokonIncrementalDecoder`` — ``LINE_START`` Pasokon family
  (P3 / P5 / P7).  One sync + four equal gaps + three RGB scans.
* ``Robot36IncrementalDecoder`` — one sync per line, Y + alternating
  Cr (even) / Cb (odd).  A Python port of the slowrx decoder
  (windytan/slowrx, GPL): single-sample-with-small-mean per pixel,
  nearest-neighbour chroma row copy, and slowrx's integer YCbCr→RGB
  matrix, shared with the batch decoder via ``core.robot36_dsp``.  This is
  deliberately different from the windowed-median + PIL pipeline that
  every other mode uses — Robot 36's chroma channel is short, sync-
  adjacent, and was producing edge artefacts through that pipeline; the
  slowrx port is known-good against real-world HF transmissions.

Agreement with the batch decoder
--------------------------------
Each line window carries ``FILTER_MARGIN = 4096`` samples of sosfiltfilt
padding on both sides, so the windowed bandpass output matches what the
batch decoder computes on the full signal (the order-4 Butterworth
impulse response decays to <1e-10 within ~200 samples).  The decoded
pixels are *close to* but not byte-identical with ``decode_wav``: the
live path smooths the IF track with a 3-tap boxcar before sampling (see
``_try_decode_next``), and commits each line's position from the
tracker's fit at that moment, where ``decode_wav`` re-searches every line
against the final fit.  Pixel sampling itself is
the one shared implementation, ``demod.sample_pixels`` (Robot 36:
``robot36_dsp.sample_scan``).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

import numpy as np
from PIL import Image

from open_sstv.core import robot36_dsp
from open_sstv.core.demod import DEMOD_BW_DEFAULT_HZ, baseband_frequency
from open_sstv.core.demod import sample_pixels as _sample_pixels_inc
from open_sstv.core.dsp_utils import SSTV_BANDPASS_MIN_SAMPLES as _MIN_BP_SAMPLES
from open_sstv.core.dsp_utils import sstv_bandpass as _bp_window
from open_sstv.core.modes import Mode, ModeSpec, SyncPosition
from open_sstv.core.robot36_dsp import (
    sample_pixel as _sample_pixel_slowrx,  # noqa: F401 — re-exported for tests
)
from open_sstv.core.robot36_dsp import (
    sample_scan as _sample_scan_slowrx,
)
from open_sstv.core.robot36_dsp import (
    ycbcr_to_rgb as _ycbcr_to_rgb_slowrx,
)
from open_sstv.core.sync import line0_sync_hint
from open_sstv.core.sync_tracker import (
    SCORE_EDGE_S,
    LineTracker,
    locate_peak,
    sync_score,
)

if TYPE_CHECKING:
    from numpy.typing import NDArray


# ---------------------------------------------------------------------------
# Public Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class IncrementalDecoder(Protocol):
    """Structural type shared by all per-line streaming decoder backends.

    Every ``IncrementalDecoderBase`` subclass (Scottie, Martin, PD,
    Wraase, Pasokon, Robot 36) satisfies this Protocol.

    Use this as the annotation for variables that may hold any concrete
    incremental decoder — e.g. ``_incremental_dec: IncrementalDecoder | None``.
    """

    @property
    def complete(self) -> bool: ...

    @property
    def image_height(self) -> int: ...

    @property
    def lines_decoded(self) -> int: ...

    @property
    def total_fed(self) -> int: ...

    def feed(self, chunk: NDArray) -> list[tuple[int, NDArray[np.uint8]]]: ...

    def get_image(self) -> Image.Image: ...


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------


class IncrementalDecoderBase:
    """Shared buffer / sync / prune machinery for per-line SSTV decoding.

    Subclasses fill in the geometry (offsets from the sync pulse, how many
    image rows each sync yields) via a small set of hooks.  The base owns:

    * The rolling audio buffer and its absolute-position bookkeeping.
    * Line timing: for each grid line, scoring its sync search window
      with the matched filter and committing the ``LineTracker`` estimate
      (never revised, so decoded rows stay put).
    * Waiting for enough post-sync audio to arrive before attempting decode.
    * Demodulating each line window (``demod.baseband_frequency``).
    * Pruning the buffer once a line is confirmed decoded.

    Subclasses implement:

    * ``_compute_timing(spec, fs)`` — populate any instance-level offsets.
    * ``_g_lookback`` / ``_r_lookahead`` — samples of audio needed before
      and after the sync to cover the window (plus ``FILTER_MARGIN`` each
      side).  The names are historical (Scottie-centric); they mean "how
      far behind" and "how far ahead" of the sync we reach.
    * ``_decode_window(inst, sync_in_win, n, grid_index)`` — perform the
      per-line pixel sampling and return a list of ``(row_idx, rgb_row)``
      tuples.  PD returns two rows per call; Scottie / Martin return one.
    * ``_rows_per_sync`` — 1 for Scottie / Martin, 2 for PD.
    * ``_ready_post_sync`` — minimum post-sync offset (in samples) that
      must be present in the buffer before a line can be decoded.  Usually
      the end of the last channel's scan.
    """

    #: Samples of sosfiltfilt padding before/after each pixel region.
    #: The order-4 Butterworth transient decays to <1e-10 in ~200 samples;
    #: 4096 makes the windowed filter output match the batch decoder's.
    FILTER_MARGIN: int = 4096

    #: Tolerance (samples) applied when gating the last line's readiness.
    #: Floating-point line-period rounding can leave the encoded audio
    #: a few samples short of the full ``_ready_post_sync`` budget; a 128-
    #: sample slack (≈2.7 ms at 48 kHz, well under 1 pixel of any mode)
    #: absorbs that without risking wrong-data decodes on in-progress
    #: lines (they're gated by the *next* sync arriving, not by this
    #: threshold).
    _READY_SLACK_SAMPLES: int = 128

    #: Number of image rows produced per confirmed sync pulse. Overridden
    #: to 2 by PD (which uses line-pair super-lines).
    _rows_per_sync: int = 1

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        # L (v0.3 audit): a zero/negative rate or line time would
        # surface as a divide-by-zero in ``_line_period_samples`` (or
        # NaN geometry) several calls later — fail at construction with
        # a message that points at the bad input instead.
        if fs <= 0:
            raise ValueError(f"Sample rate must be positive (got {fs})")
        if spec.line_time_ms <= 0:
            raise ValueError(
                f"Mode line time must be positive (got {spec.line_time_ms})"
            )
        self._spec = spec
        self._fs = fs
        self._vis_end_abs = vis_end_abs
        #: Tuning error measured on the VIS leader (AFC), in Hz: removed
        #: from the IF track and applied to the sync matched filter.
        self._offset_hz: float = float(offset_hz)
        #: Pixel demodulator filter width (``demod.baseband_frequency``).
        self._demod_bw_hz: float = float(demod_bw_hz)
        #: Absolute position line 0's sync should have (audit D-H1): the
        #: tracker's anchor, so a missed line-0/1 sync cannot shift rows.
        self._line0_abs: float = line0_sync_hint(spec, fs, vis_end_abs)

        # Hook for subclass geometry (offsets, channel scan length, etc.).
        self._compute_timing(spec, fs)

        # Line period hook (subclasses may override).
        self._line_samp: float = self._line_period_samples()
        #: Number of sync pulses that compose a full image (grid height).
        #: Cached here so property calls don't re-enter the subclass hook
        #: on every ``feed()``.
        self._grid_len: int = self._grid_length()

        # --- Buffer state ---
        self._buf: NDArray = np.zeros(0, dtype=np.float64)
        self._buf_abs_start: int = start_abs
        self._total_fed: int = 0

        # --- Sync state ---
        #: Robust line tracker shared with the batch decoder.
        self._tracker = LineTracker(self._line_samp, self._line0_abs, fs)
        #: Absolute sync position committed for each observed grid line.
        #: Never revised: rows decoded from them must not move.
        self._committed: list[float] = []
        #: Samples a sync search needs past its window: the matched
        #: filter's sync + porch span plus the filter edge transient.
        self._score_tail: int = (
            int(round(spec.sync_pulse_ms / 1000.0 * fs))
            + int(round(spec.sync_porch_ms / 1000.0 * fs))
            + int(round(SCORE_EDGE_S * fs))
        )

        # --- Image state ---
        # _syncs_consumed counts grid positions turned into image rows;
        # it never exceeds _grid_len.
        self._syncs_consumed: int = 0
        image_rows = self._grid_len * self._rows_per_sync
        self._image: NDArray[np.uint8] = np.zeros(
            (image_rows, spec.width, 3), dtype=np.uint8
        )

    # --- Subclass hooks ---

    def _grid_length(self) -> int:
        """Number of sync pulses that make up the full image.

        Defaults to ``spec.height``.
        """
        return self._spec.height

    def _line_period_samples(self) -> float:
        """Samples between consecutive sync pulses.

        Defaults to ``spec.line_time_ms``.
        """
        return self._spec.line_time_ms / 1000.0 * self._fs

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        """Compute per-channel offsets and window bounds from ``spec``.

        Must set ``self._g_lookback`` and ``self._r_lookahead`` (samples
        of audio needed before / after the sync pulse, *including* the
        ``FILTER_MARGIN`` padding on each side), and ``self._ready_post_sync``
        (the minimum post-sync offset at which a decode attempt makes
        sense — typically the end of the last channel's scan).

        Any additional instance attributes needed by ``_decode_window``
        should be populated here too.
        """
        raise NotImplementedError

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        """Sample pixels from the line window's demodulated frequency track.

        ``grid_index`` is the zero-based index of the sync pulse within the
        line tracker's grid.  The subclass is responsible
        for writing to ``self._image`` and returning the
        ``(row_idx, rgb_row)`` tuples for the UI.
        """
        raise NotImplementedError

    # --- Public API ---

    @property
    def total_fed(self) -> int:
        """Total samples fed since construction (relative to ``start_abs``)."""
        return self._total_fed

    @property
    def lines_decoded(self) -> int:
        """Number of image rows painted so far."""
        return self._syncs_consumed * self._rows_per_sync

    @property
    def image_height(self) -> int:
        """Total rows in the output image (``grid_len × _rows_per_sync``)."""
        return self._grid_len * self._rows_per_sync

    @property
    def complete(self) -> bool:
        """True when all image rows have been decoded."""
        return self._syncs_consumed >= self._grid_len

    def get_image(self) -> Image.Image:
        """Return the current image (partial until ``complete`` is True)."""
        return Image.fromarray(self._image)

    def feed(self, chunk: NDArray) -> list[tuple[int, NDArray[np.uint8]]]:
        """Feed a new audio chunk.

        Appends ``chunk`` to the internal buffer, observes the sync of
        every grid line whose search window has now arrived, decodes any
        newly complete lines, then prunes stale audio.

        Returns
        -------
        list[tuple[int, NDArray[np.uint8]]]
            ``[(row_index, rgb_row), ...]`` for each line decoded in this
            call.  PD emits two entries per completed sync; Scottie and
            Martin emit one.  The list is empty between sync detections or
            while waiting for enough post-sync audio.
        """
        arr = np.asarray(chunk, dtype=np.float64)
        if arr.ndim != 1 or arr.size == 0:
            return []

        self._buf = np.concatenate([self._buf, arr])
        self._total_fed += arr.size
        current_abs = self._buf_abs_start + len(self._buf)

        self._update_syncs(current_abs)

        new_lines: list[tuple[int, NDArray[np.uint8]]] = []
        while not self.complete:
            if not self._try_decode_next(current_abs, new_lines):
                break

        self._prune()
        self._enforce_stall_cap()
        return new_lines

    # --- Private helpers (shared across all concrete decoders) ---

    def _update_syncs(self, current_abs: int) -> None:
        """Observe every grid line whose sync search window has arrived.

        For the next line ``k`` the tracker supplies a search window; once
        the audio covers it (plus the matched filter's span and edge
        margin) the window is bandpassed — with ``FILTER_MARGIN`` of real
        audio in front so the filter has settled — scored, and its peak
        handed back to the tracker. The tracker's estimate for ``k`` is
        committed at that moment and never revised.

        Stops committing once the tracker reports the signal lost (no
        sync on the grid for ~10 s): the transmission has ended, not
        faded, and the RX watchdog takes over with the partial image.
        """
        while len(self._committed) < self._grid_len:
            if self._tracker.signal_lost():
                return
            k = len(self._committed)
            lo, hi = self._tracker.search_window(k)
            lo_i = int(np.floor(lo))
            hi_i = int(np.ceil(hi)) + 1
            if hi_i + self._score_tail > current_abs:
                return
            seg_start = max(self._buf_abs_start, lo_i - self.FILTER_MARGIN)
            seg_end = min(current_abs, hi_i + self._score_tail + self.FILTER_MARGIN)
            seg = self._buf[seg_start - self._buf_abs_start : seg_end - self._buf_abs_start]
            if seg.size < _MIN_BP_SAMPLES or hi_i <= seg_start:
                # Window already pruned away (stall cap) or degenerate:
                # nothing to observe, keep the flywheel going on the fit.
                self._tracker.skip(k)
            else:
                score = sync_score(
                    _bp_window(seg, self._fs, self._offset_hz),
                    self._fs,
                    self._spec.sync_pulse_ms,
                    self._spec.sync_porch_ms,
                    self._offset_hz,
                )
                pos, contrast = locate_peak(
                    score, lo_i - seg_start, hi_i - seg_start
                )
                self._tracker.observe(k, seg_start + pos, contrast)
            self._committed.append(self._tracker.position(k))

    def _try_decode_next(
        self,
        current_abs: int,
        out: list[tuple[int, NDArray[np.uint8]]],
    ) -> bool:
        """Attempt to decode the next pending line.

        Returns True if a line was decoded (and more may follow), False if
        we should stop trying (not enough audio yet, or grid not anchored).
        """
        if self._syncs_consumed >= len(self._committed):
            return False

        sync_abs = int(round(self._committed[self._syncs_consumed]))
        sync_in_buf = sync_abs - self._buf_abs_start

        if sync_in_buf < 0:
            return False

        # Wait until the last channel's scan has fully arrived.
        # (See the Scottie docstring for the last-line edge case —
        # FILTER_MARGIN is asymmetric on the last sync but the Butterworth
        # transient is tiny, so the last few pixels remain unaffected.)
        # ``_READY_SLACK_SAMPLES`` absorbs sub-pixel rounding between the
        # encoder's integer sample count and our float line-period math.
        if current_abs < sync_abs + self._ready_post_sync - self._READY_SLACK_SAMPLES:
            return False

        # Extract the decode window.
        win_start = max(0, sync_in_buf - self._g_lookback)
        win_end = min(len(self._buf), sync_in_buf + self._r_lookahead)
        window = self._buf[win_start:win_end]

        if window.size < _MIN_BP_SAMPLES:
            return False

        inst = baseband_frequency(
            window,
            self._fs,
            bandwidth_hz=self._demod_bw_hz,
            offset_hz=self._offset_hz,
        )
        n = inst.size

        # Short uniform smooth to reduce per-sample IF noise before pixel
        # extraction.  3 samples is ≤25 % of the narrowest pixel span
        # (Robot 36 luma at 44.1 kHz ≈ 12 samples/px) so horizontal detail
        # is unaffected on strong signals, while weak-signal colour noise is
        # reduced by ~√3 ≈ 1.7×.  The convolution output matches the input
        # length (mode="same") so ``n`` and all window offsets stay valid.
        if n > 3:
            _k = np.ones(3, dtype=np.float64) / 3.0
            inst = np.convolve(inst, _k, mode="same")

        sync_in_win = sync_in_buf - win_start

        new_rows = self._decode_window(
            inst, sync_in_win, n, self._syncs_consumed
        )
        out.extend(new_rows)
        self._syncs_consumed += 1
        return True

    def _enforce_stall_cap(self) -> None:
        """Bound ``_buf`` when a decode stalls (audit #10).

        ``_prune`` trims only behind the next expected grid position, so
        a stalled decode grows without limit in two ways: before the
        first line ever decodes (``_prune`` early-returns entirely) and
        after a mid-image signal loss (the prune anchor freezes while
        dead-carrier audio piles up behind it).  Either way, once we've
        buffered more than 1.5 image-durations past the anchor the
        decode is not going to complete from that grid — drop the head
        and discard sync candidates that fell off the front.

        Consequences are deliberately conservative: rows already
        decoded stay in the image; if the trim leaves fewer grid
        positions than ``_syncs_consumed``, ``_try_decode_next``'s
        bounds check simply stops producing new rows (bounded memory,
        no corruption), and the caller's watchdog/reset handles the
        stalled image exactly as it did before — just without the
        multi-GB memory bill for long headless sessions.
        """
        cap = (
            int(self._grid_len * self._line_samp * 1.5)
            + self._g_lookback
            + self.FILTER_MARGIN
        )
        if len(self._buf) <= cap:
            return
        drop = len(self._buf) - cap
        self._buf = self._buf[drop:]
        self._buf_abs_start += drop

    def _prune(self) -> None:
        """Trim audio we no longer need.

        Two consumers look back into the buffer: the next line's pixel
        window (``g_lookback`` before its sync) and the next sync search
        (``FILTER_MARGIN`` before its window). Audio before both can never
        be needed again; each already includes ``FILTER_MARGIN`` of padding
        so the next window has a clean filter startup.
        """
        if self._syncs_consumed == 0:
            return
        if self._syncs_consumed < len(self._committed):
            next_sync = self._committed[self._syncs_consumed]
        else:
            next_sync = self._tracker.position(self._syncs_consumed)
        keep_from = next_sync - self._g_lookback
        if len(self._committed) < self._grid_len:
            lo, _ = self._tracker.search_window(len(self._committed))
            keep_from = min(keep_from, lo - self.FILTER_MARGIN)
        prune_to = int(keep_from) - self._buf_abs_start
        if 0 < prune_to <= len(self._buf):
            self._buf = self._buf[prune_to:]
            self._buf_abs_start += prune_to


# ---------------------------------------------------------------------------
# Scottie (BEFORE_RED) — sync lands mid-line, between B and R scans
# ---------------------------------------------------------------------------


class ScottieIncrementalDecoder(IncrementalDecoderBase):
    """Streaming decoder for ``SyncPosition.BEFORE_RED`` Scottie modes.

    Covers S1, S2, DX, S3, S4.  The sync pulse sits between the blue and
    red scans of each line, so G and B offsets are *negative* relative to
    the sync leading edge and R is positive.
    """

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.BEFORE_RED:
            raise ValueError(
                f"ScottieIncrementalDecoder only handles BEFORE_RED modes "
                f"(got {spec.name!r} with sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        sync_ms = spec.sync_pulse_ms
        porch_ms = spec.sync_porch_ms
        # Spec layout (v0.6.14 audit D-L3), mirrors _decode_scottie_rgb:
        # SEP | G | SEP | B | SYNC | PORCH | R
        scan_ms = (spec.line_time_ms - sync_ms - 3.0 * porch_ms) / 3.0

        # G starts this many ms BEFORE the sync (negative offset).
        # R ends this many ms AFTER the sync (positive offset).
        g_start_ms = -(scan_ms + porch_ms + scan_ms)
        r_end_ms = sync_ms + porch_ms + scan_ms

        self._g_offset: float = g_start_ms / 1000.0 * fs          # negative
        self._b_offset: float = -scan_ms / 1000.0 * fs             # negative
        self._r_offset: float = (sync_ms + porch_ms) / 1000.0 * fs   # positive
        self._scan_samp: float = scan_ms / 1000.0 * fs

        self._g_lookback: int = int(abs(g_start_ms) / 1000.0 * fs) + self.FILTER_MARGIN
        self._r_lookahead: int = int(r_end_ms / 1000.0 * fs) + self.FILTER_MARGIN

        # Gate on the R scan END (not r_lookahead) so the final line is not
        # starved of the trailing FILTER_MARGIN that the audio stream never
        # supplies.  The Butterworth transient decays to <1e-10 in ~200
        # samples, so the last few pixels are unaffected in practice.
        self._ready_post_sync: int = int(self._r_offset + self._scan_samp)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        row: NDArray[np.uint8] = np.zeros((width, 3), dtype=np.uint8)
        row[:, 1] = _sample_pixels_inc(
            inst, sync_in_win + self._g_offset, self._scan_samp, width, n
        )
        row[:, 2] = _sample_pixels_inc(
            inst, sync_in_win + self._b_offset, self._scan_samp, width, n
        )
        row[:, 0] = _sample_pixels_inc(
            inst, sync_in_win + self._r_offset, self._scan_samp, width, n
        )
        self._image[grid_index] = row
        return [(grid_index, row.copy())]


# Back-compat alias: early internal callers and tests used the S1-specific
# name.  The class now covers the whole Scottie family.
ScottieS1IncrementalDecoder = ScottieIncrementalDecoder


# ---------------------------------------------------------------------------
# Martin (LINE_START) — sync at line start, GBR in order
# ---------------------------------------------------------------------------


class MartinIncrementalDecoder(IncrementalDecoderBase):
    """Streaming decoder for Martin-family modes (M1, M2, M3, M4).

    Layout: sync → porch → G_scan → porch → B_scan → porch → R_scan → porch.
    All channel offsets are positive relative to the sync leading edge.
    """

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.LINE_START:
            raise ValueError(
                f"MartinIncrementalDecoder only handles LINE_START modes "
                f"(got {spec.name!r} with sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        sync_ms = spec.sync_pulse_ms
        porch_ms = spec.sync_porch_ms
        # Mirrors _decode_martin_rgb: 4 porches + 3 equal channel scans.
        scan_ms = (spec.line_time_ms - sync_ms - 4 * porch_ms) / 3

        g_offset_ms = sync_ms + porch_ms
        b_offset_ms = g_offset_ms + scan_ms + porch_ms
        r_offset_ms = b_offset_ms + scan_ms + porch_ms
        r_end_ms = r_offset_ms + scan_ms

        self._g_offset: float = g_offset_ms / 1000.0 * fs
        self._b_offset: float = b_offset_ms / 1000.0 * fs
        self._r_offset: float = r_offset_ms / 1000.0 * fs
        self._scan_samp: float = scan_ms / 1000.0 * fs

        # Sync is at the line start, so lookback only needs filter warm-up.
        self._g_lookback: int = self.FILTER_MARGIN
        self._r_lookahead: int = int(r_end_ms / 1000.0 * fs) + self.FILTER_MARGIN
        self._ready_post_sync: int = int(r_offset_ms / 1000.0 * fs + self._scan_samp)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        row: NDArray[np.uint8] = np.zeros((width, 3), dtype=np.uint8)
        row[:, 1] = _sample_pixels_inc(
            inst, sync_in_win + self._g_offset, self._scan_samp, width, n
        )
        row[:, 2] = _sample_pixels_inc(
            inst, sync_in_win + self._b_offset, self._scan_samp, width, n
        )
        row[:, 0] = _sample_pixels_inc(
            inst, sync_in_win + self._r_offset, self._scan_samp, width, n
        )
        self._image[grid_index] = row
        return [(grid_index, row.copy())]


# ---------------------------------------------------------------------------
# Wraase SC2 (LINE_START, RGB, no inter-channel gaps)
# ---------------------------------------------------------------------------


class WraaseIncrementalDecoder(IncrementalDecoderBase):
    """Streaming decoder for Wraase SC2-family modes (SC2-120, SC2-180).

    Layout: sync → porch → R_scan → G_scan → B_scan.  RGB order (not GBR
    like Martin), and only one porch — the three channel scans run
    back-to-back with no inter-channel gaps.
    """

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.LINE_START:
            raise ValueError(
                f"WraaseIncrementalDecoder only handles LINE_START modes "
                f"(got {spec.name!r} with sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        sync_ms = spec.sync_pulse_ms
        porch_ms = spec.sync_porch_ms
        # Mirrors _decode_wraase_rgb: 1 porch + 3 back-to-back scans.
        scan_ms = (spec.line_time_ms - sync_ms - porch_ms) / 3

        r_offset_ms = sync_ms + porch_ms
        g_offset_ms = r_offset_ms + scan_ms
        b_offset_ms = g_offset_ms + scan_ms
        b_end_ms = b_offset_ms + scan_ms

        self._r_channel_off: float = r_offset_ms / 1000.0 * fs
        self._g_channel_off: float = g_offset_ms / 1000.0 * fs
        self._b_channel_off: float = b_offset_ms / 1000.0 * fs
        self._scan_samp: float = scan_ms / 1000.0 * fs

        self._g_lookback: int = self.FILTER_MARGIN
        self._r_lookahead: int = int(b_end_ms / 1000.0 * fs) + self.FILTER_MARGIN
        self._ready_post_sync: int = int(b_end_ms / 1000.0 * fs)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        row: NDArray[np.uint8] = np.zeros((width, 3), dtype=np.uint8)
        row[:, 0] = _sample_pixels_inc(
            inst, sync_in_win + self._r_channel_off, self._scan_samp, width, n
        )
        row[:, 1] = _sample_pixels_inc(
            inst, sync_in_win + self._g_channel_off, self._scan_samp, width, n
        )
        row[:, 2] = _sample_pixels_inc(
            inst, sync_in_win + self._b_channel_off, self._scan_samp, width, n
        )
        self._image[grid_index] = row
        return [(grid_index, row.copy())]


# ---------------------------------------------------------------------------
# Pasokon (LINE_START, RGB, equal inter-channel gaps on both sides of each scan)
# ---------------------------------------------------------------------------


class PasokonIncrementalDecoder(IncrementalDecoderBase):
    """Streaming decoder for Pasokon-family modes (P3, P5, P7).

    Layout: sync → gap → R_scan → gap → G_scan → gap → B_scan → gap.
    Four equal gaps flank the three RGB scans.  ``spec.sync_porch_ms``
    holds the gap duration (per the ModeSpec convention).
    """

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.LINE_START:
            raise ValueError(
                f"PasokonIncrementalDecoder only handles LINE_START modes "
                f"(got {spec.name!r} with sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        sync_ms = spec.sync_pulse_ms
        gap_ms = spec.sync_porch_ms
        # Mirrors _decode_pasokon_rgb: 4 gaps + 3 equal scans.
        scan_ms = (spec.line_time_ms - sync_ms - 4 * gap_ms) / 3

        r_offset_ms = sync_ms + gap_ms
        g_offset_ms = r_offset_ms + scan_ms + gap_ms
        b_offset_ms = g_offset_ms + scan_ms + gap_ms
        b_end_ms = b_offset_ms + scan_ms

        self._r_channel_off: float = r_offset_ms / 1000.0 * fs
        self._g_channel_off: float = g_offset_ms / 1000.0 * fs
        self._b_channel_off: float = b_offset_ms / 1000.0 * fs
        self._scan_samp: float = scan_ms / 1000.0 * fs

        self._g_lookback: int = self.FILTER_MARGIN
        self._r_lookahead: int = int(b_end_ms / 1000.0 * fs) + self.FILTER_MARGIN
        self._ready_post_sync: int = int(b_end_ms / 1000.0 * fs)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        row: NDArray[np.uint8] = np.zeros((width, 3), dtype=np.uint8)
        row[:, 0] = _sample_pixels_inc(
            inst, sync_in_win + self._r_channel_off, self._scan_samp, width, n
        )
        row[:, 1] = _sample_pixels_inc(
            inst, sync_in_win + self._g_channel_off, self._scan_samp, width, n
        )
        row[:, 2] = _sample_pixels_inc(
            inst, sync_in_win + self._b_channel_off, self._scan_samp, width, n
        )
        self._image[grid_index] = row
        return [(grid_index, row.copy())]


# ---------------------------------------------------------------------------
# PD (LINE_START, line-pair YCbCr) — sync covers TWO image rows
# ---------------------------------------------------------------------------


class PDIncrementalDecoder(IncrementalDecoderBase):
    """Streaming decoder for PD-family modes (PD-50 / 90 / 120 / 160 /
    180 / 240 / 290).

    Layout: sync → porch → Y0_scan → Cr_scan → Cb_scan → Y1_scan.  Each
    sync pulse covers **two** output image rows: Y0 paints the even row,
    Y1 paints the odd row, and the single chroma pair is shared between
    them (nearest-neighbour chroma upsampling, matching ``_decode_pd``).

    ``spec.height`` is stored as (actual_image_height // 2) — the number
    of sync pulses, not the number of image rows.  The ``_image`` buffer
    is sized accordingly with ``_rows_per_sync = 2``.

    YCbCr → RGB is performed per super-pair using the same PIL machinery
    (``Image.frombytes("YCbCr", ...).convert("RGB")``) as the batch
    decoder, so output pixels are bit-identical.
    """

    _rows_per_sync: int = 2

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.LINE_START:
            raise ValueError(
                f"PDIncrementalDecoder only handles LINE_START modes "
                f"(got {spec.name!r} with sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        sync_ms = spec.sync_pulse_ms
        porch_ms = spec.sync_porch_ms
        # Mirrors _decode_pd: 1 porch + 4 equal channel scans.
        ch_ms = (spec.line_time_ms - sync_ms - porch_ms) / 4

        y0_off_ms = sync_ms + porch_ms
        cr_off_ms = y0_off_ms + ch_ms
        cb_off_ms = cr_off_ms + ch_ms
        y1_off_ms = cb_off_ms + ch_ms
        y1_end_ms = y1_off_ms + ch_ms

        self._y0_off: float = y0_off_ms / 1000.0 * fs
        self._cr_off: float = cr_off_ms / 1000.0 * fs
        self._cb_off: float = cb_off_ms / 1000.0 * fs
        self._y1_off: float = y1_off_ms / 1000.0 * fs
        self._ch_span: float = ch_ms / 1000.0 * fs

        self._g_lookback: int = self.FILTER_MARGIN
        self._r_lookahead: int = int(y1_end_ms / 1000.0 * fs) + self.FILTER_MARGIN
        self._ready_post_sync: int = int(y1_end_ms / 1000.0 * fs)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        y0 = _sample_pixels_inc(
            inst, sync_in_win + self._y0_off, self._ch_span, width, n
        )
        cr = _sample_pixels_inc(
            inst, sync_in_win + self._cr_off, self._ch_span, width, n,
            chroma=True,
        )
        cb = _sample_pixels_inc(
            inst, sync_in_win + self._cb_off, self._ch_span, width, n,
            chroma=True,
        )
        y1 = _sample_pixels_inc(
            inst, sync_in_win + self._y1_off, self._ch_span, width, n
        )

        # Build a 2-row YCbCr buffer and let PIL do the BT.601 full-range
        # conversion, matching _decode_pd's final step exactly.
        pair = np.empty((2, width, 3), dtype=np.uint8)
        pair[0, :, 0] = y0
        pair[1, :, 0] = y1
        pair[0, :, 1] = cb  # Cb plane
        pair[1, :, 1] = cb
        pair[0, :, 2] = cr  # Cr plane
        pair[1, :, 2] = cr

        rgb_pair = np.asarray(
            Image.frombytes("YCbCr", (width, 2), pair.tobytes()).convert("RGB")
        )

        row_even = grid_index * 2
        row_odd = row_even + 1
        self._image[row_even] = rgb_pair[0]
        self._image[row_odd] = rgb_pair[1]
        return [
            (row_even, rgb_pair[0].copy()),
            (row_odd, rgb_pair[1].copy()),
        ]


# ---------------------------------------------------------------------------
# Robot 36 — ported from slowrx (windytan/slowrx, GPL)
# ---------------------------------------------------------------------------
#
# Implementation follows the slowrx reference decoder's approach instead
# of the shared ``_sample_pixels_inc`` / PIL machinery used by other
# modes.  The previous attempt at Robot 36 inherited the batch decoder's
# windowed-median sampler and a PIL ``YCbCr → RGB`` convert, plus
# several rounds of chroma-floor / sync-reject patches to paper over
# edge artefacts.  Each fix created a new one.  slowrx's model is
# fundamentally different, simpler, and known-good against real-world
# HF transmissions, so we port it wholesale.
#
# The three differences from our other decoders:
#
#   1. **Single-sample reads with a small local mean** (not a
#      windowed-central-60 % median).  slowrx reads one FFT-peak
#      frequency per pixel at the pixel centre; we approximate with a
#      5-sample mean of the demodulated frequency track centred on
#      each pixel.  That absorbs per-sample demodulator noise
#      without pulling in neighbouring pixels or the chroma→sync
#      transition at the right edge.
#   2. **Nearest-neighbour chroma upsampling** (row-copy from the
#      adjacent native-chroma row).  slowrx does not interpolate; the
#      softer linear interpolation we tried first added complexity and
#      deferred-emission bookkeeping without meaningful image quality
#      gain.
#   3. **Direct integer YCbCr → RGB matrix**, bypassing PIL.  The
#      coefficients are slowrx's (rounded BT.601 full-range), expressed
#      as ``(100·Y + 140·Cr − 17850) / 100`` etc.  Numerically close to
#      PIL's convert-YCbCr but gives explicit, reproducible output
#      matching the reference bit-for-bit.
#
# The batch Robot 36 decoder in ``decoder.py`` (``decode_wav`` / CLI /
# "Decode audio file") runs the same ``robot36_dsp`` helpers, so the
# two paths share their sampling and colour pipeline.


class Robot36IncrementalDecoder(IncrementalDecoderBase):
    """Streaming Robot 36 decoder (one sync per line).

    v0.6.14 audit D-H2: this used to sit behind an auto-detecting wrapper
    that chose between this backend and a 290.5 ms "line-pair" backend
    from the spacing of the first three syncs; one missed sync picked
    the line-pair backend and decoded garbage. No spec or reference
    decoder has a line-pair Robot 36 layout, so the wrapper and that
    backend are gone and every Robot 36 signal comes straight here.

    Layout::

        SYNC (9 ms) | SYNC_PORCH (3 ms) | Y (88 ms) | GAP (4.5 ms) |
        PORCH (1.5 ms) | C (44 ms)

    One sync per image row.  Even rows carry Cr, odd rows carry Cb; the
    complementary chroma is filled by nearest-neighbour row copy from
    the immediately-adjacent opposite-parity row (slowrx's model).

    Emission: each sync produces one image row with the current row's
    Y plus best-available chroma.  Row N is emitted as soon as its sync
    is processed; when row N+1's sync later arrives, row N's missing-
    chroma plane is back-filled from row N+1 and the row is re-emitted.
    That re-emission produces a momentarily monotonicity break in
    ``lines_decoded`` (N+1 then N), but ``get_image()`` always returns
    a self-consistent snapshot so the UI just redraws row N.
    """

    _rows_per_sync: int = 1

    def __init__(
        self,
        spec: ModeSpec,
        fs: int,
        vis_end_abs: int,
        start_abs: int = 0,
        *,
        offset_hz: float = 0.0,
        demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    ) -> None:
        if spec.sync_position != SyncPosition.LINE_START:
            raise ValueError(
                f"Robot36IncrementalDecoder only handles LINE_START "
                f"modes (got {spec.name!r} with "
                f"sync_position={spec.sync_position!r})"
            )
        super().__init__(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
        h = self._grid_len
        w = spec.width
        self._y_plane: NDArray[np.uint8] = np.zeros((h, w), dtype=np.uint8)
        self._cb_plane: NDArray[np.uint8] = np.full((h, w), 128, dtype=np.uint8)
        self._cr_plane: NDArray[np.uint8] = np.full((h, w), 128, dtype=np.uint8)

    def _compute_timing(self, spec: ModeSpec, fs: int) -> None:
        # Same layout constants as the batch decoder (``robot36_dsp``).
        c_end_ms = robot36_dsp.C_END_MS

        self._y_off: float = robot36_dsp.Y_OFFSET_MS / 1000.0 * fs
        self._c_off: float = robot36_dsp.C_OFFSET_MS / 1000.0 * fs
        self._y_span: float = robot36_dsp.Y_SCAN_MS / 1000.0 * fs
        self._c_span: float = robot36_dsp.C_SCAN_MS / 1000.0 * fs

        self._g_lookback: int = self.FILTER_MARGIN
        self._r_lookahead: int = int(c_end_ms / 1000.0 * fs) + self.FILTER_MARGIN
        self._ready_post_sync: int = int(c_end_ms / 1000.0 * fs)

    def _decode_window(
        self,
        inst: NDArray,
        sync_in_win: int,
        n: int,
        grid_index: int,
    ) -> list[tuple[int, NDArray[np.uint8]]]:
        width = self._spec.width
        y_row = _sample_scan_slowrx(
            inst, sync_in_win + self._y_off, self._y_span, width, n
        )
        c_row = _sample_scan_slowrx(
            inst, sync_in_win + self._c_off, self._c_span, width, n
        )
        self._y_plane[grid_index] = y_row
        if grid_index % 2 == 0:
            self._cr_plane[grid_index] = c_row  # even rows carry Cr
        else:
            self._cb_plane[grid_index] = c_row  # odd rows carry Cb

        out: list[tuple[int, NDArray[np.uint8]]] = []
        # Emit the current row immediately with best-available chroma
        # (its native component + a backward-copy of the complementary
        # component from the previous row, if any).
        self._fill_missing_chroma(grid_index)
        out.append((grid_index, self._emit_row(grid_index)))
        # Back-fill and re-emit the previous row now that its forward
        # neighbour's native chroma is known (slowrx's row-copy model).
        if grid_index >= 1:
            self._fill_missing_chroma(grid_index - 1)
            out.append((grid_index - 1, self._emit_row(grid_index - 1)))
        return out

    def _fill_missing_chroma(self, row: int) -> None:
        """Row-copy the complementary-chroma plane from the nearer
        neighbour, matching slowrx's nearest-neighbour upsample."""
        h = self._grid_len
        if row % 2 == 0:
            # Even row: Cr native, need Cb.  Prefer forward neighbour
            # (row+1 carries native Cb); fall back to backward.
            plane = self._cb_plane
            src = row + 1 if row + 1 < h else row - 1
        else:
            plane = self._cr_plane
            src = row - 1 if row - 1 >= 0 else row + 1
        if 0 <= src < h:
            plane[row] = plane[src]

    def _emit_row(self, row: int) -> NDArray[np.uint8]:
        rgb = _ycbcr_to_rgb_slowrx(
            self._y_plane[row : row + 1],
            self._cb_plane[row : row + 1],
            self._cr_plane[row : row + 1],
        )
        self._image[row] = rgb[0]
        return rgb[0].copy()


#: Back-compat alias for the pre-v0.6.16 name of the per-line backend.
_Robot36PerLineIncrementalDecoder = Robot36IncrementalDecoder


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


#: Modes we hand off to the incremental path.  All modes in the app are
#: now covered by an incremental backend; ``make_incremental_decoder``
#: returns ``None`` only for a completely unknown mode.
_MARTIN_MODES: frozenset[Mode] = frozenset({
    Mode.MARTIN_M1, Mode.MARTIN_M2, Mode.MARTIN_M3, Mode.MARTIN_M4,
})
_SCOTTIE_MODES: frozenset[Mode] = frozenset({
    Mode.SCOTTIE_S1, Mode.SCOTTIE_S2, Mode.SCOTTIE_DX,
    Mode.SCOTTIE_S3, Mode.SCOTTIE_S4,
})
_PD_MODES: frozenset[Mode] = frozenset({
    Mode.PD_50, Mode.PD_90, Mode.PD_120, Mode.PD_160,
    Mode.PD_180, Mode.PD_240, Mode.PD_290,
})
_WRAASE_MODES: frozenset[Mode] = frozenset({
    Mode.WRAASE_SC2_120, Mode.WRAASE_SC2_180,
})
_PASOKON_MODES: frozenset[Mode] = frozenset({
    Mode.PASOKON_P3, Mode.PASOKON_P5, Mode.PASOKON_P7,
})


def make_incremental_decoder(
    spec: ModeSpec,
    fs: int,
    vis_end_abs: int,
    start_abs: int = 0,
    *,
    offset_hz: float = 0.0,
    demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
) -> IncrementalDecoderBase | None:
    """Return an appropriate incremental decoder for ``spec``, or ``None``.

    ``offset_hz`` is the AFC tuning error from ``vis.detect_vis_afc``;
    ``demod_bw_hz`` the pixel demodulator's filter width
    (``demod.demod_bandwidth_for_snr`` of the header's SNR).

    Returns ``None`` only if ``spec.name`` is a mode we don't recognise.
    All modes currently in ``Mode`` are covered: Scottie, Martin, PD,
    Wraase SC2, Pasokon, and Robot 36.
    """
    mode = spec.name
    if mode in _SCOTTIE_MODES:
        return ScottieIncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    if mode in _MARTIN_MODES:
        return MartinIncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    if mode in _PD_MODES:
        return PDIncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    if mode in _WRAASE_MODES:
        return WraaseIncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    if mode in _PASOKON_MODES:
        return PasokonIncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    if mode == Mode.ROBOT_36:
        return Robot36IncrementalDecoder(
            spec, fs, vis_end_abs, start_abs,
            offset_hz=offset_hz, demod_bw_hz=demod_bw_hz,
        )
    return None


__all__ = [
    "IncrementalDecoder",
    "IncrementalDecoderBase",
    "ScottieIncrementalDecoder",
    "ScottieS1IncrementalDecoder",  # back-compat alias
    "MartinIncrementalDecoder",
    "PDIncrementalDecoder",
    "WraaseIncrementalDecoder",
    "PasokonIncrementalDecoder",
    "Robot36IncrementalDecoder",
    "make_incremental_decoder",
]
