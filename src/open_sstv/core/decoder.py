# SPDX-License-Identifier: GPL-3.0-or-later
"""Top-level SSTV decoder.

This module is the buffered front-end of the receive pipeline. It owns:

* a small audio ring buffer (so chunked feeds can be re-windowed without
  callers having to track absolute sample positions),
* the high-level state machine (idle → searching for VIS → decoding image),
* the dispatch into per-mode pixel decoders.

Every mode in ``MODE_TABLE`` has a per-mode pixel decoder registered in
``_PIXEL_DECODERS``; the ``Decoder.feed`` plumbing is mode-agnostic.

Robot 36 is decoded in its one real wire format: a sync pulse on every
line (150 ms period), Y then one chroma scan per line, Cr on even lines
and Cb on odd lines — the Robot 36 spec as implemented by slowrx, MMSSTV,
QSSTV, PySSTV and our own encoder. Its pixels are sampled with the
slowrx port in ``core.robot36_dsp`` (shared with the live decoder), not
the windowed-median ``demod.sample_pixels`` every other mode uses.

Public API
----------

``decode_wav(samples, fs) -> DecodedImage | None``
    One-shot decode of an entire audio buffer. Returns the first complete
    image or ``None``. Without a known VIS header, it uses line sync to
    identify the mode. The CLI and round-trip tests use this API.

``Decoder``
    Streaming, pull-model API used by ``ui/workers.py``. Callers push
    audio chunks via ``feed(samples)`` and get back ``DecoderEvent``
    objects (``ImageStarted``, ``ImageProgress``, ``ImageComplete``).
    After VIS lock the per-line ``core.incremental_decoder`` backends do
    the work; a legacy batch path (``incremental_decode=False``) re-runs
    the partial decode over the whole buffer.

Line timing
-----------

All paths use ``core.sync_tracker`` to fit a straight line to matched-filter
peaks. The VIS end anchors line 0. The slope tracks TX/RX clock drift,
and Tukey weights limit the effect of noise peaks. ``decode_wav`` searches
each line again using the final fit.

AFC measures the tuning error on the VIS leader. Both the sync filter
and pixel demodulator compensate for this offset.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image

from open_sstv.core import robot36_dsp
from open_sstv.core.demod import (
    DEMOD_BW_DEFAULT_HZ,
    baseband_frequency,
    demod_bandwidth_for_snr,
)
from open_sstv.core.demod import sample_pixels as _sample_pixels
from open_sstv.core.dsp_utils import sstv_bandpass as _bandpass
from open_sstv.core.modes import MODE_TABLE, Mode, ModeSpec, mode_from_vis
from open_sstv.core.robot36_dsp import (
    sample_scan as _robot36_sample_scan,
)
from open_sstv.core.robot36_dsp import (
    ycbcr_to_rgb as _robot36_ycbcr_to_rgb,
)
from open_sstv.core.sync import first_sync_offset_samples, line0_sync_hint
from open_sstv.core.sync_detect import SyncLock, detect_line_sync
from open_sstv.core.sync_tracker import (
    score_valid_len,
    sync_score,
    track_line_starts,
)
from open_sstv.core.vis import VisResult, detect_vis_afc

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from open_sstv.core.incremental_decoder import IncrementalDecoder


@dataclass(frozen=True, slots=True)
class DecodedImage:
    """A successfully decoded SSTV image plus the metadata callers need."""

    image: Image.Image
    mode: Mode
    vis_code: int


_log = logging.getLogger(__name__)


def _sanitize_audio(arr: NDArray) -> NDArray:
    """Replace non-finite samples (NaN / ±Inf) with silence.

    v0.4.0 audit high #3: glitchy drivers and virtual audio cables can
    hand the decoder NaN samples.  ``sosfiltfilt`` then smears them
    across the whole filter window and the pixel samplers crash on
    ``int(round(nan))`` — in the streaming decoder the offending line
    window was never consumed, so every subsequent ``feed()`` re-raised
    and RX was dead until a reset.  One ``isfinite`` pass per chunk at
    the two public entry points is cheap insurance; the per-sampler
    guards downstream are defence in depth.
    """
    if np.isfinite(arr).all():
        return arr
    _log.warning(
        "audio chunk contains non-finite samples (driver glitch?) — "
        "replacing with silence"
    )
    return np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)


def decode_wav(
    samples: NDArray, fs: int
) -> DecodedImage | None:
    """Decode an audio buffer into a single SSTV image.

    Returns the first image that decodes. A header that isn't a mode in
    ``MODE_TABLE`` (noise, or a mode we don't support), or whose image is
    cut short, is skipped and the search goes on behind it, as in the live
    decoder. If the buffer holds no known header at all, ``sync_detect``
    identifies the mode and first line from line sync. Returns ``None`` if
    nothing in the buffer decodes.

    Works through the buffer a piece at a time, so memory use depends on the
    length of one image rather than of the whole recording.

    Parameters
    ----------
    samples:
        1-D float audio buffer at sample rate ``fs``. Amplitude-invariant.
    fs:
        Sample rate of ``samples`` in Hz. Anything reasonable for SSTV
        works (44.1 kHz and 48 kHz are the common cases).
    """
    arr = np.asarray(samples)
    if arr.ndim != 1 or arr.size == 0:
        return None

    search_from = 0
    known_header = False
    while (vis := _next_header(arr, fs, search_from)) is not None:
        mode = mode_from_vis(vis.code)
        if mode is not None:
            known_header = True
            image = _decode_image_at(
                arr, fs, mode, vis.end, vis.offset_hz, vis.snr_db
            )
            if image is not None:
                return DecodedImage(image=image, mode=mode, vis_code=vis.code)
        # A false header can end inside the leader of a real one, so keep a
        # little of what came before.  The rejected header can't be found
        # again: too little of its own leader is left.
        search_from = max(
            search_from + 1, vis.end - int(_UNKNOWN_VIS_KEEP_S * fs)
        )
    if known_header:
        return None

    # The recording may start mid-image, or noise may obscure the VIS.
    found = _find_sync_lock(arr, fs)
    if found is None:
        return None
    start, lock = found
    spec = MODE_TABLE[lock.mode]
    vis_end = start + _sync_start_vis_end(spec, fs, lock)
    image = _decode_image_at(
        arr, fs, lock.mode, vis_end, lock.offset_hz, lock.snr_db
    )
    if image is None:
        return None
    return DecodedImage(image=image, mode=lock.mode, vis_code=spec.vis_code)


#: VIS search window for ``decode_wav``, and how far consecutive windows
#: overlap.  The overlap must exceed one header (910 ms).
_HEADER_WINDOW_S: float = 30.0
_HEADER_OVERLAP_S: float = 2.0
#: Context around one image: before the VIS end (for the filters to settle),
#: and after the nominal end (clock drift; the sync search looks past the
#: last line).
_IMAGE_LEAD_S: float = 2.0
_IMAGE_TAIL_S: float = 2.0
_IMAGE_STRETCH: float = 1.02


def _next_header(arr: NDArray, fs: int, start: int) -> VisResult | None:
    """First VIS header at or after *start*, with ``end`` relative to ``arr``."""
    window = int(_HEADER_WINDOW_S * fs)
    step = window - int(_HEADER_OVERLAP_S * fs)
    while start < arr.size:
        piece = _sanitize_audio(arr[start : start + window].astype(np.float64))
        found = detect_vis_afc(_bandpass(piece, fs), fs)
        if found is not None:
            return replace(found, end=start + found.end)
        if start + window >= arr.size:
            return None
        start += step
    return None


def _decode_image_at(
    arr: NDArray, fs: int, mode: Mode, vis_end: int, offset_hz: float, snr_db: float
) -> Image.Image | None:
    """Decode the *mode* image whose VIS header ends at sample *vis_end*.

    ``offset_hz`` and ``snr_db`` are measured on the leader or the sync
    pulses. The offset centres the sync bandpass and mixes pixel tones back
    to nominal frequencies. The SNR sets the pixel filter width.
    """
    spec = MODE_TABLE[mode]
    decoder = _PIXEL_DECODERS.get(mode)
    if decoder is None:
        return None
    begin = max(0, vis_end - int(_IMAGE_LEAD_S * fs))
    image_s = spec.line_time_ms / 1000.0 * spec.height * _IMAGE_STRETCH
    end = vis_end + int((image_s + _IMAGE_TAIL_S) * fs)
    piece = _sanitize_audio(arr[begin:end].astype(np.float64))
    vis_end -= begin

    # Limit sync detection to the SSTV band. Otherwise the Hilbert transform
    # includes noise from DC to Nyquist. Pixel filtering uses a narrower band
    # of the raw audio. Zero-phase filtering (``sosfiltfilt``) is mandatory:
    # any group delay would shift sync positions and corrupt the per-line
    # pixel slicing downstream. See ``dsp_utils`` for the band edges.
    filtered = _bandpass(piece, fs, offset_hz)
    line_starts = _line_grid(spec, filtered, fs, vis_end, offset_hz, refine=True)
    # The grid ends at the last complete sync search window.
    # Reject short grids to avoid filling missing rows with black.
    if len(line_starts) < spec.height:
        return None
    inst = baseband_frequency(
        piece,
        fs,
        bandwidth_hz=demod_bandwidth_for_snr(snr_db, spec),
        offset_hz=offset_hz,
    )
    return decoder(inst, fs, spec, line_starts)


#: Idle search window and interval for line sync. The 12 s window covers
#: ``sync_detect.MIN_LINES`` + 1 lines even in Scottie DX (9.5 s).
_SYNC_WINDOW_S: float = 12.0
_SYNC_CHECK_INTERVAL_S: float = 2.0
#: Interference can mimic line sync for minutes. During a sync start,
#: check the last ``_IDLE_WINDOW_S`` of audio for a VIS at this interval.
_VIS_WATCH_INTERVAL_S: float = 1.0


def _find_sync_lock(arr: NDArray, fs: int) -> tuple[int, SyncLock] | None:
    """Return the first line-sync lock in raw audio as ``(window_start, lock)``.

    Search ``_SYNC_WINDOW_S`` windows in half-window steps to limit
    the effect of clock drift on the fold. Each window is filtered on its
    own, so memory use doesn't grow with the recording.
    """
    win = int(_SYNC_WINDOW_S * fs)
    step = win // 2
    start = 0
    while True:
        piece = _sanitize_audio(arr[start : start + win].astype(np.float64))
        lock = detect_line_sync(_bandpass(piece, fs), fs)
        if lock is not None:
            return start, lock
        if start + win >= arr.size:
            return None
        start += step


def _sync_start_vis_end(spec: ModeSpec, fs: int, lock: SyncLock) -> int:
    """Estimate the VIS end from ``lock.first_sync`` relative to the detection buffer.

    Skip lines that start before the buffer. Scottie scans begin before
    sync, and phase refinement can put ``first_sync`` a few samples below
    zero. Skip Robot 36 lines in pairs to start on an even (Cr) line.
    """
    lead = first_sync_offset_samples(spec, fs)
    step = lock.period * (2 if spec.name == Mode.ROBOT_36 else 1)
    first = lock.first_sync
    while first - lead < 0:
        first += step
    return int(round(first - lead))


def _line_grid(
    spec: ModeSpec,
    filtered: NDArray,
    fs: int,
    vis_end: int,
    offset_hz: float,
    *,
    refine: bool,
) -> list[int]:
    """Locate line syncs in bandpassed audio after ``vis_end``.

    ``core.sync_tracker`` uses a matched filter and anchors line 0 at the
    expected offset from the VIS end. With ``refine=True``, search each
    line again using the final fit. For progressive decoding, use
    ``refine=False`` to keep live estimates fixed as audio arrives.
    """
    line_samples = spec.line_time_ms / 1000.0 * fs
    score = sync_score(
        filtered, fs, spec.sync_pulse_ms, spec.sync_porch_ms, offset_hz
    )
    return track_line_starts(
        score,
        fs,
        line_samples,
        spec.height,
        line0_sync_hint(spec, fs, vis_end),
        refine=refine,
        valid_len=score_valid_len(
            filtered.size, fs, spec.sync_pulse_ms, spec.sync_porch_ms
        ),
    )


# === per-mode pixel decoders ===


def _decode_robot36(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    line_starts: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a Robot 36 YCbCr image.

    Delegates per-pixel sampling and YCbCr→RGB to the slowrx port in
    ``core.robot36_dsp`` (the same code the live decoder runs):
    single-sample-with-5-sample-mean reads (no chroma floor, no
    right-edge guard), then slowrx's integer matrix for the colour
    conversion.  See that module's docstring for why this is not the
    shared ``_sample_pixels`` path that every other mode uses.

    ``line_starts`` is the list of sample indices where each scan line
    begins (one per image row, ``spec.height`` long).
    """
    width = spec.width
    height = spec.height

    y_offset_samples = robot36_dsp.Y_OFFSET_MS / 1000.0 * fs
    c_offset_samples = robot36_dsp.C_OFFSET_MS / 1000.0 * fs
    y_scan_samples = robot36_dsp.Y_SCAN_MS / 1000.0 * fs
    c_scan_samples = robot36_dsp.C_SCAN_MS / 1000.0 * fs

    y_plane = np.zeros((height, width), dtype=np.uint8)
    # Cb/Cr neutral midpoint is 128 — initializing to 0 would produce a
    # green tint on any unsampled pixels after YCbCr→RGB conversion.
    cb_plane = np.full((height, width), 128, dtype=np.uint8)
    cr_plane = np.full((height, width), 128, dtype=np.uint8)

    n = inst.size
    for row, line_start in enumerate(line_starts):
        if cancel is not None and cancel.is_set():
            return None
        y_start = line_start + y_offset_samples
        c_start = line_start + c_offset_samples
        y_plane[row] = _robot36_sample_scan(inst, y_start, y_scan_samples, width, n)
        c_row = _robot36_sample_scan(inst, c_start, c_scan_samples, width, n)
        # Even lines (row%2 == 0) carry Cr (R-Y), odd lines carry Cb (B-Y).
        if row % 2 == 0:
            cr_plane[row] = c_row
        else:
            cb_plane[row] = c_row

    # Nearest-neighbour chroma upsample: each line carries only one of
    # Cr / Cb, so copy the missing component from the adjacent line.
    # slowrx's model — we experimented with linear interpolation between
    # rows in the incremental decoder and found it added complexity
    # without meaningful image-quality gain.
    for row in range(height):
        if row % 2 == 0:
            src = row + 1 if row + 1 < height else row - 1
            cb_plane[row] = cb_plane[src]
        else:
            src = row - 1 if row - 1 >= 0 else row + 1
            cr_plane[row] = cr_plane[src]

    rgb = _robot36_ycbcr_to_rgb(y_plane, cb_plane, cr_plane)
    # ``mode=`` omitted: Pillow 13 deprecates it; autodetection on a
    # (H, W, 3) uint8 array produces RGB, which is what we want.
    return Image.fromarray(rgb)


def _decode_martin_rgb(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    line_starts: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a Martin-family RGB image.

    Martin layout (LINE_START, ``color_layout=("G","B","R")``):
    one sync pulse at the line start, followed by four equal porches
    interleaved with three channel scans in G→B→R order::

        SYNC → PORCH → G_scan → PORCH → B_scan → PORCH → R_scan → PORCH

    Scan time is derived from the spec:
    ``scan_ms = (line_time − sync − 4×porch) / 3``

    Handles M1 (320×256, ~114 s), M2 (320×256, ~58 s) and the 320×128
    M3 / M4 — any Martin variant whose ModeSpec is structured this way.
    M2 and M4 differ from M1 and M3 only in scan time: they run the same
    320 columns at half the pixel dwell, so nothing here special-cases
    them; ``scan_ms`` falls out of the spec's ``line_time_ms``.
    """
    width = spec.width
    height = spec.height
    sync_ms = spec.sync_pulse_ms
    porch_ms = spec.sync_porch_ms
    scan_ms = (spec.line_time_ms - sync_ms - 4 * porch_ms) / 3

    g_offset_ms = sync_ms + porch_ms
    b_offset_ms = g_offset_ms + scan_ms + porch_ms
    r_offset_ms = b_offset_ms + scan_ms + porch_ms

    g_offset = g_offset_ms / 1000.0 * fs
    b_offset = b_offset_ms / 1000.0 * fs
    r_offset = r_offset_ms / 1000.0 * fs
    scan_samples = scan_ms / 1000.0 * fs

    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    n = inst.size
    for row, line_start in enumerate(line_starts):
        if cancel is not None and cancel.is_set():
            return None
        rgb[row, :, 1] = _sample_pixels(
            inst, line_start + g_offset, scan_samples, width, n
        )
        rgb[row, :, 2] = _sample_pixels(
            inst, line_start + b_offset, scan_samples, width, n
        )
        rgb[row, :, 0] = _sample_pixels(
            inst, line_start + r_offset, scan_samples, width, n
        )

    return Image.fromarray(rgb)


def _decode_scottie_rgb(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    sync_indices: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a Scottie-family RGB image.

    Scottie's defining oddity: the SYNC pulse sits **between blue and
    red** within each line (``BEFORE_RED``). Spec layout (v0.6.14 audit
    D-L3; see ``modes.py``)::

        SEP → G_scan → SEP → B_scan → SYNC → PORCH → R_scan

    Each per-line index lands on the leading edge of the between-B-and-R
    sync. The decoder steps backward to reach G and B, forward for R.

    Scan time: ``scan_ms = (line_time − sync − 3×sep) / 3``

    Handles S1 (320×256, ~110 s), S2 (320×256, ~71 s), DX (320×256,
    ~269 s), and the 320×128 S3 / S4.  As with Martin, the half-time
    variants are the same width at half the pixel dwell.
    """
    width = spec.width
    height = spec.height
    sync_ms = spec.sync_pulse_ms
    porch_ms = spec.sync_porch_ms
    scan_ms = (spec.line_time_ms - sync_ms - 3 * porch_ms) / 3

    # Offsets relative to the detected SYNC position. (Channel *starts*
    # are where PySSTV's old split put them too, so pre-v0.6.16 Open-SSTV
    # audio still decodes — minus ~3.5 px of porch at each channel end.)
    g_offset_ms = -(scan_ms + porch_ms + scan_ms)
    b_offset_ms = -scan_ms
    r_offset_ms = sync_ms + porch_ms

    g_offset = g_offset_ms / 1000.0 * fs
    b_offset = b_offset_ms / 1000.0 * fs
    r_offset = r_offset_ms / 1000.0 * fs
    scan_samples = scan_ms / 1000.0 * fs

    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    n = inst.size
    for row, sync_idx in enumerate(sync_indices):
        if cancel is not None and cancel.is_set():
            return None
        rgb[row, :, 1] = _sample_pixels(
            inst, sync_idx + g_offset, scan_samples, width, n
        )
        rgb[row, :, 2] = _sample_pixels(
            inst, sync_idx + b_offset, scan_samples, width, n
        )
        rgb[row, :, 0] = _sample_pixels(
            inst, sync_idx + r_offset, scan_samples, width, n
        )

    return Image.fromarray(rgb)


def _decode_wraase_rgb(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    line_starts: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a Wraase SC2-family RGB image.

    Wraase SC2 layout (LINE_START, ``color_layout=("R","G","B")``):
    one sync pulse, a single porch before the first channel only, then
    three back-to-back channel scans with no inter-channel gaps::

        SYNC → PORCH → R_scan → G_scan → B_scan

    Scan time: ``scan_ms = (line_time − sync − porch) / 3``

    Handles SC2-120 (320×256, ~122 s) and SC2-180 (320×256, ~183 s).
    """
    width = spec.width
    height = spec.height
    sync_ms = spec.sync_pulse_ms
    porch_ms = spec.sync_porch_ms
    scan_ms = (spec.line_time_ms - sync_ms - porch_ms) / 3

    r_offset_ms = sync_ms + porch_ms
    g_offset_ms = r_offset_ms + scan_ms
    b_offset_ms = g_offset_ms + scan_ms

    r_offset = r_offset_ms / 1000.0 * fs
    g_offset = g_offset_ms / 1000.0 * fs
    b_offset = b_offset_ms / 1000.0 * fs
    scan_samples = scan_ms / 1000.0 * fs

    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    n = inst.size
    for row, line_start in enumerate(line_starts):
        if cancel is not None and cancel.is_set():
            return None
        rgb[row, :, 0] = _sample_pixels(
            inst, line_start + r_offset, scan_samples, width, n
        )
        rgb[row, :, 1] = _sample_pixels(
            inst, line_start + g_offset, scan_samples, width, n
        )
        rgb[row, :, 2] = _sample_pixels(
            inst, line_start + b_offset, scan_samples, width, n
        )

    return Image.fromarray(rgb)


def _decode_pasokon_rgb(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    line_starts: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a Pasokon-family RGB image.

    Pasokon layout (LINE_START, ``color_layout=("R","G","B")``):
    one sync pulse followed by four equal inter-channel gaps (one before
    each channel and one trailing)::

        SYNC → GAP → R_scan → GAP → G_scan → GAP → B_scan → GAP

    ``spec.sync_porch_ms`` holds the inter-channel gap value.
    Scan time: ``scan_ms = (line_time − sync − 4×gap) / 3``

    Handles P3 (~203 s), P5 (~304 s), and P7 (~406 s), all 640×496.
    """
    width = spec.width
    height = spec.height
    sync_ms = spec.sync_pulse_ms
    gap_ms = spec.sync_porch_ms   # stored as sync_porch_ms per modes.py convention
    scan_ms = (spec.line_time_ms - sync_ms - 4 * gap_ms) / 3

    r_offset_ms = sync_ms + gap_ms
    g_offset_ms = r_offset_ms + scan_ms + gap_ms
    b_offset_ms = g_offset_ms + scan_ms + gap_ms

    r_offset = r_offset_ms / 1000.0 * fs
    g_offset = g_offset_ms / 1000.0 * fs
    b_offset = b_offset_ms / 1000.0 * fs
    scan_samples = scan_ms / 1000.0 * fs

    rgb = np.zeros((height, width, 3), dtype=np.uint8)
    n = inst.size
    for row, line_start in enumerate(line_starts):
        if cancel is not None and cancel.is_set():
            return None
        rgb[row, :, 0] = _sample_pixels(
            inst, line_start + r_offset, scan_samples, width, n
        )
        rgb[row, :, 1] = _sample_pixels(
            inst, line_start + g_offset, scan_samples, width, n
        )
        rgb[row, :, 2] = _sample_pixels(
            inst, line_start + b_offset, scan_samples, width, n
        )

    return Image.fromarray(rgb)


def _decode_pd(
    inst: NDArray,
    fs: int,
    spec: ModeSpec,
    super_starts: list[int],
    *,
    cancel: threading.Event | None = None,
) -> Image.Image | None:
    """Slice a frequency track into a PD-family YCbCr image.

    PD layout (LINE_START, ``color_layout=("Y0","Cr","Cb","Y1")``):
    one sync pulse covers **two** image rows (line-pair format). Each
    super-line contains four equal-length channel scans::

        SYNC → PORCH → Y0_scan → Cr_scan → Cb_scan → Y1_scan

    ``spec.height`` is ``actual_image_height // 2`` (number of sync pulses).
    The output image is ``spec.width × (spec.height * 2)`` pixels.

    Channel scan time: ``ch_ms = (line_time − sync − porch) / 4``

    Handles PD 90/120/160/180/240/290.
    """
    width = spec.width
    n_pairs = spec.height            # stored as actual_height // 2
    height = n_pairs * 2             # true image height

    sync_ms = spec.sync_pulse_ms
    porch_ms = spec.sync_porch_ms
    ch_ms = (spec.line_time_ms - sync_ms - porch_ms) / 4

    y0_off_ms = sync_ms + porch_ms
    cr_off_ms = y0_off_ms + ch_ms
    cb_off_ms = cr_off_ms + ch_ms
    y1_off_ms = cb_off_ms + ch_ms

    y0_off = y0_off_ms / 1000.0 * fs
    cr_off = cr_off_ms / 1000.0 * fs
    cb_off = cb_off_ms / 1000.0 * fs
    y1_off = y1_off_ms / 1000.0 * fs
    ch_span = ch_ms / 1000.0 * fs

    y_plane = np.zeros((height, width), dtype=np.uint8)
    cr_plane = np.full((height, width), 128, dtype=np.uint8)
    cb_plane = np.full((height, width), 128, dtype=np.uint8)

    n = inst.size
    for pair_idx, sup in enumerate(super_starts):
        if cancel is not None and cancel.is_set():
            return None
        row_even = pair_idx * 2
        row_odd = row_even + 1
        if row_odd >= height:
            break
        y_plane[row_even] = _sample_pixels(inst, sup + y0_off, ch_span, width, n)
        y_plane[row_odd] = _sample_pixels(inst, sup + y1_off, ch_span, width, n)
        cr_row = _sample_pixels(inst, sup + cr_off, ch_span, width, n, chroma=True)
        cb_row = _sample_pixels(inst, sup + cb_off, ch_span, width, n, chroma=True)
        # Both rows in the pair share the pair's chroma (nearest-neighbour upsample).
        cr_plane[row_even] = cr_row
        cr_plane[row_odd] = cr_row
        cb_plane[row_even] = cb_row
        cb_plane[row_odd] = cb_row

    ycbcr = np.stack([y_plane, cb_plane, cr_plane], axis=-1)
    return Image.frombytes("YCbCr", (width, height), ycbcr.tobytes()).convert("RGB")


_PIXEL_DECODERS: dict[Mode, Callable[..., Image.Image | None]] = {
    Mode.ROBOT_36: _decode_robot36,
    # Martin family
    Mode.MARTIN_M1: _decode_martin_rgb,
    Mode.MARTIN_M2: _decode_martin_rgb,
    Mode.MARTIN_M3: _decode_martin_rgb,
    Mode.MARTIN_M4: _decode_martin_rgb,
    # Scottie family
    Mode.SCOTTIE_S1: _decode_scottie_rgb,
    Mode.SCOTTIE_S2: _decode_scottie_rgb,
    Mode.SCOTTIE_DX: _decode_scottie_rgb,
    Mode.SCOTTIE_S3: _decode_scottie_rgb,
    Mode.SCOTTIE_S4: _decode_scottie_rgb,
    # PD family (YCbCr line-pair)
    Mode.PD_50: _decode_pd,
    Mode.PD_90: _decode_pd,
    Mode.PD_120: _decode_pd,
    Mode.PD_160: _decode_pd,
    Mode.PD_180: _decode_pd,
    Mode.PD_240: _decode_pd,
    Mode.PD_290: _decode_pd,
    # Wraase SC2 family
    Mode.WRAASE_SC2_120: _decode_wraase_rgb,
    Mode.WRAASE_SC2_180: _decode_wraase_rgb,
    # Pasokon family
    Mode.PASOKON_P3: _decode_pasokon_rgb,
    Mode.PASOKON_P5: _decode_pasokon_rgb,
    Mode.PASOKON_P7: _decode_pasokon_rgb,
}

# Fail loudly at import time if a Mode was added to the enum without a
# corresponding pixel decoder entry, rather than silently returning None
# when a user tries to receive that mode.
_missing_decoder = set(Mode) - set(_PIXEL_DECODERS)
assert not _missing_decoder, (
    f"Decoder missing for Mode(s): {_missing_decoder}. "
    "Add an entry to _PIXEL_DECODERS in decoder.py."
)


# === partial (progressive) decode helpers ===


def _trim_to_buffer(line_starts: list[int], buf_size: int) -> list[int]:
    """Keep only line starts that fall within the audio buffer.

    Sync can arrive before all the pixels in a line. Exclude starts
    outside the buffer so zero-filled windows from ``_sample_pixels``
    don't count toward progress.
    """
    return [ls for ls in line_starts if 0 <= ls < buf_size]


def _partial_decode(
    mode: Mode,
    spec: ModeSpec,
    filtered: NDArray,
    fs: int,
    vis_end: int,
    offset_hz: float = 0.0,
    *,
    audio: NDArray | None = None,
    demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ,
    cancel: threading.Event | None = None,
) -> tuple[Image.Image, int, int] | None:
    """Decode the lines available in the current buffer.

    Use bandpassed ``filtered`` for line timing and raw ``audio`` for pixels.
    If ``audio`` is absent, use ``filtered`` for both. ``demod_bw_hz`` sets
    the pixel filter width.

    Returns ``(image, lines_decoded, lines_total)`` or ``None`` if no
    sync candidates are usable yet or if ``cancel`` is set. The image is
    always full-size (``spec.width × spec.height``) with black rows for
    undecoded lines.

    Keep ``refine=False`` during progressive decoding so each position
    depends only on audio available at that line. Refitting as more audio
    arrives would shift earlier rows. For final slant correction,
    ``RxWorker._dispatch`` calls ``decode_wav`` to refine the entire grid
    before saving.
    """
    line_starts = _line_grid(spec, filtered, fs, vis_end, offset_hz, refine=False)
    if cancel is not None and cancel.is_set():
        return None
    usable = _trim_to_buffer(line_starts, filtered.size)
    if not usable:
        return None
    inst = baseband_frequency(
        filtered if audio is None else audio,
        fs,
        bandwidth_hz=demod_bw_hz,
        offset_hz=offset_hz,
    )

    decoder_fn = _PIXEL_DECODERS.get(mode)
    if decoder_fn is None:
        return None

    image = decoder_fn(inst, fs, spec, usable, cancel=cancel)
    if image is None:
        return None
    return (image, len(usable), spec.height)


# === streaming wrapper ===

#: Maximum audio retained while hunting for a VIS header (IDLE state).
#: The complete VIS sequence (300 ms leader + 10 ms break + 300 ms
#: leader + ten 30 ms bits) lasts 910 ms. A 3 s window holds over
#: three headers and uses about 1.1 MB or less at 48 kHz.
_IDLE_WINDOW_S: float = 3.0

#: Overlap after an unknown VIS code to preserve the next leader.
_UNKNOWN_VIS_KEEP_S: float = 0.2


@dataclass(frozen=True, slots=True)
class ImageStarted:
    """Emitted when a VIS header is decoded and a mode is locked."""

    mode: Mode
    vis_code: int


@dataclass(frozen=True, slots=True)
class ImageProgress:
    """Emitted during progressive decode with a partial image.

    The ``image`` is full-size (mode-native width × height) with black
    rows for lines not yet decoded. ``lines_decoded / lines_total``
    gives the completion fraction for progress display.
    """

    image: Image.Image
    mode: Mode
    vis_code: int
    lines_decoded: int
    lines_total: int


@dataclass(frozen=True, slots=True)
class ImageComplete:
    """Emitted when a full image has been decoded from the buffered audio."""

    image: Image.Image
    mode: Mode
    vis_code: int


@dataclass(frozen=True, slots=True)
class ImageInterrupted:
    """Emitted when a new VIS header interrupts the current image.

    A header can interrupt an image joined by sync start or any image
    after signal loss. This event immediately precedes ``ImageStarted``
    for the next image.

    The last ``ImageProgress`` contains the partial image. ``audio``
    contains its recording, or ``None`` if no recording is available.
    """

    mode: Mode
    vis_code: int
    audio: NDArray[np.float64] | None


@dataclass(frozen=True, slots=True)
class DecodeError:
    """Emitted when the buffered audio contains a recognizable header
    but the per-mode decode failed (truncated buffer, unsupported mode)."""

    message: str


DecoderEvent = (
    ImageStarted | ImageProgress | ImageComplete | ImageInterrupted | DecodeError
)


class _DecoderState(Enum):
    """Internal state machine for progressive decode."""

    IDLE = "idle"  # Hunting for VIS header
    DECODING = "decoding"  # VIS locked, accumulating lines


class Decoder:
    """Streaming SSTV decoder with progressive image output.

    Buffers audio chunks via ``feed(samples)``; the UI worker calls
    ``feed`` from its own thread as audio arrives. Each ``feed`` call
    returns a (possibly empty) list of ``DecoderEvent`` objects so the
    caller can react without polling.

    The decoder is a two-state machine:

    * **IDLE** — hunting for a VIS header. Each ``feed`` runs bandpass +
      ``detect_vis_afc`` on the rolling window. On success, emits
      ``ImageStarted`` and transitions to DECODING.
    * **DECODING** — VIS is locked, accumulating scan lines.

      *Default path* (``incremental_decode=True``): each ``feed`` passes
      only the new chunk to the per-mode ``IncrementalDecoder`` (O(chunk);
      the retained audio is just appended to a list for the re-decode
      snapshot).
      The decoder emits one ``ImageProgress`` per newly completed row,
      so the image appears line-by-line in O(1 line period) per flush.
      All 22 supported modes use this path.

      *Batch fallback* (``incremental_decode=False``): each ``feed``
      reruns bandpass + demod + sync + pixel decode over the full
      growing buffer. CPU cost is O(N) per flush → O(N²) total.

      In both cases the decoder emits ``ImageComplete`` when all scan
      lines are present, then auto-resets to IDLE and re-feeds whatever
      audio followed the image (so back-to-back images in one buffer all
      decode).

    With ``sync_start=True``, ``_try_sync_start`` checks the last
    ``_SYNC_WINDOW_S`` of idle audio every ``_SYNC_CHECK_INTERVAL_S``.
    Decoding starts at the first detected line. The RX watchdog ends
    the image if too few lines arrive. A recognised VIS header can
    interrupt an image joined by sync start or any image after signal
    loss. The decoder emits ``ImageInterrupted`` followed by
    ``ImageStarted`` for the next image, without an ``ImageComplete``.
    """

    def __init__(
        self,
        fs: int,
        *,
        weak_signal: bool = False,
        incremental_decode: bool = True,
        sync_start: bool = False,
    ) -> None:
        if fs <= 0:
            raise ValueError(f"Sample rate must be positive (got {fs})")
        self._fs = fs
        self._weak_signal = weak_signal
        self._sync_start = sync_start
        # Keep ``_SYNC_WINDOW_S`` of idle audio separate from the 3 s VIS
        # window and count samples since the last sync check.
        self._sync_hist: list[np.ndarray] = []
        self._sync_hist_n: int = 0
        self._since_sync_check: int = 0
        # During a sync start, retain recent audio and count samples
        # between VIS checks so a known header can replace the image.
        self._from_sync_start: bool = False
        self._vis_watch: list[np.ndarray] = []
        self._vis_watch_n: int = 0
        self._since_vis_watch: int = 0
        # Whether the last VIS check found the signal lost.
        self._was_lost: bool = False
        self._incremental_decode = incremental_decode
        self._buffer: list[np.ndarray] = []
        self._state = _DecoderState.IDLE
        # Set when VIS is detected (DECODING state):
        self._vis_code: int = 0
        self._mode: Mode | None = None
        self._spec: ModeSpec | None = None
        self._vis_end: int = 0
        #: Tuning error (AFC), in Hz, from the VIS leader or the sync pulses.
        self._offset_hz: float = 0.0
        self._demod_bw_hz: float = DEMOD_BW_DEFAULT_HZ
        self._last_lines: int = 0
        # Retained after a complete decode for a high-quality re-decode pass.
        self._last_complete_buffer: np.ndarray | None = None
        # Optional cancellation event — set from the GUI thread to interrupt
        # an in-flight decode.  The RxWorker owns the Event and wires it here.
        self._cancel: threading.Event | None = None
        # Running sample count of ``_buffer`` (v0.6.14 audit D-M1: so the
        # hot path never has to concatenate or re-sum the chunk list).
        self._buffered: int = 0
        # Incremental decoder instance — used when incremental_decode is True.
        # Annotated against the IncrementalDecoder Protocol so mypy accepts
        # any concrete backend (Scottie, Martin, PD, Wraase, Pasokon, Robot 36).
        self._incremental_dec: IncrementalDecoder | None = None
        # High-water mark for lines_decoded; prevents backward progress events
        # from Robot 36 per-line back-fill re-emissions.
        self._incremental_max_row: int = 0
        # v0.4.0 audit medium #10: set when the DECODING-state buffer cap
        # trimmed retained audio — the full-fidelity re-decode buffer is
        # then incomplete and must not be offered at completion.
        self._retained_buffer_trimmed: bool = False

    @property
    def sample_rate(self) -> int:
        return self._fs

    def _enforce_decoding_buffer_cap(self) -> None:
        """Bound the DECODING-state buffer on the incremental path.

        v0.4.0 audit medium #10 (reproduced): a VIS lock followed by
        dead carrier grew the retained buffer without limit — ~2.8 GB
        per hour for a headless caller of the streaming API — with an
        O(N²) ``_joined()`` concat on top.  The retained audio's only
        DECODING-state consumer is the full-fidelity re-decode snapshot
        at completion, so past a generous cap (mode duration × 1.5 +
        10 s, mirroring the RX watchdog's total-elapsed budget) we drop
        the head and simply withhold that snapshot for this image.

        The legacy batch path (``incremental_decode=False``) re-decodes
        from the VIS on every flush and structurally needs the whole
        buffer — it stays uncapped and remains bounded by the caller's
        watchdog, as before.
        """
        if (
            self._state != _DecoderState.DECODING
            or not self._incremental_decode
            or self._incremental_dec is None
            or self._spec is None
        ):
            return
        cap = int((self._spec.total_duration_s * 1.5 + 10.0) * self._fs)
        if self._buffered <= cap:
            return
        self._set_buffer(self._joined()[self._buffered - cap:])
        if not self._retained_buffer_trimmed:
            self._retained_buffer_trimmed = True
            _log.warning(
                "decode buffer exceeded %.0f s cap (stalled decode?) — "
                "trimming; the full-quality re-decode pass will be "
                "unavailable for this image",
                cap / self._fs,
            )

    def last_complete_buffer(self) -> np.ndarray | None:
        """Return the raw audio that produced the most recent ``ImageComplete``.

        Survives ``reset()`` so the caller can grab it after the event.
        Returns ``None`` before any image has been fully decoded.
        """
        return self._last_complete_buffer

    def consume_last_buffer(self) -> np.ndarray | None:
        """Return and clear the last-complete-buffer, freeing its memory.

        Use this instead of ``last_complete_buffer()`` when the caller
        is done with the raw audio after a re-decode pass.
        """
        buf = self._last_complete_buffer
        self._last_complete_buffer = None
        return buf

    def partial_buffer(self) -> np.ndarray | None:
        """Return the current image's audio, or ``None`` when idle.

        The RX watchdog can retain this recording for a partial image.
        ``reset()`` and later feeds replace the array without modifying it.
        """
        if self._state != _DecoderState.DECODING or self._buffered == 0:
            return None
        return self._joined()

    def set_cancel_event(self, event: threading.Event | None) -> None:
        """Register a ``threading.Event`` that can interrupt in-flight decodes.

        Thread-safe: the event can be set from the GUI thread while ``feed``
        is executing on the worker thread.  When the event is set the decoder
        aborts at the next checkpoint (after bandpass, after demodulation,
        after sync detection, or between pixel-decoder rows) and returns an
        empty event list. VIS and line-sync searches run to completion.
        Cancellation discards any sync lock or VIS takeover found during
        the search. Pass ``None`` to detach the event.
        """
        self._cancel = event

    def _is_cancelled(self) -> bool:
        """Return True if the registered cancel event has been set."""
        return self._cancel is not None and self._cancel.is_set()

    def feed(self, samples: NDArray) -> list[DecoderEvent]:
        """Append a chunk of audio and return any decoder events it
        triggered. Safe to call from a worker thread.

        In IDLE state, hunts for a VIS header and emits ``ImageStarted``
        on success. In DECODING state, decodes available lines and emits
        ``ImageProgress`` for each new batch of lines, followed by
        ``ImageComplete`` when the image is fully decoded (which
        auto-resets to IDLE).
        """
        arr = np.asarray(samples, dtype=np.float64)
        if arr.ndim != 1:
            return [DecodeError(f"feed expected 1-D, got {arr.ndim}-D")]
        if arr.size > 0:
            arr = _sanitize_audio(arr)
            self._buffer.append(arr)
            self._buffered += arr.size
            self._enforce_decoding_buffer_cap()

        if self._buffered == 0:
            return []

        if self._state == _DecoderState.IDLE:
            if self._sync_start and arr.size > 0:
                self._push_sync_history(arr)
            return self._feed_idle(self._joined())
        if arr.size > 0:
            took_over = self._watch_for_vis(arr)
            if took_over is not None:
                return took_over
        if self._incremental_decode and self._incremental_dec is not None:
            # v0.6.14 audit D-M1: the incremental backend only ever needs
            # the new chunk. This used to re-concatenate the whole retained
            # buffer on every 0.1 s feed (O(N²); ~31 ms + 100 MB of
            # allocation per feed late in a PD-290 / P7 image) only to
            # slice the tail back off it.
            return self._feed_decoding_incremental(arr)
        return self._feed_decoding(self._joined())

    def _feed_idle(self, joined: NDArray) -> list[DecoderEvent]:
        """Hunt for a VIS header in the buffered audio."""
        filtered = _bandpass(joined, self._fs)
        vis_result = detect_vis_afc(
            filtered, self._fs, weak_signal=self._weak_signal
        )
        if vis_result is None:
            # No VIS found yet. Trim the buffer to a rolling window so
            # that long listening sessions don't exhaust memory.
            max_samples = int(_IDLE_WINDOW_S * self._fs)
            if joined.size > max_samples:
                self._set_buffer(joined[-max_samples:])
            return self._try_sync_start()

        vis_code, vis_end = vis_result.code, vis_result.end
        mode = mode_from_vis(vis_code)
        if mode is None:
            # Unknown VIS code is a noise false-positive — VIS 0x00 (all
            # zeros, even parity) is the most common case and can occur when
            # silence or loopback audio is misread. Drop samples up to the
            # detected header end, stay in IDLE, and keep hunting. Never
            # emit a DecodeError for this: false VIS detections are expected
            # on low-SNR or silent inputs and should not alarm the user.
            #
            # Retain ``_UNKNOWN_VIS_KEEP_S`` before vis_end for the next feed.
            # A false detection can overlap the next 1900 Hz leader by ~100 ms.
            keep_start = max(0, vis_end - int(_UNKNOWN_VIS_KEEP_S * self._fs))
            self._set_buffer(joined[keep_start:])
            return []

        return self._begin_image(
            joined,
            mode,
            vis_code,
            vis_end,
            vis_result.offset_hz,
            demod_bandwidth_for_snr(vis_result.snr_db, MODE_TABLE[mode]),
        )

    def _watch_for_vis(self, arr: NDArray[np.float64]) -> list[DecoderEvent] | None:
        """Check recent audio for a VIS header that can interrupt the current image.

        Check every ``_VIS_WATCH_INTERVAL_S`` during a sync start or
        after signal loss. ``arr`` contains the latest audio samples.

        Return ``None`` to continue decoding the current image. Otherwise,
        return ``ImageInterrupted`` followed by the events for the new image.
        """
        self._since_vis_watch += arr.size
        if self._from_sync_start:
            self._vis_watch.append(arr)
            self._vis_watch_n += arr.size
            cap = int(_IDLE_WINDOW_S * self._fs)
            while self._vis_watch_n - self._vis_watch[0].size >= cap:
                self._vis_watch_n -= self._vis_watch.pop(0).size
        if self._since_vis_watch < int(_VIS_WATCH_INTERVAL_S * self._fs):
            return None
        self._since_vis_watch = 0
        if self._from_sync_start:
            # Trim to ``cap`` samples even if the entire window is in one chunk.
            window = np.concatenate(self._vis_watch)[-cap:]
            self._vis_watch = [window]
            self._vis_watch_n = window.size
        else:
            lost_window = self._lost_signal_window()
            if lost_window is None:
                return None
            window = lost_window
        vis_result = detect_vis_afc(
            _bandpass(window, self._fs), self._fs, weak_signal=self._weak_signal
        )
        if vis_result is None or self._is_cancelled():
            return None
        mode = mode_from_vis(vis_result.code)
        if mode is None:
            return None
        _log.info(
            "VIS for %s while decoding %s; switching to it",
            mode.value,
            self._mode.value if self._mode is not None else "image",
        )
        interrupted = ImageInterrupted(
            mode=self._mode,  # type: ignore[arg-type]  # set while decoding
            vis_code=self._vis_code,
            audio=self.partial_buffer(),
        )
        self.reset()
        self._set_buffer(window)
        started = self._begin_image(
            window,
            mode,
            vis_result.code,
            vis_result.end,
            vis_result.offset_hz,
            demod_bandwidth_for_snr(vis_result.snr_db, MODE_TABLE[mode]),
        )
        return [interrupted, *started]

    def _lost_signal_window(self) -> NDArray[np.float64] | None:
        """Return buffered audio to search after signal loss, or ``None`` if unavailable.

        The first search includes the interval before loss was detected.
        The search excludes the current image's own VIS header.
        """
        dec = self._incremental_dec
        if dec is None or not dec.signal_lost:
            self._was_lost = False
            return None
        # The loss shows only once most of the tracker's window is bad, so a
        # header may already have passed. Look back over it the first time.
        back_s = _IDLE_WINDOW_S + (0.0 if self._was_lost else dec.lost_window_s)
        self._was_lost = True
        n = int(back_s * self._fs)
        if not self._retained_buffer_trimmed:
            # Leave out this image's own header, or it would restart itself.
            n = min(n, self._buffered - self._vis_end)
        return self._tail(n) if n > 0 else None

    def _push_sync_history(self, arr: NDArray) -> None:
        """Keep the last ``_SYNC_WINDOW_S`` of idle audio for sync detection."""
        self._sync_hist.append(arr)
        self._sync_hist_n += arr.size
        self._since_sync_check += arr.size
        cap = int(_SYNC_WINDOW_S * self._fs)
        while self._sync_hist_n - self._sync_hist[0].size >= cap:
            self._sync_hist_n -= self._sync_hist.pop(0).size
        if self._sync_hist_n > cap:
            head = self._sync_hist[0]
            cut = self._sync_hist_n - cap
            self._sync_hist[0] = head[cut:]
            self._sync_hist_n -= cut

    def _clear_sync_history(self) -> None:
        self._sync_hist.clear()
        self._sync_hist_n = 0
        self._since_sync_check = 0

    def _try_sync_start(self) -> list[DecoderEvent]:
        """Start decoding at the first line with a detected sync pulse.

        Run ``sync_detect.detect_line_sync`` every ``_SYNC_CHECK_INTERVAL_S``
        of idle audio. On lock, use the history as the decode buffer and
        treat the first line as the VIS end. Rows fill from the top until
        completion or the RX watchdog timeout.
        """
        if not self._sync_start or self._since_sync_check < int(
            _SYNC_CHECK_INTERVAL_S * self._fs
        ):
            return []
        self._since_sync_check = 0
        if len(self._sync_hist) > 1:
            self._sync_hist = [np.concatenate(self._sync_hist)]
        if not self._sync_hist:
            return []
        hist = self._sync_hist[0]
        lock = detect_line_sync(_bandpass(hist, self._fs), self._fs)
        if lock is None or self._is_cancelled():
            return []
        spec = MODE_TABLE[lock.mode]
        vis_end = _sync_start_vis_end(spec, self._fs, lock)
        _log.info(
            "no VIS: recognised %s from line sync (%d lines, z=%.0f, offset %+.0f Hz, "
            "SNR %.1f dB); decoding from %.1f s back",
            lock.mode.value,
            lock.lines,
            lock.z,
            lock.offset_hz,
            lock.snr_db,
            (hist.size - vis_end) / self._fs,
        )
        self._set_buffer(hist)
        # Preserve any VIS already in progress. Initialise the search before
        # ``_begin_image`` so an immediate completion clears this state before
        # the remaining audio starts another image.
        self._from_sync_start = True
        tail = hist[-int(_IDLE_WINDOW_S * self._fs):]
        self._vis_watch = [tail]
        self._vis_watch_n = tail.size
        self._since_vis_watch = 0
        return self._begin_image(
            hist,
            lock.mode,
            spec.vis_code,
            vis_end,
            lock.offset_hz,
            demod_bandwidth_for_snr(lock.snr_db, spec),
        )

    def _begin_image(
        self,
        joined: NDArray,
        mode: Mode,
        vis_code: int,
        vis_end: int,
        offset_hz: float,
        demod_bw_hz: float,
    ) -> list[DecoderEvent]:
        """Decode ``joined`` from ``vis_end`` using ``mode``."""
        self._clear_sync_history()
        spec = MODE_TABLE[mode]
        self._state = _DecoderState.DECODING
        self._vis_code = vis_code
        self._mode = mode
        self._spec = spec
        self._vis_end = vis_end
        self._offset_hz = offset_hz
        self._demod_bw_hz = demod_bw_hz
        self._last_lines = 0

        # Keep the full buffer including the VIS header so that the
        # high-quality single-pass re-decode in RxWorker._dispatch can
        # use decode_wav() on last_complete_buffer() to recover the VIS or
        # line sync. IDLE retains up to 3 s before a VIS start or
        # ``_SYNC_WINDOW_S`` for a sync start.

        events: list[DecoderEvent] = [
            ImageStarted(mode=mode, vis_code=vis_code)
        ]

        # Incremental decode path — covers all 22 modes (Scottie, Martin,
        # PD, Wraase, Pasokon, Robot 36).  ``make_incremental_decoder``
        # has an entry for every Mode value, so when this branch is taken
        # ``inc`` is never None — but we assert defensively to make any
        # future Mode addition that misses the factory fail loudly at
        # first RX rather than silently falling through to the batch
        # path (OP-07: stale comment removed; the old fallthrough was
        # dead code).
        if self._incremental_decode:
            # Lazy import avoids a circular dependency at module load time.
            from open_sstv.core.incremental_decoder import (  # noqa: PLC0415
                make_incremental_decoder,
            )
            inc = make_incremental_decoder(
                spec,
                self._fs,
                vis_end_abs=vis_end,
                start_abs=0,
                offset_hz=self._offset_hz,
                demod_bw_hz=self._demod_bw_hz,
            )
            assert inc is not None, (
                f"make_incremental_decoder returned None for known mode "
                f"{mode!r} — add a backend in incremental_decoder.py."
            )
            self._incremental_dec = inc
            # Pre-feed audio before VIS so the first line's window has
            # the full FILTER_MARGIN of sosfiltfilt padding from the start.
            pre_vis = joined[:vis_end]
            if pre_vis.size > 0:
                self._incremental_dec.feed(pre_vis)
            # Process any post-VIS audio already in the buffer so that
            # callers who feed all samples in a single call still get
            # progress/complete events (same behaviour as the batch path).
            events.extend(self._feed_decoding_incremental(joined[vis_end:]))
            return events

        # Batch path: try an immediate partial decode — the buffer may already
        # contain a few scan lines (or even a full image if the caller
        # fed a large chunk).
        filtered = _bandpass(joined, self._fs, self._offset_hz)
        progress_events = self._decode_progress(
            filtered, joined, mode, spec, vis_code
        )
        events.extend(progress_events)
        return events

    def _feed_decoding(self, joined: NDArray) -> list[DecoderEvent]:
        """Decode available lines from the growing audio buffer."""
        if self._incremental_decode and self._incremental_dec is not None:
            return self._feed_decoding_incremental(joined)

        filtered = _bandpass(joined, self._fs, self._offset_hz)
        if self._is_cancelled():
            return []
        return self._decode_progress(
            filtered, joined, self._mode, self._spec, self._vis_code  # type: ignore[arg-type]
        )

    def _feed_decoding_incremental(self, new_audio: NDArray) -> list[DecoderEvent]:
        """Incremental decode: feed only ``new_audio`` (audio not yet seen
        by the streaming backend) and translate its rows into events."""
        if self._is_cancelled():
            return []
        assert self._incremental_dec is not None  # guarded by caller
        assert self._mode is not None
        assert self._spec is not None

        if new_audio.size == 0:
            return []

        line_tuples = self._incremental_dec.feed(new_audio)

        events: list[DecoderEvent] = []
        image_height = self._incremental_dec.image_height
        max_row = self._incremental_max_row
        for row_idx, _rgb in line_tuples:
            # Only emit progress when lines_decoded would advance.  Robot 36
            # per-line back-fill re-emits the previous row after each new row
            # arrives (chroma neighbour update); without this guard the
            # progress counter ticks backward, causing UI flicker.
            if row_idx + 1 <= max_row:
                continue
            max_row = row_idx + 1
            img = self._incremental_dec.get_image()
            events.append(
                ImageProgress(
                    image=img.copy(),
                    mode=self._mode,
                    vis_code=self._vis_code,
                    # L2: defensive bound — ``max_row`` is set from
                    # ``row_idx + 1`` and ``image_height`` is the
                    # mode's static height.  The line tracker already
                    # caps ``row_idx < image_height``, so the upper
                    # bound is guaranteed by contract, but pin it
                    # explicitly here so a future per-mode helper
                    # that loses the cap can't drive the progress
                    # bar past 100 %.
                    lines_decoded=min(max_row, image_height),
                    lines_total=image_height,
                )
            )
        self._incremental_max_row = max_row

        if self._incremental_dec.complete:
            img = self._incremental_dec.get_image()
            # Audit #10: a cap-trimmed buffer is missing its start —
            # offering it for the full-quality re-decode would produce
            # a corrupt image, so withhold the snapshot instead.
            self._last_complete_buffer = (
                None if self._retained_buffer_trimmed else self._joined()
            )
            events.append(
                ImageComplete(image=img, mode=self._mode, vis_code=self._vis_code)
            )
            events.extend(self._reset_and_refeed_tail())

        return events

    def _decode_progress(
        self,
        filtered: NDArray,
        audio: NDArray,
        mode: Mode,
        spec: ModeSpec,
        vis_code: int,
    ) -> list[DecoderEvent]:
        """Emit progress or completion events for the available lines.

        Use bandpassed ``filtered`` for line timing and raw ``audio`` for pixels.
        """
        if self._is_cancelled():
            return []
        partial = _partial_decode(
            mode,
            spec,
            filtered,
            self._fs,
            self._vis_end,
            self._offset_hz,
            audio=audio,
            demod_bw_hz=self._demod_bw_hz,
            cancel=self._cancel,
        )
        if partial is None:
            return []

        image, lines, total = partial
        if lines <= self._last_lines:
            return []  # No new lines since last flush
        self._last_lines = lines

        if lines >= total:
            # Retain the raw buffer so callers can run a full-quality
            # single-pass re-decode via ``last_complete_buffer()``.
            self._last_complete_buffer = self._joined()
            events: list[DecoderEvent] = [
                ImageComplete(image=image, mode=mode, vis_code=vis_code)
            ]
            events.extend(self._reset_and_refeed_tail())
            return events
        return [
            ImageProgress(
                image=image,
                mode=mode,
                vis_code=vis_code,
                lines_decoded=lines,
                lines_total=total,
            )
        ]

    def _reset_and_refeed_tail(self) -> list[DecoderEvent]:
        """Reset after ``ImageComplete`` without losing the audio after it.

        v0.6.14 audit (Decoder.reset low): completion used to ``reset()``
        and drop the rest of the buffer, so a single large ``feed`` (a WAV
        with several images back to back, or a chunk that straddles the
        end of one image and the next VIS) lost every image after the
        first. Keep everything from just before the estimated image end —
        the VIS end plus the mode's body duration, less 0.5 % + 100 ms of
        slack for clock drift — and feed it back through IDLE.
        """
        tail: NDArray | None = None
        if self._spec is not None and not self._retained_buffer_trimmed:
            body = self._spec.total_duration_s * self._fs
            end_est = int(self._vis_end + body * 0.995 - 0.1 * self._fs)
            if 0 <= end_est < self._buffered:
                tail = self._joined()[end_est:]
        self.reset()
        if tail is None or tail.size == 0:
            return []
        return self.feed(tail)

    def reset(self) -> None:
        """Drop the buffered audio and reset to IDLE.

        Called automatically after a complete decode, or manually when
        the user clicks "Clear" or changes input device.
        """
        self._buffer.clear()
        self._buffered = 0
        self._state = _DecoderState.IDLE
        self._vis_code = 0
        self._mode = None
        self._spec = None
        self._vis_end = 0
        self._offset_hz = 0.0
        self._demod_bw_hz = DEMOD_BW_DEFAULT_HZ
        self._last_lines = 0
        self._incremental_dec = None
        self._incremental_max_row = 0
        self._retained_buffer_trimmed = False
        self._clear_sync_history()
        self._from_sync_start = False
        self._vis_watch = []
        self._vis_watch_n = 0
        self._since_vis_watch = 0
        self._was_lost = False

    def _set_buffer(self, arr: NDArray) -> None:
        """Replace the buffered audio with ``arr`` (keeps the count right)."""
        self._buffer = [arr]
        self._buffered = int(arr.size)

    def _tail(self, n: int) -> NDArray[np.float64]:
        """Return up to ``n`` samples from the end of the audio buffer."""
        parts: list[np.ndarray] = []
        have = 0
        for chunk in reversed(self._buffer):
            parts.append(chunk)
            have += chunk.size
            if have >= n:
                break
        return np.concatenate(parts[::-1])[-n:]

    def _joined(self) -> NDArray:
        """The buffered audio as one array. Collapses the chunk list as a
        side effect so repeated calls don't re-concatenate."""
        if not self._buffer:
            return np.array([], dtype=np.float64)
        if len(self._buffer) > 1:
            self._buffer = [np.concatenate(self._buffer)]
        return self._buffer[0]


__all__ = [
    "DecodedImage",
    "DecodeError",
    "Decoder",
    "DecoderEvent",
    "ImageComplete",
    "ImageInterrupted",
    "ImageProgress",
    "ImageStarted",
    "decode_wav",
]
