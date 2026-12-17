# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for ``open_sstv.core.sync_tracker`` — sync matched filter and the
robust line tracker that times every scan line.

Three layers:

* **Score / peak** — synthetic tones: the matched filter peaks at 1.0 on a
  clean sync, honours the AFC offset, and ``locate_peak`` reports sensible
  contrast.
* **Tracker** — synthetic observations: drift, outliers, a timing step and
  signal loss, with no audio involved.
* **Encoder audio** — real PySSTV transmissions, timed against the exact
  sync starts from ``gen_freq_bits``: unbiased on clean audio, within a
  few samples at 0 dB SNR, through clock drift and missed syncs, and the
  progressive (``refine=False``) positions never move as audio arrives.
"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image
from scipy import signal

from open_sstv.core.dsp_utils import sstv_bandpass
from open_sstv.core.modes import MODE_TABLE, Mode
from open_sstv.core.sync import line0_sync_hint
from open_sstv.core.sync_tracker import (
    LineTracker,
    locate_peak,
    score_valid_len,
    sync_score,
    track_line_starts,
)
from open_sstv.core.vis import detect_vis_afc

FS = 48_000


# === helpers ===


def _tones(segments: list[tuple[float, float]], fs: int = FS) -> np.ndarray:
    """Phase-continuous tone sequence from ``(freq_hz, duration_s)`` pairs."""
    freqs = np.concatenate([np.full(int(round(d * fs)), f) for f, d in segments])
    return np.sin(2 * np.pi * np.cumsum(freqs) / fs)


def _encoder_audio(mode: Mode, seed: int = 7) -> tuple[np.ndarray, list[float]]:
    """Encode a random image; return audio and the true sync start samples."""
    from open_sstv.core.encoder import _PYSSTV_CLASSES  # noqa: PLC0415

    spec = MODE_TABLE[mode]
    cls = _PYSSTV_CLASSES[mode]
    rng = np.random.default_rng(seed)
    img = Image.fromarray(
        rng.integers(0, 256, (cls.HEIGHT, cls.WIDTH, 3), dtype=np.uint8)
    )
    sstv = cls(img, FS, 16)
    t_ms = 0.0
    true: list[float] = []
    for freq, dur in sstv.gen_freq_bits():
        if freq == 1200 and abs(dur - spec.sync_pulse_ms) < 1e-6:
            true.append(t_ms * FS / 1000)
        t_ms += dur
    audio = np.fromiter(sstv.gen_samples(), dtype=np.int16) / 32768.0
    return audio, true


def _add_noise(x: np.ndarray, snr_db: float, seed: int = 1) -> np.ndarray:
    """White noise at ``snr_db`` in a 2500 Hz bandwidth (HF convention)."""
    var = float(np.mean(x**2)) / 10 ** (snr_db / 10) * (FS / 2) / 2500.0
    return x + np.random.default_rng(seed).normal(0.0, np.sqrt(var), x.size)


def _track(audio: np.ndarray, mode: Mode, *, refine: bool = True) -> list[int]:
    spec = MODE_TABLE[mode]
    filt = sstv_bandpass(audio, FS)
    vis = detect_vis_afc(filt, FS)
    assert vis is not None
    score = sync_score(filt, FS, spec.sync_pulse_ms, spec.sync_porch_ms, vis.offset_hz)
    return track_line_starts(
        score,
        FS,
        spec.line_time_ms / 1000 * FS,
        spec.height,
        line0_sync_hint(spec, FS, vis.end),
        refine=refine,
        valid_len=score_valid_len(audio.size, FS, spec.sync_pulse_ms, spec.sync_porch_ms),
    )


# === sync_score / locate_peak ===


def test_score_peaks_at_one_on_clean_sync() -> None:
    x = _tones([(1900, 0.05), (1200, 0.009), (1500, 0.003), (1900, 0.05)])
    s = sync_score(x, FS, 9.0, 3.0)
    start = int(0.05 * FS)
    assert int(np.argmax(s)) == pytest.approx(start, abs=2)
    assert s.max() > 0.95


