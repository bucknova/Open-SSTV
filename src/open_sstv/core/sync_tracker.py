# SPDX-License-Identifier: GPL-3.0-or-later
"""Track line timing on weak signals with a matched filter and a weighted line fit.

Thresholding the instantaneous-frequency track for 1200 Hz runs works on
strong signals but collapses around 10 dB SNR (2500 Hz reference
bandwidth): FM "clicks" fragment the sync runs and false candidates drag
a least-squares slant fit off by tens of samples. Line timing combines
two estimates.

1. ``sync_score`` applies a **non-coherent matched filter** at each sample ``n``.
   Two sliding DFTs correlate the analytic signal with 1200 Hz over the
   sync and 1500 Hz over the porch, using one cumulative sum per tone.
   The score is the sum of the two tone energies divided by the window
   energy. It ranges over ``[0, 1]``, peaks at 1 exactly where a
   clean sync starts, is amplitude-invariant, and has a sharp triangular
   peak instead of the flat plateau a lowpass energy detector gives.
   The 1500 Hz porch follows sync in every mode and marks its trailing
   edge independently of the preceding image content.

2. ``LineTracker`` fits sync positions to ``t_k = a + b·k``. The slope
   reflects TX/RX clock drift. Each observation is the matched-filter
   peak near the predicted sync. **Tukey-biweight IRLS** weights peaks
   by contrast and gives large outliers nearly zero weight. Combining
   observations across lines keeps timing within a sample or two of
   the true sync down to around −1 dB SNR.
   Predictions bridge missing syncs during fades ("flywheel").
   ``signal_lost`` flags a likely end of transmission when peaks miss
   the grid for ~10 s. Consistent, confident outliers start a new
   **segment** so the fit can follow a timing step after an audio
   dropout or sound-card glitch, or a sudden change of period from a
   sender whose clock wanders. The tracker finds a step too large for
   the search window from the strongest peak over a full line period.

Both decoders use ``LineTracker``. The live decoder (``incremental_decoder``)
commits each line as soon as it observes its sync. The batch decoder
(``decoder.decode_wav``) searches each line again around the final fit
(``track_line_starts(refine=True)``).

For AFC, ``offset_hz`` shifts both filter tones by the tuning error measured
on the VIS leader or, for images detected by ``sync_detect``, on the sync tone.

Public API
----------
sync_score(x, fs, sync_ms, porch_ms, offset_hz=0.0) -> NDArray
score_valid_len(n, fs, sync_ms, porch_ms) -> int
locate_peak(score, lo, hi) -> (position, contrast)
LineTracker(line_period, line0_hint, fs)
track_line_starts(score, fs, line_period, n_lines, line0_hint, *,
                  refine=True, valid_len=None) -> list[int]
SCORE_EDGE_S, CONFIDENT_CONTRAST
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from open_sstv.core.demod import SSTV_BLACK_HZ, SSTV_SYNC_HZ, analytic_signal

if TYPE_CHECKING:
    from numpy.typing import NDArray


# === Tracker tuning ===

#: Base search half-width in seconds, before allowing for drift. It covers
#: VIS timing error on line 0 and jitter from noise on subsequent lines.
_BASE_HALF_WIN_S: float = 0.004

#: Largest TX/RX clock mismatch the acquisition windows allow for. Cheap
#: USB sound cards reach ~2000 ppm; 4000 leaves headroom.
_MAX_DRIFT_PPM: float = 4000.0

#: Hold the slope at the nominal period during acquisition. Two or three
#: noisy peaks can skew a slope estimate. The weighted median gives an
#: intercept estimate from the first line.
_ACQUIRE_LINES: int = 8

#: After acquisition, add this fraction of a period per line since the
#: last observation to the base half-width plus three fit sigmas.
_TRACK_SLOPE_UNCERT: float = 2.0e-4

#: Tukey biweight constant in units of the MAD-based sigma estimate.
#: A lower bound on sigma (samples) allows for jitter on clean signals.
_TUKEY_C: float = 4.685
_SIGMA_FLOOR: float = 1.5

#: Minimum contrast for a segment break. The fit uses continuous weights.
#: Noise peak contrast varies by mode (~0.1–0.65) and tends to be high
#: for short porches such as Martin's. Require five consistent peaks
#: before splitting a segment.
CONFIDENT_CONTRAST: float = 0.45

#: ``signal_lost`` compares the median peak distance from the current fit
#: with ``_LOST_MEDIAN_FRAC`` over the last
#: ``max(_LOST_MIN_LINES, _LOST_MIN_S / line period)`` lines.
#: Each distance is a fraction of the original search half-width. Noise
#: lands anywhere in the window (median ~0.5); a tracked signal measured
#: at most 0.23 on a colour photo at −6 dB SNR in Martin, Scottie,
#: Robot 36 and PD. At 0.45 the median only crosses once ~90 % of the
#: window is noise (0.5 / (1 − 0.45)), so a fade of most of 10 s is
#: still bridged. Scaling by window width accommodates jitter that can
#: exceed a fixed radius in ms on Scottie's 9 ms sync at −3 dB.
#: A late cutoff favours a few rows of noise over a truncated image.
_LOST_MIN_LINES: int = 24
_LOST_MIN_S: float = 10.0
_LOST_MEDIAN_FRAC: float = 0.45

#: Start a segment when consecutive confident peaks agree on a shift
#: exceeding the Tukey threshold and at least ``_STEP_MIN_S``.
_STEP_LINES: int = 5
_STEP_MIN_S: float = 0.0008

#: Keep the previous fit if the period deviates from nominal by more
#: than this fraction, beyond the expected clock mismatch.
_MAX_SLOPE_DEV: float = 0.01

#: Re-acquire after a timing jump too large for the search window, such
#: as a sender's sound card replaying 100 ms of audio. Every observed
#: line also reports the best peak over the full line period ending at
#: the narrow window. When ``_JUMP_LINES`` consecutive lines put that
#: peak outside the narrow window at the same offset (within
#: ``_JUMP_TOL_S``), with contrast at least ``_JUMP_CONTRAST`` and
#: ``_JUMP_MARGIN`` above the narrow peak, the next line starts a new
#: segment at that offset. Real jumps agree to ~0.1 ms. Noise peaks land
#: anywhere in the period: on simulated noise whose every full-period
#: peak passed the contrast test, 1–3 false jumps occurred per 100,000
#: lines in Robot 36, Martin M4 and Scottie S1.
_JUMP_LINES: int = 3
_JUMP_TOL_S: float = 0.001
_JUMP_CONTRAST: float = 0.6
_JUMP_MARGIN: float = 0.3
#: Offsets are read in ``[−_JUMP_EARLY, 1 − _JUMP_EARLY)`` periods.
_JUMP_EARLY: float = 0.25

#: End of a buffer (seconds) whose score is not yet final: the
#: bandpass (``sosfiltfilt``) and Hilbert transform both see the buffer
#: edge, and their transients reach ~5 ms back from it.
SCORE_EDGE_S: float = 0.010


def score_valid_len(n: int, fs: float, sync_ms: float, porch_ms: float) -> int:
    """Return the usable prefix length of ``sync_score`` for ``n`` input samples.

    Reserve space for the full correlation window and filter edge transient.
    """
    ts = max(1, int(round(sync_ms / 1000.0 * fs)))
    tp = max(1, int(round(porch_ms / 1000.0 * fs)))
    return max(0, n - ts - tp - int(round(SCORE_EDGE_S * fs)))


def _sliding_sum(z: NDArray, length: int) -> NDArray:
    """Compute ``out[i] = sum(z[i : i + length])`` for ``i`` in ``0 .. len(z) − length``."""
    c = np.empty(z.size + 1, dtype=z.dtype)
    c[0] = 0
    np.cumsum(z, out=c[1:])
    n = z.size - length + 1
    return c[length : length + n] - c[:n]


def sync_score(
    x: NDArray,
    fs: float,
    sync_ms: float,
    porch_ms: float,
    offset_hz: float = 0.0,
) -> NDArray[np.float64]:
    """Score each sample as a possible sync start.

    Pass SSTV-band audio ``x`` from ``sstv_bandpass``. ``score[n]`` is the
    fraction of energy in ``x[n : n + sync + porch]`` at 1200 Hz during sync
    and 1500 Hz during the porch, with both tones shifted by ``offset_hz``.
    The result has the length of ``x`` and ends in zeros where the full
    window would extend past the buffer.
    """
    arr = np.asarray(x, dtype=np.float64)
    out = np.zeros(arr.size, dtype=np.float64)
    ts = max(1, int(round(sync_ms / 1000.0 * fs)))
    tp = max(1, int(round(porch_ms / 1000.0 * fs)))
    if arr.size < ts + tp + 1:
        return out
    z = analytic_signal(arr)
    # Only |corr| matters, so both phase ramps can start at the buffer origin.
    w = 2.0 * np.pi * np.arange(arr.size) / fs
    a = np.abs(_sliding_sum(z * np.exp(-1j * (SSTV_SYNC_HZ + offset_hz) * w), ts))
    b = np.abs(_sliding_sum(z * np.exp(-1j * (SSTV_BLACK_HZ + offset_hz) * w), tp))
    e = _sliding_sum(np.abs(z) ** 2, ts + tp)
    n = e.size
    num = a[:n] ** 2 / ts + b[ts : ts + n] ** 2 / tp
    with np.errstate(divide="ignore", invalid="ignore"):
        s = np.where(e > 0, num / e, 0.0)
    out[:n] = np.clip(np.nan_to_num(s), 0.0, 1.0)
    return out


def locate_peak(score: NDArray, lo: int, hi: int) -> tuple[float, float]:
    """Return ``(position, contrast)`` for the peak in ``score[lo:hi]``.

    A parabola through the three samples around the maximum refines the
    position. Contrast measures peak height above the local noise floor
    as ``(peak − median) / (1 − median)``. It is ``0`` for a flat window
    and ``1`` for a perfect sync on a perfect floor.
    """
    lo = max(0, int(lo))
    hi = min(int(score.size), int(hi))
    if hi - lo < 3:
        return float(lo), 0.0
    seg = score[lo:hi]
    i = int(np.argmax(seg))
    peak = float(seg[i])
    pos = float(lo + i)
    if 0 < i < seg.size - 1:
        den = float(seg[i - 1] - 2.0 * seg[i] + seg[i + 1])
        if den < 0.0:
            pos += 0.5 * float(seg[i - 1] - seg[i + 1]) / den
    floor = float(np.median(seg))
    contrast = (peak - floor) / (1.0 - floor) if floor < 1.0 else 0.0
    return pos, max(0.0, contrast)


@dataclass(slots=True)
class _Segment:
    k_start: int
    a: float  # extrapolated line 0 position for this segment
    b: float  # period
    slope_fitted: bool = False


class LineTracker:
    """Fit sync positions to ``t_k = a + b·k`` using weighted observations.

    For each ``k`` in line order, locate the matched-filter peak in
    ``search_window(k)`` and call ``observe(k, position, contrast)``.
    Use ``position(k)`` for the current estimate of any observed, skipped,
    or future line.
    """

    def __init__(
        self,
        line_period: float,
        line0_hint: float,
        fs: float,
    ) -> None:
        if line_period <= 0:
            raise ValueError(f"line_period must be positive (got {line_period})")
        self._p = float(line_period)
        self._base = _BASE_HALF_WIN_S * fs
        self._step_min = _STEP_MIN_S * fs
        self._segments: list[_Segment] = [_Segment(0, float(line0_hint), self._p)]
        self._k: list[int] = []
        self._y: list[float] = []
        self._q: list[float] = []
        self._sigma: float = _SIGMA_FLOOR
        # Store (k, peak position, original search half-width) or None for a skipped line.
        self._recent: list[tuple[int, float, float] | None] = []
        self._lost_window = max(
            _LOST_MIN_LINES, int(np.ceil(_LOST_MIN_S * fs / self._p))
        )
        #: Span of those lines in seconds.
        self.lost_window_s: float = self._lost_window * self._p / fs
        self._jump_tol = _JUMP_TOL_S * fs
        # (k, offset from the fit) of recent full-period peaks that qualify
        # as a jump; cleared when a line breaks the run.
        self._wide: list[tuple[int, float]] = []

    # --- queries ---

    @property
    def base_half_window(self) -> float:
        """Return the minimum search half-width in samples.

        Batch refinement searches this far on each side of the final fit.
        """
        return self._base

    @property
    def line_period(self) -> float:
        """Return the current period estimate in samples per line."""
        return self._segments[-1].b

    def _segment_for(self, k: int) -> _Segment:
        for seg in reversed(self._segments):
            if k >= seg.k_start:
                return seg
        return self._segments[0]

    def position(self, k: int) -> float:
        """Estimate the sync start for line ``k`` in samples."""
        seg = self._segment_for(k)
        return seg.a + seg.b * k

    def signal_lost(self) -> bool:
        """Report sustained deviations from the fitted grid.

        Use ``_LOST_*`` thresholds to stop predicting lines after transmission ends.
        """
        n = self._lost_window
        if len(self._recent) < n:
            return False
        # Compare all peaks with the current fit. At 0 dB, predictions
        # can drift for a dozen lines during acquisition. Counting those
        # early syncs as misses can end the image prematurely.
        return self.lost_statistic() > _LOST_MEDIAN_FRAC

    def lost_statistic(self) -> float:
        """Return the median relative peak error over the last ``_lost_window`` lines.

        Divide each distance from the current fit by the original search
        half-width. A skipped line counts as 1. The median is ~0.5 for
        noise and ~0.1 at −3 dB SNR for tracked syncs. Return NaN until
        the window fills.
        """
        n = self._lost_window
        if len(self._recent) < n:
            return float("nan")
        r = [
            1.0 if obs is None else min(1.0, abs(obs[1] - self.position(obs[0])) / obs[2])
            for obs in self._recent[-n:]
        ]
        return float(np.median(r))

    def search_window(self, k: int) -> tuple[float, float]:
        """Return the sample range ``(lo, hi)`` for the sync on line ``k``."""
        seg = self._segments[-1]
        pred = seg.a + seg.b * k
        if seg.slope_fitted:
            # After fitting many lines, slope uncertainty is small compared
            # with jitter. Allow for drift only across the observation gap.
            last_k = self._k[-1] if self._k else seg.k_start
            gap = max(1, k - last_k)
            half = self._base + 3.0 * self._sigma + gap * self._p * _TRACK_SLOPE_UNCERT
        else:
            half = self._base + (k - seg.k_start + 1) * self._p * _MAX_DRIFT_PPM * 1e-6
        half = min(half, 0.4 * self._p)
        return pred - half, pred + half

    def wide_window(self, k: int) -> tuple[float, float]:
        """Return one line period ending where ``search_window(k)`` ends.

        A regular sync train has exactly one sync in this range, even after
        a jump out of the narrow window.
        """
        _, hi = self.search_window(k)
        return hi - self._p, hi

    # --- updates ---

    def observe(
        self,
        k: int,
        pos: float,
        contrast: float,
        wide: tuple[float, float] | None = None,
    ) -> None:
        """Record line ``k``'s matched-filter peak and refit.

        ``wide`` is the ``(position, contrast)`` peak in ``wide_window(k)``.
        The tracker uses it to re-acquire after a timing jump.
        """
        lo, hi = self.search_window(k)
        self._recent.append((int(k), float(pos), max(1.0, (hi - lo) / 2.0)))
        self._k.append(int(k))
        self._y.append(float(pos))
        self._q.append(float(contrast))
        self._maybe_split()
        self._refit()
        if wide is not None:
            self._maybe_jump(k, (hi - lo) / 2.0, contrast, wide)

    def _maybe_jump(
        self, k: int, half: float, contrast: float, wide: tuple[float, float]
    ) -> None:
        """Start a segment once ``_JUMP_LINES`` full-period peaks agree on an offset."""
        wpos, wq = wide
        # A peak one period away is the same sync train, so the offset is
        # only known modulo a period. Read it as late rather than early:
        # the jumps seen on air were replayed audio. In Robot 36 a 100 ms
        # replay is 0.68 of a line, and reading it as early would put
        # every later line one row off.
        off = (wpos - self.position(k) + _JUMP_EARLY * self._p) % self._p - (
            _JUMP_EARLY * self._p
        )
        if wq < _JUMP_CONTRAST or wq < contrast + _JUMP_MARGIN or abs(off) <= half:
            self._wide.clear()
            return
        if self._wide and self._wide[-1][0] != k - 1:
            self._wide.clear()
        self._wide.append((int(k), off))
        if len(self._wide) < _JUMP_LINES:
            return
        offs = np.array([o for _, o in self._wide[-_JUMP_LINES:]])
        if float(np.ptp(offs)) > self._jump_tol:
            return
        seg = self._segments[-1]
        self._segments.append(
            _Segment(int(k) + 1, seg.a + float(np.median(offs)), seg.b)
        )
        self._wide.clear()

    def skip(self, k: int) -> None:
        """Count unavailable audio for line ``k`` as a miss for ``signal_lost``.

        The fit stays unchanged.
        """
        del k
        self._recent.append(None)

    def _seg_obs(
        self, seg: _Segment, end: int | None = None
    ) -> tuple[NDArray, NDArray, NDArray]:
        k = np.asarray(self._k, dtype=np.float64)
        sel = k >= seg.k_start
        if end is not None:
            sel &= k < end
        return k[sel], np.asarray(self._y)[sel], np.asarray(self._q)[sel]

    def _maybe_split(self) -> None:
        """Start a new segment after ``_STEP_LINES`` agreeing outliers.

        They agree on a step (the same offset) or on a new period (a
        straight line of their own).
        """
        seg = self._segments[-1]
        if not seg.slope_fitted or len(self._k) < _STEP_LINES:
            return
        ks = np.asarray(self._k[-_STEP_LINES:], dtype=np.float64)
        if ks[0] < seg.k_start:
            return
        ys = np.asarray(self._y[-_STEP_LINES:])
        qs = np.asarray(self._q[-_STEP_LINES:])
        if np.any(qs < CONFIDENT_CONTRAST):
            return
        res = ys - (seg.a + seg.b * ks)
        thr = max(self._step_min, _TUKEY_C * self._sigma)
        if np.all(np.abs(res) > thr) and np.ptp(res) < thr:
            step = float(np.median(res))
            new = _Segment(int(ks[0]), seg.a + step, seg.b)
            self._segments.append(new)
            return
        # A sender whose clock jumps between rates (one on air moved
        # 3000 ppm within a few lines, several times per image) bends the
        # sync train away from the fit. Five confident peaks on a line of
        # their own start a segment with that period. The threshold is
        # fixed because the fit's sigma grows while it lags.
        lim = self._step_min
        if not (np.all(res > lim) or np.all(res < -lim)):
            return
        bb, aa = np.polyfit(ks, ys, 1)
        if abs(bb / self._p - 1.0) > _MAX_SLOPE_DEV:
            return
        if float(np.max(np.abs(ys - (aa + bb * ks)))) < lim:
            self._segments.append(
                _Segment(int(ks[0]), float(aa), float(bb), slope_fitted=True)
            )

    def _refit(self, seg: _Segment | None = None, end: int | None = None) -> None:
        if seg is None:
            seg = self._segments[-1]
        k, y, q = self._seg_obs(seg, end)
        if k.size == 0:
            return
        w0 = np.clip(q, 0.0, 1.0) ** 2 + 1e-6
        if k.size < _ACQUIRE_LINES:
            # With the period fixed, the weighted median of ``y − b·k``
            # limits the effect of isolated noise peaks on the intercept.
            seg.a = _weighted_median(y - seg.b * k, w0)
            return
        a, b = seg.a, seg.b
        sigma = self._sigma
        fitted = False
        for _ in range(6):
            res = y - (a + b * k)
            mad = float(np.median(np.abs(res - np.median(res)))) * 1.4826
            sigma = max(mad, _SIGMA_FLOOR)
            u = res / (_TUKEY_C * sigma)
            tw = np.where(np.abs(u) < 1.0, (1.0 - u * u) ** 2, 0.0)
            w = w0 * tw
            if float(np.sum(w)) < 1e-3 or np.count_nonzero(w > 1e-6) < 3:
                break
            fit = _wls_line(k, y, w)
            if fit is None:
                break
            na, nb = fit
            if abs(nb / self._p - 1.0) > _MAX_SLOPE_DEV:
                break
            a, b = na, nb
            fitted = True
        seg.a, seg.b = a, b
        # Keep the period fixed until an accepted fit narrows ``search_window``.
        seg.slope_fitted = seg.slope_fitted or fitted
        self._sigma = sigma

    def reobserve_all(self, obs: list[tuple[int, float, float]]) -> None:
        """Replace every observation and refit each segment (batch refine)."""
        self._k = [o[0] for o in obs]
        self._y = [o[1] for o in obs]
        self._q = [o[2] for o in obs]
        segs = self._segments
        for i, seg in enumerate(segs):
            end = segs[i + 1].k_start if i + 1 < len(segs) else None
            self._refit(seg, end)


def _weighted_median(v: NDArray, w: NDArray) -> float:
    order = np.argsort(v)
    cw = np.cumsum(w[order])
    return float(v[order][int(np.searchsorted(cw, 0.5 * cw[-1]))])


def _wls_line(k: NDArray, y: NDArray, w: NDArray) -> tuple[float, float] | None:
    sw = float(np.sum(w))
    km = float(np.sum(w * k)) / sw
    ym = float(np.sum(w * y)) / sw
    skk = float(np.sum(w * (k - km) ** 2))
    if skk <= 1e-9:
        return None
    b = float(np.sum(w * (k - km) * (y - ym))) / skk
    return ym - b * km, b


def track_line_starts(
    score: NDArray,
    fs: float,
    line_period: float,
    n_lines: int,
    line0_hint: float,
    *,
    refine: bool = True,
    valid_len: int | None = None,
) -> list[int]:
    """Return sync positions in samples for the available lines in ``score``.

    With ``refine=False``, retain each ``LineTracker`` estimate immediately
    after observation. This keeps decoded rows fixed as live audio arrives.
    With ``refine=True``, repeat the search in a narrow window around the
    final fit and refit the observations to improve timing on early lines.

    Set ``valid_len`` to the length of the finalised prefix of ``score``. It defaults
    to the length of ``score``. A search window extending beyond that limit
    may contain only part of a sync pulse, so a truncated buffer can yield
    fewer than ``n_lines`` positions.
    """
    if n_lines <= 0 or line_period <= 0 or score.size == 0:
        return []
    limit = score.size if valid_len is None else min(score.size, valid_len)
    final = score[:limit]
    tr = LineTracker(line_period, line0_hint, fs)
    committed: list[float] = []
    for k in range(n_lines):
        lo, hi = tr.search_window(k)
        end = int(np.ceil(hi)) + 1
        if end > limit or hi < 0:
            break
        pos, q = locate_peak(final, int(np.floor(lo)), end)
        wlo, _ = tr.wide_window(k)
        wide = locate_peak(final, int(np.floor(wlo)), end) if wlo >= 0 else None
        tr.observe(k, pos, q, wide)
        committed.append(tr.position(k))
    if not refine or len(committed) < _ACQUIRE_LINES:
        return [int(round(p)) for p in committed]
    half = int(np.ceil(tr.base_half_window))
    obs: list[tuple[int, float, float]] = []
    for k in range(len(committed)):
        c = int(round(tr.position(k)))
        pos, q = locate_peak(final, c - half, c + half + 1)
        obs.append((k, pos, q))
    tr.reobserve_all(obs)
    return [int(round(tr.position(k))) for k in range(len(committed))]


__all__ = [
    "CONFIDENT_CONTRAST",
    "LineTracker",
    "SCORE_EDGE_S",
    "locate_peak",
    "score_valid_len",
    "sync_score",
    "track_line_starts",
]
