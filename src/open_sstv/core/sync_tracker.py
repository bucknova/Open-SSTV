# SPDX-License-Identifier: GPL-3.0-or-later
"""Weak-signal line timing: sync matched filter + robust line tracker.

Thresholding the instantaneous-frequency track for 1200 Hz runs works on
strong signals but collapses around 10 dB SNR (2500 Hz reference
bandwidth): FM "clicks" fragment the sync runs and false candidates drag
a least-squares slant fit off by tens of samples. This module has the
two pieces a weak-signal receiver needs instead.

1. ``sync_score`` — a **non-coherent matched filter** for the sync pulse
   and the porch that follows it. At every sample ``n`` it correlates the
   analytic signal against a 1200 Hz tone over exactly the sync length
   and a 1500 Hz tone over the porch length (sliding DFTs computed with
   one cumulative sum each), adds the two energies and normalises by the
   window energy. The result is in ``[0, 1]``, peaks at 1 exactly where a
   clean sync starts, is amplitude-invariant, and has a sharp triangular
   peak instead of the flat plateau a lowpass energy detector gives.
   Every mode has a 1500 Hz porch after its sync, so the porch term pins
   the trailing edge regardless of the image content before the sync.

2. ``LineTracker`` — sync positions are modelled as a straight line
   ``t_k = a + b·k`` (TX/RX clock drift is a slope). For each line the
   tracker searches a window around the prediction, takes the matched
   filter's peak, and refits with **Tukey-biweight IRLS** weighted by
   peak contrast. Noise peaks get near-zero weight instead of dragging
   the fit, so every line's position benefits from all the others: the
   timing stays within a sample or two of the truth to around −1 dB SNR.
   Missing syncs (fades) are bridged by the prediction ("flywheel");
   ``signal_lost`` reports when peaks have stopped landing on the grid
   for ~10 s, i.e. the transmission has ended rather than faded.
   A run of consistent, confident outliers starts a new **segment**, so
   a timing step (audio dropout, sound-card glitch) re-locks instead of
   being outvoted by the lines before it.

Both the batch decoder (``decoder.decode_wav``) and the live per-line
decoder (``incremental_decoder``) drive the same ``LineTracker``, so the
two cannot drift apart. The live decoder commits each line at the
tracker's estimate when that line's sync has been observed; the batch
path additionally re-searches every line against the final fit
(``track_line_starts(refine=True)``).

Frequency offset (AFC): every tone frequency here is shifted by
``offset_hz``, the tuning error measured on the VIS leader (or on the
sync tone, for an image found by ``sync_detect``).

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

#: Half-width (seconds) of every search window on top of the drift
#: allowance: covers VIS-end error on line 0 and per-line noise jitter.
_BASE_HALF_WIN_S: float = 0.004

#: Largest TX/RX clock mismatch the acquisition windows allow for. Cheap
#: USB sound cards reach ~2000 ppm; 4000 leaves headroom.
_MAX_DRIFT_PPM: float = 4000.0

#: Lines observed with the slope pinned to the nominal period before the
#: slope is estimated. Fitting a slope through two or three noisy points
#: is how a weak-signal tracker locks onto noise; the intercept alone is
#: robust (weighted median) from the first line.
_ACQUIRE_LINES: int = 8

#: Once the slope is being fitted, the search half-width shrinks to the
#: base plus three fit sigmas plus this fraction of a line period per
#: line since the last observation (bridging a gap of missed lines).
_TRACK_SLOPE_UNCERT: float = 2.0e-4

#: Tukey biweight tuning constant (in robust-sigma units) and the floor
#: on the robust sigma, in samples, so a near-perfect clean fit does not
#: reject the odd sample of genuine jitter.
_TUKEY_C: float = 4.685
_SIGMA_FLOOR: float = 1.5

#: A peak whose contrast reaches this is treated as a confident sync when
#: deciding segment breaks (the fit itself uses soft weights). Contrast
#: of noise-only peaks is mode-dependent, ~0.1–0.65 (short-porch modes
#: such as Martin run high), so a split also needs five such peaks to
#: agree with each other.
CONFIDENT_CONTRAST: float = 0.45

#: Signal-loss rule (``signal_lost``): over the last
#: ``max(_LOST_MIN_LINES, _LOST_MIN_S / line period)`` lines, the median
#: distance of each sync peak from the current fit, as a fraction of the
#: half-width it was searched in, exceeds ``_LOST_MEDIAN_FRAC``. Noise
#: lands anywhere in the window (median ~0.5); a tracked signal measured
#: at most 0.23 on a colour photo at −6 dB SNR in Martin, Scottie,
#: Robot 36 and PD. At 0.45 the median only crosses once ~90 % of the
#: window is noise (0.5 / (1 − 0.45)), so a fade of most of 10 s is
#: still bridged. Scale-free on purpose: a fixed hit radius in ms is
#: narrower than the peak jitter of Scottie's 9 ms sync at −3 dB.
#: Deliberately late: a false "lost" truncates a real image, a missed
#: one only paints noise rows.
_LOST_MIN_LINES: int = 24
_LOST_MIN_S: float = 10.0
_LOST_MEDIAN_FRAC: float = 0.45

#: Consecutive confident observations that agree with each other but sit
#: this many robust sigmas (and at least ``_STEP_MIN_S``) off the current
#: fit start a new segment.
_STEP_LINES: int = 5
_STEP_MIN_S: float = 0.0008

#: A fitted period further than this from nominal is rejected (the
#: previous fit is kept): never a real clock.
_MAX_SLOPE_DEV: float = 0.01

#: End of a buffer (seconds) whose score is not yet final: the
#: bandpass (``sosfiltfilt``) and Hilbert transform both see the buffer
#: edge, and their transients reach ~5 ms back from it.
SCORE_EDGE_S: float = 0.010


def score_valid_len(n: int, fs: float, sync_ms: float, porch_ms: float) -> int:
    """Length of the prefix of ``sync_score``'s output that more audio
    can no longer change: every sample's correlation window, plus the
    filter edge transient, lies inside the ``n`` samples seen."""
    ts = max(1, int(round(sync_ms / 1000.0 * fs)))
    tp = max(1, int(round(porch_ms / 1000.0 * fs)))
    return max(0, n - ts - tp - int(round(SCORE_EDGE_S * fs)))


def _sliding_sum(z: NDArray, length: int) -> NDArray:
    """``out[i] = sum(z[i : i + length])`` for ``i`` in ``0 .. len(z) − length``."""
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
    """Matched-filter sync likelihood for every candidate start sample.

    ``x`` should already be bandpassed to the SSTV band (the decoders'
    ``sstv_bandpass`` output). ``score[n]`` is the fraction of the energy
    in ``x[n : n + sync + porch]`` explained by a 1200 Hz tone for the
    sync length followed by a 1500 Hz tone for the porch length (both
    shifted by ``offset_hz``); the tail where the window would run off
    the buffer is zero. Same length as ``x``.
    """
    arr = np.asarray(x, dtype=np.float64)
    out = np.zeros(arr.size, dtype=np.float64)
    ts = max(1, int(round(sync_ms / 1000.0 * fs)))
    tp = max(1, int(round(porch_ms / 1000.0 * fs)))
    if arr.size < ts + tp + 1:
        return out
    z = analytic_signal(arr)
    # Phase ramps are referenced to the buffer start; only |corr| is used,
    # so the reference phase is irrelevant.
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
    """Peak of ``score[lo:hi]``: ``(position, contrast)``.

    Position is refined with a parabola through the three samples at the
    maximum. Contrast is ``(peak − median) / (1 − median)`` over the
    window — the peak's height above the local noise floor, ``0`` for a
    flat window and ``1`` for a perfect sync on a perfect floor.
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
    a: float  # position of line 0 on this segment's line
    b: float  # period
    slope_fitted: bool = False