def test_score_is_amplitude_invariant() -> None:
    x = _tones([(1900, 0.05), (1200, 0.009), (1500, 0.003), (1900, 0.05)])
    np.testing.assert_allclose(sync_score(x, FS, 9, 3), sync_score(0.01 * x, FS, 9, 3))


def test_score_follows_afc_offset() -> None:
    """A sync received 150 Hz high only scores well with ``offset_hz``."""
    x = _tones([(2050, 0.05), (1350, 0.009), (1650, 0.003), (2050, 0.05)])
    assert sync_score(x, FS, 9, 3, offset_hz=150.0).max() > 0.95
    assert sync_score(x, FS, 9, 3).max() < 0.5


def test_score_short_buffer_is_zero() -> None:
    assert not sync_score(np.ones(100), FS, 9, 3).any()


def test_locate_peak_parabolic_and_contrast() -> None:
    score = np.zeros(100)
    score[49:52] = [0.5, 1.0, 0.5]
    pos, contrast = locate_peak(score, 0, 100)
    assert pos == pytest.approx(50.0)
    assert contrast == pytest.approx(1.0)
    _, flat = locate_peak(np.full(50, 0.3), 0, 50)
    assert flat == 0.0


# === LineTracker ===

_P = 7200.0  # Robot 36 line period at 48 kHz


def _run(tracker: LineTracker, truth, *, noise_lines=(), rng=None) -> None:
    rng = rng or np.random.default_rng(0)
    for k, t in enumerate(truth):
        lo, hi = tracker.search_window(k)
        if k in noise_lines:
            tracker.observe(k, float(rng.uniform(lo, hi)), 0.2)
        else:
            assert lo <= t <= hi, f"line {k} outside its search window"
            tracker.observe(k, t + float(rng.normal(0, 1.0)), 0.9)


def test_tracker_absorbs_clock_drift() -> None:
    truth = [1000.0 + k * _P * (1 + 2500e-6) for k in range(240)]
    tr = LineTracker(_P, 1000.0, FS)
    _run(tr, truth)
    assert tr.line_period == pytest.approx(_P * (1 + 2500e-6), rel=2e-6)
    assert max(abs(tr.position(k) - t) for k, t in enumerate(truth)) < 1.0


def test_tracker_ignores_noise_peaks() -> None:
    """A third of the lines are random noise peaks: the fit must not care."""
    truth = [1000.0 + k * _P for k in range(240)]
    tr = LineTracker(_P, 1000.0, FS)
    _run(tr, truth, noise_lines=set(range(3, 240, 3)))
    assert max(abs(tr.position(k) - t) for k, t in enumerate(truth)) < 1.0


def test_tracker_starts_new_segment_on_timing_step() -> None:
    """A dropout removes 300 samples mid-image: lines after it re-lock."""
    truth = [1000.0 + k * _P - (300.0 if k >= 120 else 0.0) for k in range(240)]
    tr = LineTracker(_P, 1000.0, FS)
    for k, t in enumerate(truth):
        tr.search_window(k)
        tr.observe(k, t, 0.9)
    assert abs(tr.position(60) - truth[60]) < 1.0
    assert abs(tr.position(200) - truth[200]) < 1.0


def test_tracker_reports_signal_lost_only_after_sustained_noise() -> None:
    truth = [1000.0 + k * _P for k in range(400)]
    tr = LineTracker(_P, 1000.0, FS)
    rng = np.random.default_rng(3)
    for k in range(100):
        tr.observe(k, truth[k], 0.9)
    assert not tr.signal_lost()
    lost_at = None
    for k in range(100, 400):
        lo, hi = tr.search_window(k)
        tr.observe(k, float(rng.uniform(lo, hi)), 0.2)
        if tr.signal_lost():
            lost_at = k
            break
    # 10 s of Robot 36 lines is ~67 lines; it must not fire much sooner.
    assert lost_at is not None
    assert lost_at >= 100 + 60


