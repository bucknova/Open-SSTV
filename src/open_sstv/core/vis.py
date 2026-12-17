# SPDX-License-Identifier: GPL-3.0-or-later
"""VIS (Vertical Interval Signaling) header detection.

Every SSTV transmission begins with an 8-bit VIS code that announces the
mode. The header is a strict, FSK-shaped pattern (verified against PySSTV's
``sstv.py``):

    1. Leader      300 ms @ 1900 Hz
    2. Break       10  ms @ 1200 Hz
    3. Leader      300 ms @ 1900 Hz
    4. Start bit   30  ms @ 1200 Hz
    5. Data bit 0  30  ms @ 1100 Hz (logical 1) or 1300 Hz (logical 0)
       …
       Data bit 6  30  ms
    6. Parity      30  ms — set so the total number of 1s (data + parity)
                            is even
    7. Stop bit    30  ms @ 1200 Hz

Bits are transmitted **LSB first**: the first 30 ms data tone after the
start bit is bit 0 of the VIS byte, the next is bit 1, and so on.

Algorithm
---------

1. Compute the per-sample instantaneous frequency via ``demod.instantaneous_frequency``.
2. Smooth with a short (~2 ms) boxcar to suppress sample-level jitter — narrow
   enough that the 10 ms mid-leader break is still distinguishable from the
   30 ms start bit.
3. Find runs of "sync-band" frequencies (1100–1300 Hz wide enough to include
   real-world drift). For each run long enough to be a 30 ms start bit
   (≥17 ms, ≥15 ms with ``weak_signal`` — the 10 ms mid-leader break is
   intentionally rejected), try to decode VIS bits at fixed 30 ms offsets
   from the run start.
4. Sample the 30th-percentile frequency in the central 60% of each bit window
   (to dodge filter ringing at bit edges), classify as 1 (1100 Hz) or 0
   (1300 Hz), verify the parity and stop bits, and reconstruct the VIS code
   LSB-first.

Returns ``None`` for any failure (no header found, parity mismatch, missing
stop bit, etc.) so callers can fall through to "still searching" without
exception handling.

``detect_vis_afc`` adds tuning-error trials and measurement (AFC), checks
every header it finds against a tone-energy template of the whole header
(``_accept_header``), and, when the run search above finds nothing, runs a
matched search on tone energies (``_matched_scan``) that decodes headers
down to about −9 dB SNR, where the frequency track is too noisy for runs.

Public API
----------
detect_vis_afc(samples, fs) -> VisResult | None
    What both decoders call. ``VisResult`` carries the code, the header
    end, the measured tuning offset and the leader's SNR.
detect_vis(samples, fs) -> tuple[vis_code: int, end_sample_index: int] | None
    The plain on-frequency run detector (steps 1–4 only).

The header end is the sample one past the stop bit — the first sample of
image data (or the optional FSKID payload, which the decoder skips).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
from scipy import signal

from open_sstv.core.demod import instantaneous_frequency
from open_sstv.core.dsp_utils import (
    SSTV_BANDPASS_HIGH_HZ,
    SSTV_BANDPASS_LOW_HZ,
    SSTV_BANDPASS_ORDER,
    bandpass_sos,
    find_runs,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from numpy.typing import NDArray


# === VIS protocol constants (cross-checked against PySSTV ``sstv.py``) ===

#: Logical "1" data tone in Hz.
VIS_BIT1_HZ: float = 1100.0

#: Logical "0" data tone in Hz.
VIS_BIT0_HZ: float = 1300.0

#: Sync / start / stop tone in Hz.
VIS_SYNC_HZ: float = 1200.0

#: Leader tone in Hz.
VIS_LEADER_HZ: float = 1900.0

#: Each data, parity, and stop bit is 30 ms long.
VIS_BIT_DURATION_S: float = 0.030

#: Each leader half is 300 ms long; the mid-leader break is 10 ms.
VIS_LEADER_DURATION_S: float = 0.300
VIS_BREAK_DURATION_S: float = 0.010

#: Number of data bits in the VIS code (the parity bit is the 8th bit).
VIS_DATA_BITS: int = 7


def detect_vis(
    samples: NDArray, fs: int, *, weak_signal: bool = False
) -> tuple[int, int] | None:
    """Scan an audio buffer for an on-frequency VIS header.

    The plain run detector, without AFC or the tone-energy checks; the
    decoders use ``detect_vis_afc``.

    Parameters
    ----------
    samples:
        1-D float audio buffer in any range (the algorithm uses
        instantaneous frequency, which is amplitude-invariant).
    fs:
        Sample rate of ``samples`` in Hz.
    weak_signal:
        When ``True``, relaxes the leader-presence threshold
        (0.35 → 0.20) and the minimum start-bit duration
        (17 ms → 15 ms) to improve detection of signals buried in
        noise or fading conditions.  More permissive thresholds
        increase the false-positive rate; the caller already handles
        unknown VIS codes gracefully so the cost is one spurious IDLE
        reset, not an error surfaced to the user.

    Returns
    -------
    tuple[int, int] | None
        ``(vis_code, end_index)`` on a successful decode, where
        ``end_index`` is the sample index one past the stop bit (the first
        sample of image data). Returns ``None`` if no valid VIS header
        was found.
    """
    arr = np.asarray(samples)
    if arr.ndim != 1 or arr.size == 0:
        return None
    smooth, leader_smooth, smooth_n = _smoothed_tracks(arr, fs)
    found = next(
        _scan_for_vis(smooth, leader_smooth, fs, smooth_n, weak_signal, 0.0), None
    )
    return None if found is None else (found[0], found[1])


#: Tuning offsets tried, in order, when the header is not found on
#: frequency. The run detector's bands are ±100 Hz wide around each tone,
#: so 70 Hz steps leave every offset in ±175 Hz within ~35 Hz of a trial.
#: Not wider: dark image content (1300–1500 Hz) under bright content
#: reads as a VIS shifted ~+220 Hz, which ±210 Hz trials locked onto
#: mid-image.
_AFC_TRIAL_OFFSETS_HZ: tuple[float, ...] = (0.0, 70.0, -70.0, 140.0, -140.0)

#: Measured offsets smaller than this are treated as zero. One output
#: byte is 3.1 Hz, so this never costs a visible level, and an
#: on-frequency signal skips the frequency shift altogether.
AFC_DEADBAND_HZ: float = 3.0

#: Leader measurement: search the periodogram this far either side of the
#: trial's 1900 Hz (a real header found by a trial sits within ~±70 Hz of
#: it), and never accept a total offset beyond ``_AFC_MAX_OFFSET_HZ``.
_AFC_SEARCH_SPAN_HZ: float = 75.0
_AFC_MAX_OFFSET_HZ: float = 180.0

#: Fraction of the band's energy (1000–2500 Hz, shifted) that the leader's
#: spectral peak must hold. A real leader is one steady tone for 200 ms:
#: ~0.95 at 10 dB SNR, ~0.5 at −3 dB. Image content that passes the run
#: checks is spread out: ~0.02. Applied to every trial, so it also
#: screens on-frequency hits.
_MIN_LEADER_PURITY: float = 0.15

#: How much more decisive (mean |e1 − e0| / (e1 + e0) per bit) a shifted
#: bit grid must be before ``_fsk_realign`` moves the header alignment.
_FSK_REALIGN_MARGIN: float = 0.1


@dataclass(frozen=True, slots=True)
class VisResult:
    """A decoded VIS header plus the receiver's tuning error.

    ``offset_hz`` is the measured frequency of the 1900 Hz leader minus
    1900 (positive: tones arrive high). Downstream stages mix it out
    before demodulating and shift their sync filters by it (AFC).

    ``snr_db`` is the leader's signal-to-noise ratio in a 2500 Hz
    bandwidth (``_leader_snr_db``), NaN if it could not be measured. The
    decoders size their demodulator filter from it.
    """

    code: int
    end: int
    offset_hz: float
    snr_db: float = float("nan")


def detect_vis_afc(
    samples: NDArray, fs: int, *, weak_signal: bool = False
) -> VisResult | None:
    """``detect_vis`` with automatic frequency control.

    ``samples`` must be ``dsp_utils.sstv_bandpass`` output, as both
    decoders pass: the tone-energy bit slicer compensates for that
    filter's response.

    Tries the header on frequency first, then at the offsets in
    ``_AFC_TRIAL_OFFSETS_HZ``, so SSB mistuning up to roughly ±175 Hz
    still decodes (the fixed 1100–1300 Hz bands lose the header beyond
    about ±90 Hz). Each header the run detector finds has its tuning
    error measured as the periodogram peak of the 1900 Hz leader
    (``_measure_tone``) — a "leader" that is not a clean tone is rejected
    as image content or noise (``_MIN_LEADER_PURITY``) — and must then
    pass the header template (``_header_confirmed``), which also decides
    the code. If no trial yields a header, the matched search
    (``_matched_scan``) looks for one by tone energy, which holds to
    about −9 dB SNR.

    A header whose stop bit ends within half a bit of the buffer end is
    not reported yet (``None``): the template needs that margin, and
    the next, longer buffer then times it the same way however the audio
    was chunked.
    """
    arr = np.asarray(samples)
    if arr.ndim != 1 or arr.size == 0:
        return None
    smooth, leader_smooth, smooth_n = _smoothed_tracks(arr, fs)
    half_bit = int(round(VIS_BIT_DURATION_S * fs)) // 2
    wait = False
    for trial in _AFC_TRIAL_OFFSETS_HZ:
        for _, end, l_start, l_end in _scan_for_vis(
            smooth, leader_smooth, fs, smooth_n, weak_signal, trial
        ):
            tone, purity = _measure_tone(
                arr, fs, l_start, l_end, VIS_LEADER_HZ + trial, _AFC_SEARCH_SPAN_HZ
            )
            offset = tone - VIS_LEADER_HZ
            if purity < _MIN_LEADER_PURITY or abs(offset) > _AFC_MAX_OFFSET_HZ:
                continue
            if abs(offset) < AFC_DEADBAND_HZ:
                offset = 0.0
            if offset != trial:
                # Re-time the header with the bands centred on the
                # measured offset.
                for retimed in _scan_for_vis(
                    smooth, leader_smooth, fs, smooth_n, weak_signal, offset
                ):
                    if abs(retimed[1] - end) < fs * 0.05:
                        end = retimed[1]
                        break
            end += _fsk_realign(arr, fs, end, offset)
            if end + half_bit > arr.size:
                wait = True
                break
            confirmed = _header_confirmed(arr, fs, end, offset)
            if confirmed is None:
                continue
            # Adopt the template's alignment only for a real slip, so a
            # clean header keeps the run detector's exact end.
            code = confirmed[0]
            if abs(confirmed[1] - end) > _REALIGN_MIN_S * fs:
                end = confirmed[1]
            snr_db = _leader_snr_db(arr, fs, l_start, l_end, VIS_LEADER_HZ + offset)
            return VisResult(code=code, end=end, offset_hz=float(offset), snr_db=snr_db)
    if wait:
        return None
    matched = _matched_scan(arr, fs)
    if matched is None:
        return None
    code, end, l_start, l_end, offset = matched
    if abs(offset) < AFC_DEADBAND_HZ:
        offset = 0.0
    snr_db = _leader_snr_db(arr, fs, l_start, l_end, VIS_LEADER_HZ + offset)
    return VisResult(code=code, end=end, offset_hz=float(offset), snr_db=snr_db)


def _fsk_realign(arr: NDArray, fs: int, end: int, offset_hz: float) -> int:
    """Correction, in samples to add to ``end``, for a run-detector header
    whose bit grid is misaligned.

    Deep in the noise the run detector can place the start bit most of a
    bit late, so every bit window straddles two bits. Each 30 ms bit
    (central 60 %) is scored by the non-coherent FSK decision — the
    energies at the "1" (1100 Hz) and "0" (1300 Hz) tones, both shifted
    by ``offset_hz`` — and shifts of up to ±½ bit are ranked by how
    decisive those comparisons are. A shift is adopted only when it beats
    the detector's own alignment by a clear margin, so a clean header
    keeps its exact timing.
    """
    bit = int(round(VIS_BIT_DURATION_S * fs))
    margin = bit // 5
    n = np.arange(bit - 2 * margin)
    w = 2.0 * np.pi * n / fs
    tone1 = np.exp(-1j * (VIS_BIT1_HZ + offset_hz) * w)
    tone0 = np.exp(-1j * (VIS_BIT0_HZ + offset_hz) * w)
    n_bits = VIS_DATA_BITS + 1
    # Undo the decoder's bandpass skirt: noise passed through the same
    # filter, so dividing each tone's energy by |H(f)|² compares SNRs,
    # not filter gains (the 1100 Hz tone sits near the 1000 Hz edge).
    g1 = _bandpass_power(VIS_BIT1_HZ + offset_hz, fs)
    g0 = _bandpass_power(VIS_BIT0_HZ + offset_hz, fs)

    def decisiveness(shift: int) -> float | None:
        first = end + shift - (VIS_DATA_BITS + 2) * bit
        if first < 0 or first + n_bits * bit > arr.size:
            return None
        score = 0.0
        for i in range(n_bits):
            lo = first + i * bit + margin
            seg = np.asarray(arr[lo : lo + n.size], dtype=np.float64)
            e1 = abs(np.dot(seg, tone1)) ** 2 / g1
            e0 = abs(np.dot(seg, tone0)) ** 2 / g0
            score += abs(e1 - e0) / (e1 + e0 + 1e-30)
        return score

    base = decisiveness(0)
    if base is None:
        return 0
    best_score, best_shift = base, 0
    step = max(1, bit // 10)
    for shift in range(-(bit // 2), bit // 2 + 1, step):
        if shift == 0:
            continue
        got = decisiveness(shift)
        if got is not None and got > best_score:
            best_score, best_shift = got, shift
    if best_score < base + _FSK_REALIGN_MARGIN * n_bits:
        return 0
    return best_shift


def _bandpass_power(freq_hz: float, fs: int) -> float:
    """Power gain of ``dsp_utils.sstv_bandpass`` (forward + backward) at
    ``freq_hz``, floored so a tone far down the skirt is not blown up."""
    try:
        sos = bandpass_sos(
            SSTV_BANDPASS_LOW_HZ, SSTV_BANDPASS_HIGH_HZ, fs, order=SSTV_BANDPASS_ORDER
        )
    except ValueError:
        return 1.0
    _, h = signal.sosfreqz(sos, worN=[float(freq_hz)], fs=fs)
    return max(float(np.abs(h[0])) ** 4, 1e-3)  # |H|² twice (sosfiltfilt)


def _measure_tone(
    arr: NDArray, fs: int, start: int, end: int, near_hz: float, span_hz: float
) -> tuple[float, float]:
    """``(frequency, purity)`` of the strongest tone in ``arr[start:end]``
    within ``near_hz ± span_hz``.

    Frequency is the periodogram peak (Hann window, 8× zero-padding) with
    parabolic interpolation on the log magnitude: the maximum-likelihood
    estimate of a tone in white noise. Phase-rotation estimators over the
    whole passband are pulled toward the centre of the bandpassed noise —
    tens of Hz at a few dB SNR.

    Purity is the share of the energy between 1000 and 2500 Hz (shifted
    with the tone) that falls in the peak's main lobe — near 1 for a
    steady tone, near 0 for spread-out content. ``(nan, 0)`` if the
    segment is too short to measure.
    """
    seg = np.asarray(arr[start:end], dtype=np.float64)
    if seg.size < 16:
        return float("nan"), 0.0
    nfft = 1 << int(np.ceil(np.log2(seg.size * 8)))
    spec = np.abs(np.fft.rfft(seg * np.hanning(seg.size), nfft))
    freqs = np.fft.rfftfreq(nfft, 1.0 / fs)
    band = np.flatnonzero(np.abs(freqs - near_hz) <= span_hz)
    if band.size < 3:
        return float("nan"), 0.0
    i = int(band[np.argmax(spec[band])])
    freq = float(freqs[i])
    if 0 < i < spec.size - 1:
        lm = np.log(spec[i - 1 : i + 2] + 1e-30)
        den = lm[0] - 2.0 * lm[1] + lm[2]
        if den < 0:
            freq += 0.5 * float(lm[0] - lm[2]) / float(den) * float(freqs[1] - freqs[0])
    power = spec**2
    shift = near_hz - VIS_LEADER_HZ
    in_band = (freqs > SSTV_BANDPASS_LOW_HZ + shift) & (freqs < SSTV_BANDPASS_HIGH_HZ + shift)
    lobe = np.abs(freqs - freq) <= 2.0 * fs / seg.size  # Hann main lobe
    total = float(np.sum(power[in_band]))
    purity = float(np.sum(power[lobe])) / total if total > 0 else 0.0
    return freq, purity

#: SNR reference bandwidth (Hz): what an SSB receiver passes.
SNR_REF_BANDWIDTH_HZ: float = 2500.0

#: Noise is read off the leader's spectrum between these edges (Hz, on
#: the unshifted bandpass), away from the filter skirts, and at least
#: ``_SNR_TONE_GUARD_HZ`` from the tone.
_SNR_NOISE_LOW_HZ: float = 1250.0
_SNR_NOISE_HIGH_HZ: float = 2350.0
_SNR_TONE_GUARD_HZ: float = 80.0


def _leader_snr_db(arr: NDArray, fs: int, start: int, end: int, tone_hz: float) -> float:
    """SNR (dB in ``SNR_REF_BANDWIDTH_HZ``) of the leader tone in
    ``arr[start:end]``, which must be ``sstv_bandpass`` output.

    Signal power is the periodogram's energy in the tone's main lobe;
    noise density is the median periodogram level elsewhere in the
    passband, corrected for the bandpass response and for the median of
    exponentially distributed bins sitting at ln 2 of their mean, so
    stray tones and image audio leaking into the window do not inflate
    it. NaN when the segment is too short or holds no noise.
    """
    seg = np.asarray(arr[start:end], dtype=np.float64)
    if seg.size < 256:
        return float("nan")
    freqs, psd = signal.periodogram(seg, fs, window="hann", scaling="density")
    df = float(freqs[1] - freqs[0])
    lobe = np.abs(freqs - tone_hz) <= 2.0 * fs / seg.size
    noise_bins = (
        (freqs > _SNR_NOISE_LOW_HZ)
        & (freqs < _SNR_NOISE_HIGH_HZ)
        & (np.abs(freqs - tone_hz) > _SNR_TONE_GUARD_HZ)
    )
    if not lobe.any() or np.count_nonzero(noise_bins) < 8:
        return float("nan")
    gain = _bandpass_response(freqs[noise_bins], fs)
    density = float(np.median(psd[noise_bins] / gain)) / np.log(2.0)
    noise = density * df * np.count_nonzero(lobe)
    tone = float(np.sum(psd[lobe])) * df - noise
    if density <= 0 or tone <= 0:
        return float("nan")
    return float(10.0 * np.log10(tone / (density * SNR_REF_BANDWIDTH_HZ)))


def _bandpass_response(freqs: NDArray, fs: int) -> NDArray:
    """``_bandpass_power`` for an array of frequencies, floored at 0.05 so
    bins far down the skirt are not blown up into the noise estimate."""
    try:
        sos = bandpass_sos(
            SSTV_BANDPASS_LOW_HZ, SSTV_BANDPASS_HIGH_HZ, fs, order=SSTV_BANDPASS_ORDER
        )
    except ValueError:
        return np.ones_like(freqs)
    _, h = signal.sosfreqz(sos, worN=np.asarray(freqs, dtype=np.float64), fs=fs)
    return np.maximum(np.abs(h) ** 4, 0.05)


# --- Matched-filter header search (weak signals) ---------------------------
#
# The run detector above thresholds a per-sample frequency track, which
# falls apart near 0 dB SNR (2500 Hz). The header itself carries far more
# energy than that: 600 ms of one tone, then ten 30 ms FSK symbols. The
# matched search works on tone energies instead and decodes headers down
# to about −9 dB. It runs only when the run detector found nothing.

#: Leader search: power spectra of 100 ms frames every 20 ms, summed over
#: 15 frames (a 380 ms window, well inside the 610 ms leader).
_MATCH_FRAME_S: float = 0.100
_MATCH_HOP_S: float = 0.020
_MATCH_FRAMES: int = 15

#: A window is a leader candidate when the Hann main lobe (5 bins) at
#: its strongest bin within ``_AFC_MAX_OFFSET_HZ`` of 1900 Hz holds this
#: share of the band's energy. White noise peaks at ~0.08; a leader at −12 dB SNR is ~0.15.
#: Flat image areas pass too; the template checks below reject them.
_MATCH_GATE_PURITY: float = 0.12

#: Acceptance thresholds on the aligned header. Each value is a tone
#: fraction: the share of a 30 ms segment's energy at the expected tone
#: (1 for a clean tone, ~0.02 for noise). Real headers at −9 dB score
#: ~0.2 on every part; the worst image-content candidates across all 22
#: modes reached 0.06 on the data bits and 0.011 on the weakest bit.
_MATCH_MIN_LEADER: float = 0.10
_MATCH_MIN_SYNC: float = 0.10
_MATCH_MIN_BITS: float = 0.12
_MATCH_MIN_BIT: float = 0.03

#: How far back from its latest candidate the matched search looks for
#: a start bit: a leader-only candidate stretch needs ~1.3 s.
_MATCH_SEARCH_S: float = 1.5

#: Smallest disagreement between the run detector's header end and the
#: template's that is treated as a slip and corrected.
_REALIGN_MIN_S: float = 0.001

#: The ten header symbols after the leader: start, 7 data, parity, stop.
_HEADER_SYMBOLS: int = VIS_DATA_BITS + 3


def _leader_windows(arr: NDArray, fs: int) -> tuple[NDArray, NDArray, int, int]:
    """Leader purity and peak frequency for every ``_MATCH_FRAMES`` window.

    Returns ``(purity, peak_hz, frame_len, hop)``; window ``i`` covers
    ``arr[i * hop : i * hop + frame_len + (_MATCH_FRAMES - 1) * hop]``.
    Empty arrays when the buffer is shorter than one window. Frames are
    transformed in chunks and only the 1000–2500 Hz bins are kept, so a
    long recording does not need its whole spectrogram in memory.
    """
    n_frame = int(round(_MATCH_FRAME_S * fs))
    hop = int(round(_MATCH_HOP_S * fs))
    empty = np.empty(0)
    if n_frame < 16 or hop < 1:
        return empty, empty, n_frame, hop
    n_frames = (arr.size - n_frame) // hop + 1
    if n_frames < _MATCH_FRAMES:
        return empty, empty, n_frame, hop
    freqs = np.fft.rfftfreq(n_frame, 1.0 / fs)
    band = np.flatnonzero((freqs > SSTV_BANDPASS_LOW_HZ) & (freqs < SSTV_BANDPASS_HIGH_HZ))
    if band.size < 8:
        return empty, empty, n_frame, hop
    window = np.hanning(n_frame)
    power = np.empty((n_frames, band.size))
    chunk = 256
    for c0 in range(0, n_frames, chunk):
        idx = np.arange(c0, min(n_frames, c0 + chunk))[:, None] * hop + np.arange(n_frame)
        spec = np.fft.rfft(arr[idx] * window, axis=1)
        power[c0 : c0 + idx.shape[0]] = np.abs(spec[:, band]) ** 2
    csum = np.vstack([np.zeros(band.size), np.cumsum(power, axis=0)])
    summed = csum[_MATCH_FRAMES:] - csum[:-_MATCH_FRAMES]
    total = np.sum(summed, axis=1)
    bf = freqs[band]
    search = np.flatnonzero(np.abs(bf - VIS_LEADER_HZ) <= _AFC_MAX_OFFSET_HZ)
    peak = search[np.argmax(summed[:, search], axis=1)]
    rows = np.arange(summed.shape[0])
    lobe = np.zeros(summed.shape[0])
    for d in (-2, -1, 0, 1, 2):  # Hann main lobe
        lobe += summed[rows, np.clip(peak + d, 0, band.size - 1)]
    with np.errstate(divide="ignore", invalid="ignore"):
        purity = np.where(total > 0, lobe / total, 0.0)
    # Parabolic interpolation on the log power: a few Hz, enough to align
    # 30 ms segments; the accepted header's leader is measured exactly.
    lm = np.log(
        summed[rows[:, None], np.clip(peak[:, None] + np.arange(-1, 2), 0, band.size - 1)]
        + 1e-30
    )
    den = lm[:, 0] - 2.0 * lm[:, 1] + lm[:, 2]
    with np.errstate(divide="ignore", invalid="ignore"):
        frac = np.where(den < 0, 0.5 * (lm[:, 0] - lm[:, 2]) / den, 0.0)
    peak_hz = bf[peak] + np.clip(frac, -0.5, 0.5) * float(freqs[1] - freqs[0])
    return purity, peak_hz, n_frame, hop


def _tone_fractions(
    arr: NDArray, fs: int, offset_hz: float, seg: int
) -> Callable[[NDArray], NDArray]:
    """Return ``fractions(starts)``: for each segment ``arr[a : a + seg]``
    the share of its energy at the leader, sync, "1" and "0" tones (rows
    in that order, all shifted by ``offset_hz``). ``2 |Σ x e^{-jωn}|² /
    (seg · Σ x²)`` is 1 for a pure tone, ~``fs / (seg · bandwidth)`` for
    noise. Running sums make any number of segments cheap."""
    w = 2.0 * np.pi * np.arange(arr.size) / fs
    energy = np.concatenate(([0.0], np.cumsum(arr * arr)))
    sums = [
        np.concatenate(([0j], np.cumsum(arr * np.exp(-1j * (f + offset_hz) * w))))
        for f in (VIS_LEADER_HZ, VIS_SYNC_HZ, VIS_BIT1_HZ, VIS_BIT0_HZ)
    ]

    def fractions(starts: NDArray) -> NDArray:
        e = energy[starts + seg] - energy[starts]
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.array([
                np.where(e > 0, 2.0 * np.abs(s[starts + seg] - s[starts]) ** 2 / (seg * e), 0.0)
                for s in sums
            ])

    return fractions


def _header_score(fractions: Callable[[NDArray], NDArray], t: NDArray, seg: int) -> NDArray:
    """Template match for a start bit beginning at each ``t``: the mean
    of the leader, start bit, data + parity bits (whichever FSK tone is
    stronger) and stop bit tone fractions, each part weighted equally."""
    leader = np.mean([fractions(t - (10 - i) * seg)[0] for i in range(10)], axis=0)
    start = fractions(t)[1]
    stop = fractions(t + (_HEADER_SYMBOLS - 1) * seg)[1]
    bits = np.mean(
        [np.max(fractions(t + k * seg)[2:4], axis=0) for k in range(1, VIS_DATA_BITS + 2)],
        axis=0,
    )
    return np.asarray((leader + start + stop + bits) / 4.0)


def _accept_header(
    fractions: Callable[[NDArray], NDArray], t0: int, seg: int
) -> int | None:
    """Check a header aligned with its start bit at ``t0`` and decode it.

    Leader, start, stop and data bits must each carry their tone
    (``_MATCH_MIN_*``), start and stop must be 1200 Hz rather than
    another header tone, and the bits must pass even parity. Returns the
    VIS code, or ``None`` if any check fails.
    """
    f = fractions(t0 + np.arange(-10, _HEADER_SYMBOLS) * seg)
    leader = float(np.mean(f[0, :10]))
    start, stop = f[:, 10], f[:, 10 + _HEADER_SYMBOLS - 1]
    data = f[:, 11 : 10 + _HEADER_SYMBOLS - 1]
    bit_tone = np.max(data[2:4], axis=0)
    if (
        leader < _MATCH_MIN_LEADER
        or min(start[1], stop[1]) < _MATCH_MIN_SYNC
        or start[1] < max(start[0], start[2], start[3])
        or stop[1] < max(stop[0], stop[2], stop[3])
        or float(np.mean(bit_tone)) < _MATCH_MIN_BITS
        or float(np.min(bit_tone)) < _MATCH_MIN_BIT
    ):
        return None
    bits = (data[2] > data[3]).astype(int)
    if int(bits.sum()) % 2 != 0:
        return None
    code = 0
    for i, b in enumerate(bits[:VIS_DATA_BITS]):
        code |= int(b) << i
    return code


def _header_confirmed(
    arr: NDArray, fs: int, end: int, offset_hz: float
) -> tuple[int, int] | None:
    """Check the header the run detector reports, ending at ``end``,
    with ``_accept_header``, and return ``(code, end)`` as the template
    reads them once re-aligned to its peak (within half a bit), or
    ``None`` if it fails.

    Near 0 dB the run detector can lock onto noise ahead of the leader,
    or slip a bit late and read a wrong code; rejecting those lets the
    next hit, trial or the matched search find the real header. On a
    header it read correctly it can still be a few milliseconds out,
    which the template alignment corrects. The caller guarantees half a
    bit of audio after ``end``.
    """
    seg = int(round(VIS_BIT_DURATION_S * fs))
    t0 = end - _HEADER_SYMBOLS * seg
    half = seg // 2
    base = t0 - 10 * seg - half
    if base < 0 or end + half > arr.size:
        return None
    fractions = _tone_fractions(arr[base : end + half], fs, offset_hz, seg)
    local = t0 - base
    trial = np.arange(local - half, local + half + 1)
    best = int(trial[int(np.argmax(_header_score(fractions, trial, seg)))])
    code = _accept_header(fractions, best, seg)
    if code is None:
        return None
    return code, base + best + _HEADER_SYMBOLS * seg


def _matched_scan(arr: NDArray, fs: int) -> tuple[int, int, int, int, float] | None:
    """Find a VIS header by tone energy rather than by frequency runs.

    1. Leader candidates: windows whose 1900 Hz (± AFC range) peak is
       pure enough (``_leader_windows``); runs of them are grouped, and
       each group's peak frequency gives the tuning offset.
    2. Alignment: the start-bit time maximising ``_header_score``, on a
       1 ms grid and then to the sample.
    3. Acceptance and decoding: ``_accept_header``. The offset is then
       measured precisely on the aligned leader (``_measure_tone``).

    Returns ``(code, end, leader_start, leader_end, offset_hz)`` for the
    first accepted header: what ``_scan_for_vis`` yields, plus the offset.
    """
    purity, peak_hz, n_frame, hop = _leader_windows(arr, fs)
    hot = np.flatnonzero(purity >= _MATCH_GATE_PURITY)
    if hot.size == 0:
        return None
    seg = int(round(VIS_BIT_DURATION_S * fs))
    span = n_frame + (_MATCH_FRAMES - 1) * hop
    ms = max(1, int(round(fs / 1000)))
    # Latest start bit whose header ends half a bit before the buffer
    # does, the margin ``detect_vis_afc`` asks of the run detector too.
    last = arr.size - _HEADER_SYMBOLS * seg - seg // 2
    for group in np.split(hot, np.flatnonzero(np.diff(hot) > 1) + 1):
        g_lo = int(group[0]) * hop
        g_hi = min(arr.size, int(group[-1]) * hop + span)
        offset = float(np.median(peak_hz[group])) - VIS_LEADER_HZ
        if abs(offset) > _AFC_MAX_OFFSET_HZ:
            continue
        # The start bit follows the leader: search from 200 ms into the
        # candidate stretch to 350 ms past it (the window can end up to
        # its own length beyond the leader), and no further back than
        # ``_MATCH_SEARCH_S`` from there, so a long steady tone ahead of
        # the leader (a tune-up carrier, a flat image area) does not
        # blow up the running sums.
        hi = min(last, g_hi + int(0.35 * fs))
        lo = max(10 * seg, g_lo + int(0.2 * fs), hi - int(_MATCH_SEARCH_S * fs))
        if hi <= lo:
            continue
        base = lo - 10 * seg
        fractions = _tone_fractions(arr[base : hi + _HEADER_SYMBOLS * seg], fs, offset, seg)
        coarse = np.arange(lo, hi, ms) - base
        t0 = int(coarse[int(np.argmax(_header_score(fractions, coarse, seg)))])
        if hi == last and base + t0 + ms >= hi:
            # Best at the buffer edge: the header may end past it, and a
            # truncated header can still pass the template. Wait.
            continue
        fine = np.arange(max(10 * seg, t0 - ms), min(hi - base, t0 + ms + 1))
        if fine.size:
            t0 = int(fine[int(np.argmax(_header_score(fractions, fine, seg)))])
        code = _accept_header(fractions, t0, seg)
        if code is None:
            continue
        t_abs = base + t0
        l_start = t_abs - 10 * seg + int(round(0.005 * fs))
        l_end = t_abs - int(round(0.005 * fs))
        tone, _ = _measure_tone(arr, fs, l_start, l_end, VIS_LEADER_HZ + offset, 20.0)
        if np.isfinite(tone) and abs(tone - VIS_LEADER_HZ) <= _AFC_MAX_OFFSET_HZ:
            offset = tone - VIS_LEADER_HZ
        return code, t_abs + _HEADER_SYMBOLS * seg, l_start, l_end, offset
    return None


def _moving_average(x: NDArray[np.float64], n: int) -> NDArray[np.float64]:
    """``np.convolve(x, ones(n) / n, mode="same")`` from a running sum.

    O(len(x)) instead of O(len(x) · n): the idle VIS hunt smooths a 3 s
    buffer with 96- and 960-tap boxes on every feed, which made the
    direct convolution its largest cost.
    """
    padded = np.concatenate((np.zeros(n // 2), x, np.zeros((n - 1) // 2)))
    csum = np.concatenate(([0.0], np.cumsum(padded)))
    return (csum[n:] - csum[:-n]) / n


def _smoothed_tracks(arr: NDArray, fs: int) -> tuple[NDArray, NDArray, int]:
    """``(smooth, leader_smooth, smooth_n)``: the IF track smoothed for
    the run detector.

    ``smooth`` is a 2 ms boxcar, narrow enough that the 10 ms mid-leader
    break stays distinguishable from the 30 ms start bit.
    ``leader_smooth`` (20 ms) is used only for the leader-presence check:
    it averages ~10 independent noise samples, a far steadier 1900 Hz
    estimate on weak signals, while the 300 ms leader barely notices the
    edge smearing.
    """
    inst = instantaneous_frequency(arr, fs)
    smooth_n = max(1, int(round(0.002 * fs)))
    smooth = _moving_average(inst, smooth_n) if smooth_n > 1 else inst
    leader_smooth_n = max(1, int(round(0.020 * fs)))
    leader_smooth = (
        _moving_average(inst, leader_smooth_n) if leader_smooth_n > smooth_n else smooth
    )
    return smooth, leader_smooth, smooth_n


def _scan_for_vis(
    smooth: NDArray,
    leader_smooth: NDArray,
    fs: int,
    smooth_n: int,
    weak_signal: bool,
    offset_hz: float,
) -> Iterator[tuple[int, int, int, int]]:
    """Run-based VIS search on an IF track, all tones shifted by ``offset_hz``.

    Yields ``(code, end, leader_start, leader_end)`` for every valid
    header, in buffer order, so a caller that rejects one can go on to
    the next. The leader span is the window the leader check accepted,
    which ``detect_vis_afc`` reuses to measure the offset.
    """
    if offset_hz:
        smooth = smooth - offset_hz
        leader_smooth = leader_smooth - offset_hz
    bit_samples = int(round(VIS_BIT_DURATION_S * fs))
    # The mid-leader break is 10 ms; require start-bit candidates to be at
    # least 17 ms long so we never mistake the break for the start bit.
    # 17 ms gives 7 ms of margin above the 10 ms break while allowing for
    # noise-fragmented start bits that fall short of the ideal 30 ms.
    # In weak-signal mode we relax further to 15 ms — a fading signal may
    # not produce a full-duration run, but 15 ms is still safely longer
    # than the 10 ms break.
    min_start_bit_samples = int(round((0.015 if weak_signal else 0.017) * fs))

    sync_mask = (smooth > 1100.0) & (smooth < 1300.0)
    runs = find_runs(sync_mask)

    # Merge runs separated by gaps shorter than 5 ms. At lower signal
    # levels, brief noise spikes in the FM demod can split a 30 ms
    # start bit into two halves that each fall below the minimum
    # duration threshold. 5 ms is safely below the 10 ms mid-leader
    # break (which is a standalone sync-band *run* at 1200 Hz, not a
    # gap) and far below the 300 ms leader sections that bracket it.
    merge_gap = max(1, int(round(0.005 * fs)))
    merged: list[tuple[int, int]] = []
    for start, end in runs:
        if merged and start - merged[-1][1] <= merge_gap:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    runs = merged

    # Minimum number of samples of 1900 Hz leader we expect before the
    # start bit. We check ~200 ms of the ~300 ms second leader half;
    # being lenient avoids rejecting real signals where the first
    # leader half was clipped by the recording start.
    leader_check_samples = int(round(0.200 * fs))
    # Require at least 35 % of the leader_smooth samples to be in the
    # leader band (1800–2000 Hz).  The 20 ms smooth already suppresses
    # most per-sample IF noise, so a marginally weak 1900 Hz leader
    # reliably lands above 35 %.  In weak-signal mode the threshold
    # drops to 20 % for signals deep in the noise.
    leader_frac_threshold = 0.20 if weak_signal else 0.35

    for run_start, run_end in runs:
        if (run_end - run_start) < min_start_bit_samples:
            continue

        # Leader validation: reject sync-band runs that aren't preceded
        # by the 1900 Hz leader tone. Without this, noise bursts with
        # valid-parity bit patterns (especially 0x00 — all zeros, even
        # parity) create false VIS detections.
        #
        # v0.6.14 audit (VIS low): a start-bit run too close to the buffer
        # start to have a full check window in front of it used to skip
        # the leader check entirely (``leader_end == leader_start == 0``)
        # or judge it on a few ms of audio. That is exactly the situation
        # after an unknown-VIS trim in ``Decoder._feed_idle`` (the buffer
        # restarts 200 ms before the rejected header's end), so noise right at
        # the head of the buffer sailed through. No room for the leader
        # means no leader: treat it as a failed check. The second leader
        # half is 300 ms, so a real header always has the 200 ms window.
        leader_end = run_start - int(round(0.005 * fs))  # skip transition
        leader_start = leader_end - leader_check_samples
        if leader_start < 0:
            continue
        leader_region = leader_smooth[leader_start:leader_end]
        leader_in_band = float(np.mean(
            (leader_region > 1800.0) & (leader_region < 2000.0)
        ))
        if leader_in_band < leader_frac_threshold:
            continue

        # The first data bit follows the start bit by exactly bit_samples.
        # Aligning to ``run_start`` rather than ``run_end`` is more robust
        # to filter ringing at the trailing edge of the start bit.
        #
        # Subtract half the smoothing window: the leading 1900→1200
        # transition becomes a linear ramp under the boxcar smoother, and
        # the (>1100 & <1300) threshold crosses partway *into* that ramp,
        # so the detected run_start is ~smooth_n/2 samples *late* relative
        # to the true start of the start bit. Compensating here keeps the
        # subsequent bit-window sampling centered on each data bit.
        first_data_bit = run_start + bit_samples - smooth_n // 2
        if first_data_bit < 0:
            continue
        last_chunk_end = first_data_bit + (VIS_DATA_BITS + 2) * bit_samples
        if last_chunk_end > len(smooth):
            continue

        # Sample each 30 ms window's central 60% to dodge bit-edge ringing.
        # Uses the 30th percentile rather than the median: for clean signals
        # the two are identical (low intra-window variance), but for noisy
        # over-the-air / acoustic coupling the 30th percentile correctly
        # recovers "1" bits (1100 Hz) that the median would miss when
        # brief 1100 Hz dips are surrounded by smeared 1300 Hz energy.
        margin = bit_samples // 5
        chunk_freqs: list[float] = []
        for i in range(VIS_DATA_BITS + 2):
            chunk_start = first_data_bit + i * bit_samples
            chunk_end = chunk_start + bit_samples
            mid = smooth[chunk_start + margin : chunk_end - margin]
            if mid.size == 0:
                mid = smooth[chunk_start:chunk_end]
            chunk_freqs.append(float(np.percentile(mid, 30)))

        data_freqs = chunk_freqs[:VIS_DATA_BITS]
        parity_freq = chunk_freqs[VIS_DATA_BITS]
        stop_freq = chunk_freqs[VIS_DATA_BITS + 1]

        # 1100 Hz = 1, 1300 Hz = 0 (per PySSTV).
        data_bits = [1 if f < VIS_SYNC_HZ else 0 for f in data_freqs]
        parity_bit = 1 if parity_freq < VIS_SYNC_HZ else 0

        # Stop bit must be a sync-band tone (1200 Hz).
        if not (1100.0 < stop_freq < 1300.0):
            continue

        # Even parity: total number of 1s (data + parity) must be even.
        if (sum(data_bits) + parity_bit) % 2 != 0:
            continue

        # Reconstruct the VIS byte LSB-first.
        code = 0
        for i, bit in enumerate(data_bits):
            code |= bit << i

        yield code, last_chunk_end, leader_start, leader_end


__all__ = [
    "VIS_BIT0_HZ",
    "VIS_BIT1_HZ",
    "VIS_BIT_DURATION_S",
    "VIS_BREAK_DURATION_S",
    "VIS_DATA_BITS",
    "VIS_LEADER_DURATION_S",
    "VIS_LEADER_HZ",
    "AFC_DEADBAND_HZ",
    "VIS_SYNC_HZ",
    "VisResult",
    "detect_vis",
    "detect_vis_afc",
]
