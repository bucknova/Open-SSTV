# SPDX-License-Identifier: GPL-3.0-or-later
"""FM demodulation primitives.

SSTV is FM-modulated audio: sync at 1200 Hz, color tones spanning 1500 Hz
(black) to 2300 Hz (white). This module owns the conversion from raw audio
samples to an instantaneous-frequency track and from frequencies to luma.

Pixel demodulation in both decoders::

    samples (float32, mono)
        ──> baseband_frequency       # narrow demod, one Hz value per sample
        ──> sample_pixels            # one 0..255 byte per pixel

VIS detection uses the wideband frequency track from
``instantaneous_frequency`` (Hilbert transform of bandpassed audio).
Line sync detection uses the bandpassed audio directly (``core/sync_tracker.py``).

Deciding *where* each scan starts is the per-mode decoder's job
(``core/decoder.py`` / ``core/incremental_decoder.py``); this module hands
back a frequency track and turns a span of it into a row of pixel bytes.
(Robot 36 uses its own slowrx-style sampler in ``core/robot36_dsp.py``.)

Constants
---------
SSTV_BLACK_HZ, SSTV_WHITE_HZ:
    Color-tone endpoints. The 1500 / 2300 Hz convention is the same across
    every Martin / Scottie / Robot / PD mode we ship in v1.
SSTV_SYNC_HZ:
    1200 Hz horizontal sync tone used by the matched filter in ``core/sync_tracker.py``.

Public API
----------
baseband_frequency(x, fs, *, bandwidth_hz, offset_hz) -> np.ndarray[float64]
    Estimate pixel frequencies from successive phase differences after mixing
    down from 1900 Hz with AFC correction and zero-phase filtering to ±bandwidth_hz.

demod_bandwidth_for_snr(snr_db, spec=None) -> float
    Select the lowpass cutoff from the SNR in a 2500 Hz bandwidth and,
    when ``spec`` is available, the mode's pixel time.

analytic_signal(x) -> np.ndarray[complex]
    Hilbert transform of a real-valued buffer.

instantaneous_frequency(x, fs) -> np.ndarray[float64]
    Per-sample instantaneous frequency in Hz. Output length matches input
    length (the phase-difference is right-padded by one sample so callers
    don't have to special-case off-by-one indexing).

sample_pixels(inst, start, span_samples, width, track_len, *, chroma=False)
    Windowed-median pixel sampler shared by the batch and incremental
    decoders for every RGB / PD mode.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
from scipy import fft as sp_fft
from scipy import signal

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from open_sstv.core.modes import ModeSpec


#: SSTV black tone — the low end of the color-luma frequency range.
SSTV_BLACK_HZ: float = 1500.0

#: SSTV white tone — the high end of the color-luma frequency range.
SSTV_WHITE_HZ: float = 2300.0

#: SSTV horizontal sync tone. Used by ``core/sync.py``; defined here so the
#: full set of magic frequencies lives in one module.
SSTV_SYNC_HZ: float = 1200.0

#: Mixing frequency for ``baseband_frequency``, midway between black and white.
SSTV_CENTER_HZ: float = (SSTV_BLACK_HZ + SSTV_WHITE_HZ) / 2.0

#: Lowpass cutoff in Hz on either side of ``SSTV_CENTER_HZ``, by SNR
#: (dB in 2500 Hz). Narrower filters reduce noise in the frequency estimate
#: but blur sharp horizontal edges. The optimum depends mainly on SNR
#: and varies little by mode. Measurements cover Martin M1,
#: Scottie S1, PD 120, and Robot 36 decoded on the exact line grid and
#: scored against the source image (noise model in ``scripts/weak_signal_bench.py``).
#: From 17 to 30 dB the best cutoff depends on the picture: sharp graphics
#: gain from a wider one, smooth photos lose to the extra noise. These values
#: are a compromise. At 20 dB, soft pictures stay within ~0.6 dB of the
#: Hilbert demodulator, where 950 Hz lost 1.1 to 1.9 dB.
#: The cutoff stays at its minimum below 8 dB. The upper limit excludes
#: mains hum and other low-frequency audio.
_DEMOD_BW_SNR_DB: tuple[float, ...] = (8.0, 14.0, 17.0, 20.0, 25.0, 30.0, 35.0)
_DEMOD_BW_HZ: tuple[float, ...] = (500.0, 650.0, 750.0, 800.0, 900.0, 1000.0, 1400.0)

#: For a known mode, the cutoff floor preserves callsign legibility by
#: matching the blur of the bandpass and Hilbert demodulator
#: (``instantaneous_frequency``) on a clean test card. A narrower filter
#: reduces noise. On an 11 dB Martin M2 transmission, the picture-to-noise
#: ratio was 11.8 dB at 580 Hz and 10.1 dB at the floor.
#:
#: Interpolate by luma pixel time (``_SHARP_PIXEL_MS``) and clamp at the
#: endpoints. The floor is 728–776 Hz for Martin, Scottie S1–S4, Robot 36,
#: PD, Pasokon, and Wraase SC2-120, ~700 Hz for Wraase SC2-180, and
#: 530 Hz for Scottie DX.
#:
#: On very weak signals, text is unreadable at either cutoff. The narrower
#: filter preserves more image detail (Robot 36 at 0 dB, mean luma error
#: 29 versus 44). The floor has no effect up to ``_SHARP_FROM_DB`` and
#: increases with SNR until it applies in full at ``_SHARP_FULL_DB``.
_SHARP_PIXEL_MS: tuple[float, ...] = (0.19, 0.28, 0.45, 0.73, 1.08)
_SHARP_FLOOR_HZ: tuple[float, ...] = (776.0, 765.0, 740.0, 700.0, 530.0)
_SHARP_FROM_DB: float = 3.0
_SHARP_FULL_DB: float = 8.0


def _luma_pixel_ms(spec: ModeSpec) -> float:
    """Return the luma pixel duration in ms for ``spec``, or one colour pixel for RGB."""
    n = len(spec.color_layout)
    if n == 3:  # Martin, Scottie, Wraase, Pasokon: three colour scans
        return (spec.line_time_ms - spec.sync_pulse_ms) / (3 * spec.width)
    active = spec.line_time_ms - spec.sync_pulse_ms - spec.sync_porch_ms
    if n == 4:  # PD: Y0, Cr, Cb, Y1 of equal length
        return active / (4 * spec.width)
    return active * 0.64 / spec.width  # Robot 36: Y takes ~64 % of the line


#: Cutoff used when no SNR estimate is available. Within ~1 dB of the
#: best choice from 0 to 20 dB SNR and about level with the Hilbert
#: demodulator above that.
DEMOD_BW_DEFAULT_HZ: float = 700.0

#: Order of the narrow demodulator's Butterworth lowpass (applied forward
#: and backward, so zero phase). Higher orders gained under 0.4 dB at the
#: floor and lost as much on strong signals.
_DEMOD_LOWPASS_ORDER: int = 4

#: Chroma sync-band reject threshold. A chroma sampling window that slips
#: into the sync/porch region reads well below ``SSTV_BLACK_HZ``; such a
#: sample is out-of-band leakage, not a genuine byte-0 chroma value, and is
#: clamped to neutral 128 so neighbour interpolation can recover it. Sits
#: 100 Hz below black so every legitimate chroma byte (0-255 → 1500-2300 Hz)
#: decodes as itself. Shared by the batch and incremental decoders — they
#: must agree, or the same signal yields different images depending on
#: whether it arrived live or as a WAV import.
SSTV_SYNC_REJECT_HZ: float = 1400.0


def analytic_signal(x: NDArray) -> NDArray[np.complex128]:
    """Compute the analytic representation of a real-valued buffer.

    Wraps ``scipy.signal.hilbert``: returns ``x + j·H{x}`` so the magnitude
    is the envelope and the unwrapped argument is the instantaneous phase.
    Edge samples have transient artifacts (a few percent of the buffer);
    callers that care about precise frequency at the edges should pad and
    trim.

    The transform is zero-padded to a fast FFT length
    (``scipy.fft.next_fast_len``) and trimmed back: a recording whose
    length has a large prime factor otherwise takes seconds (12 s of a
    17 s PD 290 ``decode_wav`` went to two such FFTs).
    """
    arr = np.asarray(x)
    if arr.ndim != 1:
        raise ValueError(f"analytic_signal expects a 1-D buffer, got {arr.ndim}-D")
    n = arr.size
    fast = sp_fft.next_fast_len(n) if n else None
    return np.asarray(signal.hilbert(arr, fast)[:n], dtype=np.complex128)


def instantaneous_frequency(x: NDArray, fs: float) -> NDArray[np.float64]:
    """Per-sample instantaneous frequency in Hz.

    Computes the unwrapped phase of the analytic signal, takes the discrete
    derivative, and scales by ``fs / (2π)``. ``np.diff`` returns ``len(x)-1``
    samples; we right-pad with the last value so the output length matches
    the input. This makes the decoder's slicing math simpler — sample
    indices in the IF array line up 1:1 with sample indices in the audio.
    """
    if fs <= 0:
        raise ValueError(f"Sample rate must be positive (got {fs})")
    z = analytic_signal(x)
    phase = np.unwrap(np.angle(z))
    if phase.size < 2:
        return np.zeros_like(phase, dtype=np.float64)
    diffs = np.diff(phase) * (fs / (2.0 * np.pi))
    # Right-pad so len(out) == len(x).
    return np.concatenate([diffs, diffs[-1:]])


def demod_bandwidth_for_snr(snr_db: float | None, spec: ModeSpec | None = None) -> float:
    """Return the lowpass cutoff for ``baseband_frequency`` at ``snr_db``.

    Express ``snr_db`` in a 2500 Hz reference bandwidth, as in ``vis.VisResult.snr_db``.
    For ``None`` or NaN, the base cutoff is ``DEMOD_BW_DEFAULT_HZ``.
    With ``spec``, the minimum cutoff (``_SHARP_FLOOR_HZ``) depends on
    pixel time and preserves the Hilbert demodulator's text sharpness.
    The minimum rises from ``_SHARP_FROM_DB`` to ``_SHARP_FULL_DB``
    to limit noise on weak signals.
    """
    snr = float(snr_db) if snr_db is not None and np.isfinite(snr_db) else None
    if snr is None:
        general = DEMOD_BW_DEFAULT_HZ
    else:
        general = float(np.interp(snr, _DEMOD_BW_SNR_DB, _DEMOD_BW_HZ))
    if spec is None:
        return general
    floor = float(np.interp(_luma_pixel_ms(spec), _SHARP_PIXEL_MS, _SHARP_FLOOR_HZ))
    if snr is not None:
        floor = float(np.interp(snr, (_SHARP_FROM_DB, _SHARP_FULL_DB), (_DEMOD_BW_HZ[0], floor)))
    return max(general, floor)


def baseband_frequency(
    x: NDArray,
    fs: float,
    *,
    bandwidth_hz: float = DEMOD_BW_DEFAULT_HZ,
    offset_hz: float = 0.0,
) -> NDArray[np.float64]:
    """Estimate the pixel frequency in Hz at each sample of raw audio ``x``.

    Mixing at ``SSTV_CENTER_HZ + offset_hz`` removes the AFC tuning error
    ``offset_hz`` and restores nominal tone frequencies. A forward and
    backward Butterworth lowpass limits the band to ``±bandwidth_hz``
    without delaying the phase differences between adjacent samples.

    Use ``demod_bandwidth_for_snr`` to select the cutoff. Compared with
    the 1000–2500 Hz bandpass and Hilbert transform (``instantaneous_frequency``),
    a narrow cutoff reduces noise on weak signals and a wide cutoff preserves
    sharper edges on strong signals.

    The 1200 Hz sync tone lies 700 Hz from the centre, at or beyond the
    cutoff on weaker signals. Use bandpassed audio for sync detection
    (``sync_tracker.sync_score``).

    The output matches the length of ``x`` and the sample alignment of
    ``instantaneous_frequency``.
    """
    if fs <= 0:
        raise ValueError(f"Sample rate must be positive (got {fs})")
    if bandwidth_hz <= 0 or bandwidth_hz >= fs / 2.0:
        raise ValueError(
            f"bandwidth_hz must be in (0, {fs / 2.0}) for fs={fs} (got {bandwidth_hz})"
        )
    arr = np.asarray(x, dtype=np.float64)
    if arr.ndim != 1:
        raise ValueError(f"baseband_frequency expects a 1-D buffer, got {arr.ndim}-D")
    if arr.size < 2:
        return np.zeros(arr.size, dtype=np.float64)
    centre = SSTV_CENTER_HZ + offset_hz
    n = np.arange(arr.size, dtype=np.float64)
    z = arr * np.exp(-2j * np.pi * centre / fs * n)
    sos = signal.butter(_DEMOD_LOWPASS_ORDER, bandwidth_hz, fs=fs, output="sos")
    padlen = min(3 * (2 * len(sos) + 1), arr.size - 1)
    z = signal.sosfiltfilt(sos, z, padlen=padlen)
    step = z[1:] * np.conj(z[:-1])
    freq = np.angle(step) * (fs / (2.0 * np.pi)) + SSTV_CENTER_HZ
    return np.concatenate([freq, freq[-1:]])


def sample_pixels(
    inst: NDArray,
    start: float,
    span_samples: float,
    width: int,
    track_len: int,
    *,
    chroma: bool = False,
) -> NDArray[np.uint8]:
    """Slice a span of the frequency track into ``width`` pixel medians.

    Walks ``width`` evenly-spaced sub-windows over ``[start, start+span)``,
    takes the median frequency in each window's central 60% (matching the
    bit-window dodging trick from ``vis.detect_vis``), and maps 1500..2300 Hz
    linearly to a 0..255 byte. Pixel windows that fall outside
    ``[0, track_len)`` are left at the neutral value.

    When ``chroma=True`` the neutral value is 128 (the YCbCr midpoint)
    instead of 0, and two chroma-specific behaviours apply:

    1. **Sync-band reject** at ``SSTV_SYNC_REJECT_HZ``.  Legitimate low
       chroma decodes as itself — byte 0 is fully saturated (Cb≈0 is
       yellow, Cr≈0 cyan), not grey — but sync-pulse leakage (~1200 Hz)
       clamps to neutral instead of painting the edge green.  Luma falls
       through to the [0, 255] clip (sub-black noise just reads as dark).
    2. **Right-edge guard** of ``max(2, width // 80)`` columns (≈ 4 px at
       width 320) left neutral, because the bandpass filter smears the
       upcoming 1200 Hz sync back 10-15 samples into the end of the
       chroma scan.

    This is the single implementation used by both the batch decoder and
    the incremental decoder (v0.6.14 audit D-M3: they used to carry
    near-identical copies that drifted apart once already).  It is
    vectorised — windows are grouped by length and each group is one
    strided ``np.median`` call — but numerically identical to the old
    per-column ``np.median`` loop (``tests/core/test_demod.py`` pins
    that): same window bounds, same half-to-even rounding.
    """
    neutral: int = 128 if chroma else 0
    out = np.full(width, neutral, dtype=np.uint8)
    if width <= 0 or span_samples <= 0:
        return out
    pixel_span = span_samples / width
    margin = pixel_span * 0.2  # central 60% of each pixel window
    guard_pixels = max(2, width // 80) if chroma else 0
    max_col = width - guard_pixels
    if max_col <= 0:
        return out

    cols = np.arange(max_col, dtype=np.float64)
    # Same expression order as the scalar loop this replaced, so the
    # float window bounds (and hence the rounded indices) are bit-equal.
    lo = np.round(start + cols * pixel_span + margin).astype(np.int64)
    hi = np.round(start + (cols + 1.0) * pixel_span - margin).astype(np.int64)
    hi = np.maximum(hi, lo + 1)
    valid = (lo >= 0) & (hi <= track_len)
    # ``inst[lo:hi]`` truncates silently past the array end; mirror that.
    hi = np.minimum(hi, inst.shape[0])
    valid &= hi > lo
    if not valid.any():
        return out

    freq = np.full(max_col, np.nan, dtype=np.float64)
    lengths = hi - lo
    for length in np.unique(lengths[valid]):
        sel = np.flatnonzero(valid & (lengths == length))
        idx = lo[sel, None] + np.arange(int(length))
        freq[sel] = np.median(inst[idx], axis=1)

    vals = np.full(max_col, float(neutral), dtype=np.float64)
    norm = (freq - SSTV_BLACK_HZ) / (SSTV_WHITE_HZ - SSTV_BLACK_HZ)
    # v0.4.0 audit high #3: NaN passes BOTH range checks (NaN comparisons
    # are False) — treat a non-finite sample as neutral rather than
    # emitting garbage.
    ok = valid & np.isfinite(norm)
    if chroma:
        # Sync-band reject (see docstring). A reading a hair under
        # SSTV_BLACK_HZ is byte 0, not neutral: demod jitter on a genuine
        # byte-0 chroma scan lands on both sides of the boundary.
        ok &= ~(freq < SSTV_SYNC_REJECT_HZ)
    vals[ok] = np.round(np.clip(norm[ok], 0.0, 1.0) * 255.0)
    out[:max_col] = vals.astype(np.uint8)
    return out


__all__ = [
    "DEMOD_BW_DEFAULT_HZ",
    "SSTV_BLACK_HZ",
    "SSTV_CENTER_HZ",
    "SSTV_SYNC_HZ",
    "SSTV_SYNC_REJECT_HZ",
    "SSTV_WHITE_HZ",
    "analytic_signal",
    "baseband_frequency",
    "demod_bandwidth_for_snr",
    "instantaneous_frequency",
    "sample_pixels",
]