def test_rejected_slope_keeps_the_acquisition_window() -> None:
    """A slope fit rejected as no real clock (2 % off) must not switch the
    tracker to the narrow window meant for a fitted slope."""
    tr = LineTracker(_P, 1000.0, FS)
    for k in range(10):
        tr.observe(k, 1000.0 + k * _P * 1.02, 0.9)
    assert tr.line_period == _P
    assert not tr._segments[-1].slope_fitted


def test_tracking_never_reads_past_valid_len() -> None:
    """A line whose search would read past ``valid_len`` is not committed,
    even when the window's fractional end lies just inside it."""
    hint = 1000.3
    _, hi = LineTracker(_P, hint, FS).search_window(0)
    limit = int(np.ceil(hi))  # hi < limit, but the search reads index ``limit``
    score = np.zeros(limit + 100)
    score[limit] = 1.0  # a sync that has not finished arriving
    got = track_line_starts(score, FS, _P, 1, hint, refine=False, valid_len=limit)
    assert got == []


# === encoder audio ===


@pytest.mark.parametrize(
    "mode",
    [Mode.ROBOT_36, Mode.MARTIN_M4, Mode.SCOTTIE_S4, Mode.PD_50, Mode.WRAASE_SC2_120],
)
def test_tracker_is_unbiased_on_encoder_audio(mode: Mode) -> None:
    audio, true = _encoder_audio(mode)
    got = np.asarray(_track(audio, mode))
    err = got - np.asarray(true[: got.size])
    assert got.size == MODE_TABLE[mode].height
    assert abs(float(np.median(err))) < 4.0
    assert float(np.abs(err).max()) < 8.0


@pytest.mark.parametrize("mode", [Mode.ROBOT_36, Mode.MARTIN_M4])
def test_tracker_holds_timing_at_zero_db(mode: Mode) -> None:
    """At 0 dB SNR (2500 Hz) the old threshold detector was tens of samples
    off or lost the image entirely; the tracker stays within a few."""
    audio, true = _encoder_audio(mode)
    lead = np.zeros(FS // 2)
    noisy = _add_noise(np.concatenate([lead, audio, lead]), 0.0)
    got = np.asarray(_track(noisy, mode)) - lead.size
    err = got - np.asarray(true[: got.size])
    assert got.size == MODE_TABLE[mode].height
    assert float(np.abs(err).max()) < 10.0


def test_tracker_follows_clock_drift_in_audio() -> None:
    """Receiver sound card 2000 ppm fast: slope follows, no slant."""
    audio, true = _encoder_audio(Mode.ROBOT_36)
    drifted = signal.resample_poly(audio, 1_002_000, 1_000_000)
    got = np.asarray(_track(drifted, Mode.ROBOT_36))
    err = got - np.asarray(true) * 1.002
    assert float(np.abs(err).max()) < 4.0


@pytest.mark.parametrize("missing", [{0}, {1}, {0, 1}])
def test_missed_leading_syncs_keep_rows_and_parity(missing) -> None:
    """Blank line 0/1 syncs: rows must not shift (Robot 36 even = Cr)."""
    audio, true = _encoder_audio(Mode.ROBOT_36)
    spec = MODE_TABLE[Mode.ROBOT_36]
    n = int(spec.sync_pulse_ms / 1000 * FS)
    damaged = audio.copy()
    for line in missing:
        s = int(true[line])
        damaged[s - 50 : s + n + 50] = 0.5 * np.sin(
            2 * np.pi * 1500 * np.arange(n + 100) / FS
        )
    got = np.asarray(_track(damaged, Mode.ROBOT_36))
    assert got.size == spec.height
    assert float(np.abs(got - np.asarray(true)).max()) < 4.0


def test_progressive_positions_never_move() -> None:
    """D-3 contract: ``refine=False`` positions for the lines in a prefix of
    the audio are identical once more audio has arrived."""
    audio, _ = _encoder_audio(Mode.MARTIN_M4)
    noisy = _add_noise(audio, 3.0)
    full = _track(noisy, Mode.MARTIN_M4, refine=False)
    part = _track(noisy[: noisy.size // 2], Mode.MARTIN_M4, refine=False)
    assert 0 < len(part) < len(full)
    assert part == full[: len(part)]