class LineTracker:
    """Robust ``t_k = a + b·k`` sync tracker (see module docstring).

    Feed observations in line order: for each ``k``, call
    ``search_window(k)``, find the matched-filter peak in it, then
    ``observe(k, position, contrast)``. ``position(k)`` is the current
    best estimate for any line (observed, skipped or future).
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
        # Per observed line: (k, peak position, search half-width when it
        # was searched); None for a skipped line.
        self._recent: list[tuple[int, float, float] | None] = []
        self._lost_window = max(
            _LOST_MIN_LINES, int(np.ceil(_LOST_MIN_S * fs / self._p))
        )

    # --- queries ---

    @property
    def base_half_window(self) -> float:
        """Smallest search half-width (samples): the batch refinement
        re-searches each line this far either side of the final fit."""
        return self._base

    @property
    def line_period(self) -> float:
        """Current period estimate (samples per line)."""
        return self._segments[-1].b

    def _segment_for(self, k: int) -> _Segment:
        for seg in reversed(self._segments):
            if k >= seg.k_start:
                return seg
        return self._segments[0]

    def position(self, k: int) -> float:
        """Best estimate of line ``k``'s sync start (samples)."""
        seg = self._segment_for(k)
        return seg.a + seg.b * k

    def signal_lost(self) -> bool:
        """True when recent observations no longer land on the grid.

        Callers use this to stop flywheeling through what is no longer a
        fade but the end of the transmission (see ``_LOST_*``).
        """
        n = self._lost_window
        if len(self._recent) < n:
            return False
        # Judged against the current fit, not each line's prediction when
        # it arrived: at 0 dB an unsettled fit wanders for a dozen lines,
        # and counting those real syncs as misses ends images early.
        return self.lost_statistic() > _LOST_MEDIAN_FRAC

    def lost_statistic(self) -> float:
        """Median, over the last ``_lost_window`` lines, of each peak's
        distance from the current fit as a fraction of the half-width it
        was searched in (a skipped line counts as 1). Noise lands
        anywhere in the window (~0.5); a tracked sync sits near the fit
        (~0.1 at −3 dB SNR). NaN until the window has filled."""
        n = self._lost_window
        if len(self._recent) < n:
            return float("nan")
        r = [
            1.0 if obs is None else min(1.0, abs(obs[1] - self.position(obs[0])) / obs[2])
            for obs in self._recent[-n:]
        ]
        return float(np.median(r))

    def search_window(self, k: int) -> tuple[float, float]:
        """``(lo, hi)`` sample range to search for line ``k``'s sync."""
        seg = self._segments[-1]
        pred = seg.a + seg.b * k
        if seg.slope_fitted:
            # One-line-ahead prediction from a fit over many lines: the
            # slope is pinned far tighter than the per-line jitter, so the
            # window only grows with the gap since the last observation.
            last_k = self._k[-1] if self._k else seg.k_start
            gap = max(1, k - last_k)
            half = self._base + 3.0 * self._sigma + gap * self._p * _TRACK_SLOPE_UNCERT
        else:
            half = self._base + (k - seg.k_start + 1) * self._p * _MAX_DRIFT_PPM * 1e-6
        half = min(half, 0.4 * self._p)
        return pred - half, pred + half

    # --- updates ---

    def observe(self, k: int, pos: float, contrast: float) -> None:
        """Record line ``k``'s matched-filter peak and refit."""
        lo, hi = self.search_window(k)
        self._recent.append((int(k), float(pos), max(1.0, (hi - lo) / 2.0)))
        self._k.append(int(k))
        self._y.append(float(pos))
        self._q.append(float(contrast))
        self._maybe_split()
        self._refit()

    def skip(self, k: int) -> None:
        """Line ``k`` could not be searched (its audio is gone): count it
        as a miss for ``signal_lost`` and keep the fit as it is."""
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
        """Start a new segment after ``_STEP_LINES`` agreeing outliers."""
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

    def _refit(self, seg: _Segment | None = None, end: int | None = None) -> None:
        if seg is None:
            seg = self._segments[-1]
        k, y, q = self._seg_obs(seg, end)
        if k.size == 0:
            return
        w0 = np.clip(q, 0.0, 1.0) ** 2 + 1e-6
        if k.size < _ACQUIRE_LINES:
            # Intercept only, slope pinned at the current period: weighted
            # median of ``y − b·k`` is immune to a minority of noise peaks.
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
        # Only an accepted fit narrows ``search_window``; a failed one
        # leaves the slope at the pinned period.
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
    """Line-start (sync) positions for a whole buffer.

    Runs the ``LineTracker`` over ``score`` line by line. With
    ``refine=False`` each line's position is what the tracker estimated
    right after observing it — exactly what the live decoder commits, so
    already-decoded rows never move as audio arrives (progressive
    decodes). With ``refine=True`` every line is re-searched in a narrow
    window around the final fit and the fit is redone, so early lines get
    the precision of the whole image (one-shot decodes).

    Lines whose search window reaches past ``valid_len`` (default: the
    end of ``score``) are not returned, so a truncated buffer yields fewer
    than ``n_lines``. Pass the length up to which ``score`` is final — a
    sync near the end of a growing buffer must not be committed from a
    half-arrived pulse.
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
        tr.observe(k, pos, q)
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
