# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for ``core.sync_detect``: recognising a mode from line sync alone."""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image
from scipy.signal import hilbert

from open_sstv.core.dsp_utils import sstv_bandpass
from open_sstv.core.encoder import encode
from open_sstv.core.modes import MODE_TABLE, Mode
from open_sstv.core.sync import first_sync_offset_samples
from open_sstv.core.sync_detect import detect_line_sync

FS = 48_000
#: PySSTV's VIS: 300 + 10 + 300 ms leader/break, then ten 30 ms bits.
VIS_S = 0.910


def _blocks(width: int, height: int, seed: int = 3) -> Image.Image:
    """Random coloured blocks: busy, colourful content, unlike a flat
    gradient, so image audio competes with the sync pulses."""
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, size=(max(1, height // 16), max(1, width // 16), 3))
    return Image.fromarray(small.astype(np.uint8)).resize((width, height), Image.NEAREST)


def _signal(mode: Mode) -> tuple[np.ndarray, list[float]]:
    """Clean audio for ``mode`` and the sample index of every line's sync."""
    spec = MODE_TABLE[mode]
    audio = encode(_blocks(spec.width, spec.height), mode, sample_rate=FS)
    audio = audio.astype(np.float64) / 32768.0
    vis_end = VIS_S * FS
    first = vis_end + first_sync_offset_samples(spec, FS)
    period = spec.line_time_ms / 1000.0 * FS
    return audio, [first + k * period for k in range(spec.height)]


def _degrade(x: np.ndarray, snr_db: float, offset_hz: float, seed: int = 1) -> np.ndarray:
    if offset_hz:
        n = np.arange(x.size)
        x = np.real(hilbert(x) * np.exp(2j * np.pi * offset_hz * n / FS))
    var = float(np.mean(x**2)) / 10 ** (snr_db / 10) * (FS / 2) / 2500
    return x + np.random.default_rng(seed).normal(0.0, np.sqrt(var), x.size)


@pytest.mark.parametrize(
    ("mode", "offset"),
    [
        (Mode.ROBOT_36, 70.0),
        (Mode.MARTIN_M1, -60.0),
        (Mode.SCOTTIE_S1, 0.0),
        (Mode.PD_120, 120.0),
        (Mode.SCOTTIE_DX, -30.0),
        (Mode.PASOKON_P3, 40.0),
        # Long syncs, mistuned between offset trials: PD 90 was read as
        # Scottie DX (3/2 its period), Pasokon P7 as P3 (half its period).
        (Mode.PD_90, 90.0),
        (Mode.PASOKON_P7, 90.0),
    ],
)
def test_recognises_mode_mid_transmission(mode: Mode, offset: float) -> None:
    """12 s from the middle of an image at 0 dB SNR (2500 Hz), mistuned:
    the right mode, its line grid to within a millisecond, and the
    tuning offset. Scottie DX's period is 7 × Robot 36's; neither may be
    read as the other."""
    audio, syncs = _signal(mode)
    start = int(syncs[0] + 10 * FS)
    noisy = _degrade(audio, 0.0, offset)[start : start + 12 * FS]
    lock = detect_line_sync(sstv_bandpass(noisy, FS), FS)
    assert lock is not None
    assert lock.mode == mode
    rel = np.array(syncs) - start
    assert np.min(np.abs(rel - lock.first_sync)) < 0.001 * FS
    assert lock.period == pytest.approx(MODE_TABLE[mode].line_time_ms / 1000 * FS, rel=0.003)
    assert lock.offset_hz == pytest.approx(offset, abs=12.0)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_first_line_is_where_the_transmission_starts(seed: int) -> None:
    """Audio before the image is not decoded as image lines: the first
    line found is the image's first, not several extrapolated back into
    the noise ahead of it. A lucky noise peak may add one line on top;
    the image must never start late."""
    audio, syncs = _signal(Mode.MARTIN_M1)
    lead = 3 * FS
    padded = np.concatenate([np.zeros(lead), audio])
    # Drop the VIS header: noise, then image from line 0.
    body = int(syncs[0]) - 200
    noisy = _degrade(np.concatenate([np.zeros(lead), padded[lead + body :]]), 10.0, 0.0, seed)
    lock = detect_line_sync(sstv_bandpass(noisy[: 12 * FS], FS), FS)
    assert lock is not None and lock.mode == Mode.MARTIN_M1
    lines_early = (lead + 200 - lock.first_sync) / lock.period
    assert round(lines_early) in (0, 1)
    assert abs(lines_early - round(lines_early)) < 0.001 * FS / lock.period


def test_robot36_starts_on_an_even_line() -> None:
    """Robot 36 lines alternate Cr and Cb; the separator tone picks the
    even ones, so a mid-image start does not swap the chroma."""
    audio, syncs = _signal(Mode.ROBOT_36)
    period = syncs[1] - syncs[0]
    for skip in (40, 41):  # start the buffer just before an even, then odd line
        start = int(syncs[skip] - 0.3 * period)
        noisy = _degrade(audio, 5.0, 0.0)[start : start + 12 * FS]
        lock = detect_line_sync(sstv_bandpass(noisy, FS), FS)
        assert lock is not None and lock.mode == Mode.ROBOT_36
        line = round((lock.first_sync + start - syncs[0]) / period)
        assert line % 2 == 0


def test_measures_the_sync_tone_at_8_khz() -> None:
    """At 8 kHz a Martin M2 sync is only 39 samples; the tone is still
    measured, so the offset is refined off the 60 Hz trial grid."""
    fs = 8000
    spec = MODE_TABLE[Mode.MARTIN_M2]
    audio = encode(_blocks(spec.width, spec.height), Mode.MARTIN_M2, sample_rate=fs)
    x = audio.astype(np.float64) / 32768.0
    n = np.arange(x.size)
    x = np.real(hilbert(x) * np.exp(2j * np.pi * 25.0 * n / fs))
    var = float(np.mean(x**2)) / 10.0 * (fs / 2) / 2500
    x = x + np.random.default_rng(1).normal(0.0, np.sqrt(var), x.size)
    clip = x[5 * fs : 17 * fs]
    lock = detect_line_sync(sstv_bandpass(clip, fs), fs)
    assert lock is not None and lock.mode == Mode.MARTIN_M2
    assert lock.offset_hz == pytest.approx(25.0, abs=12.0)
    assert np.isfinite(lock.snr_db)


def test_noise_is_not_a_mode() -> None:
    rng = np.random.default_rng(7)
    for _ in range(4):
        noise = sstv_bandpass(rng.normal(0.0, 0.1, 12 * FS), FS)
        assert detect_line_sync(noise, FS) is None


def test_waits_until_every_mode_can_compete() -> None:
    """Below nine lines of the slowest mode (Scottie DX, 9.5 s) there is
    no lock, even on a clean signal: the slow modes could not be folded
    yet, and a faster mode that half-fits their image would win."""
    audio, syncs = _signal(Mode.ROBOT_36)
    start = int(syncs[10])
    for seconds in (1, 6, 9):
        clip = audio[start : start + seconds * FS]
        assert detect_line_sync(sstv_bandpass(clip, FS), FS) is None
    clip = audio[start : start + 10 * FS]
    lock = detect_line_sync(sstv_bandpass(clip, FS), FS)
    assert lock is not None and lock.mode == Mode.ROBOT_36


def test_degenerate_input() -> None:
    assert detect_line_sync(np.array([]), FS) is None
    assert detect_line_sync(np.zeros((2, 10)), FS) is None


def test_few_line_folds_need_a_higher_bar() -> None:
    """A fold over few lines (Scottie DX fits 9–11 in the window) peaks
    far higher on noise, so it must clear a higher bar; long folds keep
    the base one."""
    from open_sstv.core.sync_detect import MIN_FOLD_Z, _min_fold_z

    assert _min_fold_z(11) == _min_fold_z(15) == 12.5
    assert _min_fold_z(16) == _min_fold_z(30) == 10.0
    assert _min_fold_z(31) == _min_fold_z(80) == MIN_FOLD_Z


@pytest.mark.parametrize("mode", [Mode.SCOTTIE_DX, Mode.PASOKON_P7])
@pytest.mark.parametrize("seed", [1, 3])
def test_few_line_modes_still_lock_at_minus_3_db(mode: Mode, seed: int) -> None:
    """The higher bar still passes the slow modes at −3 dB SNR (these
    seeds are the weakest folds of the ones tried, z 12.6–12.8)."""
    audio, syncs = _signal(mode)
    start = int(syncs[0] + 10 * FS)
    noisy = _degrade(audio, -3.0, 20.0, seed)[start : start + 12 * FS]
    lock = detect_line_sync(sstv_bandpass(noisy, FS), FS)
    assert lock is not None and lock.mode == mode and lock.lines <= 15
