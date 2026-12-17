# SPDX-License-Identifier: GPL-3.0-or-later
"""FM demodulation primitives.

SSTV is FM-modulated audio: sync at 1200 Hz, color tones spanning 1500 Hz
(black) to 2300 Hz (white). This module owns the conversion from raw audio
samples to an instantaneous-frequency track and from frequencies to luma.

The decoders' pixel path is::

    samples (float32, mono)
        ──> baseband_frequency       # narrow demod, one Hz value per sample
        ──> sample_pixels            # one 0..255 byte per pixel

``instantaneous_frequency`` (Hilbert transform of bandpassed audio) is the
wideband track the VIS detector reads. Line sync is found on the
bandpassed audio (``core/sync_tracker.py``), not on either track.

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
    1200 Hz horizontal sync tone. The sync matched filter
    (``core/sync_tracker.py``) uses this constant rather than re-defining it.

Public API
----------
baseband_frequency(x, fs, *, bandwidth_hz, offset_hz) -> np.ndarray[float64]
    Pixel demodulator: mix down from 1900 Hz, zero-phase lowpass to
    ±bandwidth_hz, phase step between samples. Removes the AFC offset.

demod_bandwidth_for_snr(snr_db, spec=None) -> float
    The lowpass cutoff that suits a given SNR (2500 Hz bandwidth) and,
    with ``spec``, the mode's pixel time.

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

#: Centre of the image band, midway between black and white. The narrow
#: demodulator (``baseband_frequency``) mixes the signal down from here.
SSTV_CENTER_HZ: float = (SSTV_BLACK_HZ + SSTV_WHITE_HZ) / 2.0

#: Narrow-demodulator lowpass cutoff (Hz either side of ``SSTV_CENTER_HZ``)
#: as a function of SNR (dB in 2500 Hz). A narrow filter keeps noise out
#: of the frequency estimate but smears sharp horizontal edges; the best
#: trade-off moves with SNR and barely with mode. Measured on Martin M1,
#: Scottie S1, PD 120 and Robot 36 by decoding with the exact line grid
#: and scoring against the source image (``scripts/weak_signal_bench.py``
#: has the noise model). Below 8 dB the curve is flat at the floor; the
#: ceiling keeps mains hum and other low-frequency audio out.
_DEMOD_BW_SNR_DB: tuple[float, ...] = (8.0, 14.0, 17.0, 20.0, 25.0, 30.0, 35.0)
_DEMOD_BW_HZ: tuple[float, ...] = (500.0, 650.0, 800.0, 950.0, 1100.0, 1250.0, 1400.0)

#: With a mode known, the cutoff never drops below the one as sharp as
#: the bandpass + Hilbert demodulator (``instantaneous_frequency``), so
#: text stays as legible: sharp and grainy beats smooth and soft for
#: reading callsigns, though the lowest noise is narrower (an on-air
#: Martin M2 at 11 dB: 11.8 dB picture-to-noise at 580 Hz, 10.1 dB at
#: this floor). The floor is the cutoff that blurs a clean test card as
#: much as that demodulator, by luma pixel time (``_SHARP_PIXEL_MS``,
#: interpolated, clamped): 728–776 Hz for Martin, Scottie S1–S4,
#: Robot 36, PD, Pasokon and Wraase SC2-120, ~700 Hz for Wraase
#: SC2-180, 530 Hz for Scottie DX.
#:
#: On very weak signals no text is readable either way, but the narrow
#: filter still shows the picture where the floor gives confetti
#: (Robot 36 at 0 dB: mean luma error 29 against 44). So the floor ramps
#: in with SNR: none up to ``_SHARP_FROM_DB``, all of it from
#: ``_SHARP_FULL_DB``.
_SHARP_PIXEL_MS: tuple[float, ...] = (0.19, 0.28, 0.45, 0.73, 1.08)
_SHARP_FLOOR_HZ: tuple[float, ...] = (776.0, 765.0, 740.0, 700.0, 530.0)
_SHARP_FROM_DB: float = 3.0
_SHARP_FULL_DB: float = 8.0


def _luma_pixel_ms(spec: ModeSpec) -> float:
    """Duration of one luma (or, for RGB, one colour) pixel in ``spec``."""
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
    """Lowpass cutoff for ``baseband_frequency`` at ``snr_db``.

    ``snr_db`` is in a 2500 Hz reference bandwidth, as
    ``vis.VisResult.snr_db`` reports it; ``None`` or NaN (not measured)
    stands for ``DEMOD_BW_DEFAULT_HZ``. With ``spec`` the cutoff is at
    least the Hilbert demodulator's sharpness for the mode's pixel time
    (``_SHARP_FLOOR_HZ``), so text stays legible, except on very weak
    signals where that floor ramps out (``_SHARP_FROM_DB`` to
    ``_SHARP_FULL_DB``).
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
    """Per-sample frequency track from a narrow complex-baseband demod.

    The pixel stage's demodulator. ``x`` is raw (not bandpassed) audio.
    It is mixed down by ``SSTV_CENTER_HZ + offset_hz``, lowpassed to
    ``±bandwidth_hz`` (Butterworth, forward and backward so the track is
    not delayed) and turned into frequency from the phase step between
    neighbouring samples. Only the tones the pixels use get through, so
    on weak signals far less noise reaches the estimate than with the
    1000–2500 Hz bandpass and Hilbert transform
    (``instantaneous_frequency``); with a wide cutoff on strong signals
    it also follows sharp edges more closely than that bandpass allows.
    Pick the cutoff with ``demod_bandwidth_for_snr``.

    The tuning error ``offset_hz`` (AFC) is removed, so tones come out
    on their nominal frequencies. The 1200 Hz sync tone is 700 Hz from
    the centre, at or past the cutoff on weaker signals, so sync is found
    on the bandpassed audio instead (``sync_tracker.sync_score``).

    Output length matches input length, with the same sample alignment
    as ``instantaneous_frequency``.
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
