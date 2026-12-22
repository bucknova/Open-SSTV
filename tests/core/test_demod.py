# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for ``open_sstv.core.demod``.

Drives the FM demodulation primitives with synthetic 1500 / 1900 / 2300 Hz
tones (the canonical SSTV black / mid / white frequencies). The tone tests
also act as the first integration check between ``analytic_signal``,
``instantaneous_frequency``, and ``sample_pixels`` — pass these and the
decoder pipeline has a working frequency front-end.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from open_sstv.core.demod import (
    DEMOD_BW_DEFAULT_HZ,
    SSTV_BLACK_HZ,
    SSTV_SYNC_HZ,
    SSTV_SYNC_REJECT_HZ,
    SSTV_WHITE_HZ,
    analytic_signal,
    baseband_frequency,
    demod_bandwidth_for_snr,
    instantaneous_frequency,
    sample_pixels,
)


def _tone(freq_hz: float, duration_s: float, fs: int) -> np.ndarray:
    """A unit-amplitude real sinusoid."""
    t = np.arange(int(duration_s * fs)) / fs
    return np.sin(2 * np.pi * freq_hz * t).astype(np.float64)


def _trim_edges(arr: np.ndarray, frac: float = 0.1) -> np.ndarray:
    """Drop the leading/trailing fraction where Hilbert has ringing."""
    n = int(len(arr) * frac)
    return arr[n:-n] if n > 0 else arr


# === analytic_signal ===


def test_analytic_signal_returns_complex_with_same_shape() -> None:
    x = _tone(1_900.0, 0.01, 48_000)
    z = analytic_signal(x)
    assert np.iscomplexobj(z)
    assert z.shape == x.shape


def test_analytic_signal_envelope_is_constant_for_pure_tone() -> None:
    """The magnitude of the analytic signal of a sine wave is its amplitude."""
    x = _tone(1_900.0, 0.05, 48_000)
    env = np.abs(analytic_signal(x))
    np.testing.assert_allclose(_trim_edges(env).mean(), 1.0, rtol=0.01)


def test_analytic_signal_rejects_2d_input() -> None:
    with pytest.raises(ValueError, match="1-D"):
        analytic_signal(np.zeros((10, 2)))


# === instantaneous_frequency ===


@pytest.mark.parametrize("freq_hz", [SSTV_BLACK_HZ, 1_900.0, SSTV_WHITE_HZ])
def test_instantaneous_frequency_recovers_constant_tone(freq_hz: float) -> None:
    fs = 48_000
    x = _tone(freq_hz, 0.05, fs)
    inst = instantaneous_frequency(x, fs)
    # Trim edges where Hilbert has artifacts.
    np.testing.assert_allclose(_trim_edges(inst).mean(), freq_hz, rtol=0.005)


def test_instantaneous_frequency_recovers_sync_tone() -> None:
    """The 1200 Hz horizontal sync tone — the most important detection target."""
    fs = 48_000
    x = _tone(SSTV_SYNC_HZ, 0.05, fs)
    inst = instantaneous_frequency(x, fs)
    np.testing.assert_allclose(_trim_edges(inst).mean(), SSTV_SYNC_HZ, rtol=0.005)


def test_instantaneous_frequency_output_length_matches_input() -> None:
    """We right-pad ``np.diff`` so the IF array indexes 1:1 with the audio."""
    fs = 48_000
    x = _tone(1_900.0, 0.01, fs)
    inst = instantaneous_frequency(x, fs)
    assert len(inst) == len(x)


def test_instantaneous_frequency_handles_short_buffer() -> None:
    """Don't crash on a one-sample buffer (a real edge case during draining)."""
    inst = instantaneous_frequency(np.array([0.5]), 48_000)
    assert len(inst) == 1


def test_instantaneous_frequency_rejects_non_positive_fs() -> None:
    with pytest.raises(ValueError, match="positive"):
        instantaneous_frequency(np.zeros(100), 0)


# === sample_pixels ===


def _sample_pixels_reference(
    inst: np.ndarray,
    start: float,
    span_samples: float,
    width: int,
    track_len: int,
    *,
    chroma: bool = False,
) -> np.ndarray:
    """The pre-v0.6.16 per-column loop, verbatim (v0.6.14 audit D-M3).

    ``sample_pixels`` is now vectorised; this frozen copy pins that the
    vectorised version is numerically identical, byte for byte.
    """
    neutral = 128 if chroma else 0
    out = np.full(width, neutral, dtype=np.uint8)
    if width <= 0 or span_samples <= 0:
        return out
    pixel_span = span_samples / width
    margin = pixel_span * 0.2
    span_range = SSTV_WHITE_HZ - SSTV_BLACK_HZ
    guard_pixels = max(2, width // 80) if chroma else 0
    for col in range(width - guard_pixels):
        lo = int(round(start + col * pixel_span + margin))
        hi = int(round(start + (col + 1) * pixel_span - margin))
        if hi <= lo:
            hi = lo + 1
        if lo < 0 or hi > track_len:
            continue
        chunk = inst[lo:hi]
        if chunk.size == 0:
            continue
        freq = float(np.median(chunk))
        if chroma and freq < SSTV_SYNC_REJECT_HZ:
            out[col] = neutral
            continue
        norm = (freq - SSTV_BLACK_HZ) / span_range
        if not math.isfinite(norm):
            out[col] = neutral
            continue
        norm = min(1.0, max(0.0, norm))
        out[col] = int(round(norm * 255.0))
    return out


@pytest.mark.parametrize("chroma", [False, True])
def test_sample_pixels_matches_reference_loop(chroma: bool) -> None:
    """Vectorised sampler == old scalar loop on noisy tracks, fractional
    starts / spans, buffer-edge overruns and NaN glitches."""
    rng = np.random.default_rng(1234)
    for trial in range(300):
        n = int(rng.integers(50, 6000))
        inst = rng.uniform(1000.0, 2600.0, n)
        if trial % 7 == 0:
            inst[rng.integers(0, n, 5)] = np.nan
        if trial % 11 == 0:
            inst[rng.integers(0, n, 5)] = np.inf
        width = int(rng.integers(1, 400))
        span = float(rng.uniform(0.5, 1.5)) * n * float(rng.uniform(0.2, 1.2))
        start = float(rng.uniform(-0.2 * n, 0.6 * n))
        # track_len sometimes exceeds the array (callers pass n; the
        # loop's slice truncation must be mirrored anyway).
        track_len = n + int(rng.integers(0, 3)) if trial % 5 == 0 else n
        got = sample_pixels(inst, start, span, width, track_len, chroma=chroma)
        want = _sample_pixels_reference(
            inst, start, span, width, track_len, chroma=chroma
        )
        np.testing.assert_array_equal(got, want, err_msg=f"trial {trial}")


def test_sample_pixels_maps_band_endpoints() -> None:
    inst = np.concatenate([
        np.full(100, SSTV_BLACK_HZ), np.full(100, SSTV_WHITE_HZ),
        np.full(100, 1000.0), np.full(100, 3000.0),
    ])
    out = sample_pixels(inst, 0.0, 400.0, 4, inst.size)
    assert out.tolist() == [0, 255, 0, 255]


def test_sample_pixels_chroma_rejects_sync_band_to_neutral() -> None:
    inst = np.concatenate([np.full(100, SSTV_SYNC_HZ), np.full(300, 1520.0)])
    # width 320 → 4 guard columns; use width 4 → guard 2, so only the
    # first two columns are sampled.
    out = sample_pixels(inst, 0.0, 400.0, 4, inst.size, chroma=True)
    assert out[0] == 128  # 1200 Hz sync leakage → neutral, not byte 0
    assert out[1] == 6  # genuine low chroma decodes as itself
    assert out[2:].tolist() == [128, 128]  # right-edge guard


def test_sample_pixels_out_of_range_windows_stay_neutral() -> None:
    inst = np.full(100, SSTV_WHITE_HZ)
    out = sample_pixels(inst, 50.0, 100.0, 4, inst.size)
    assert out.tolist() == [255, 255, 0, 0]


# === integration: pipeline end-to-end ===


def test_pipeline_white_tone_yields_white_luma() -> None:
    """Round-trip: a 2300 Hz tone → IF → sample_pixels should be ~255."""
    fs = 48_000
    x = _tone(SSTV_WHITE_HZ, 0.05, fs)
    inst = instantaneous_frequency(x, fs)
    body = _trim_edges(inst)
    luma = sample_pixels(body, 0.0, float(body.size), 32, body.size)
    assert luma.mean() > 250


def test_pipeline_black_tone_yields_black_luma() -> None:
    fs = 48_000
    x = _tone(SSTV_BLACK_HZ, 0.05, fs)
    inst = instantaneous_frequency(x, fs)
    body = _trim_edges(inst)
    luma = sample_pixels(body, 0.0, float(body.size), 32, body.size)
    assert luma.mean() < 5


def test_pipeline_step_change_recovers_both_levels() -> None:
    """Two concatenated tones (1500 → 2300 Hz) demod into two luma plateaus."""
    fs = 48_000
    half = _tone(SSTV_BLACK_HZ, 0.05, fs)
    other = _tone(SSTV_WHITE_HZ, 0.05, fs)
    x = np.concatenate([half, other])
    inst = instantaneous_frequency(x, fs)
    n = len(half)
    luma = sample_pixels(inst, 0.0, float(2 * n), 16, inst.size)
    # Look in the middle of each half, away from the discontinuity.
    assert luma[1:7].mean() < 10
    assert luma[9:15].mean() > 245


# === baseband_frequency (narrow pixel demodulator) ===


@pytest.mark.parametrize("bandwidth", [500.0, 950.0, 1400.0])
@pytest.mark.parametrize("freq_hz", [SSTV_BLACK_HZ, 1900.0, SSTV_WHITE_HZ])
def test_baseband_frequency_recovers_constant_tone(
    freq_hz: float, bandwidth: float
) -> None:
    fs = 48_000
    inst = baseband_frequency(_tone(freq_hz, 0.2, fs), fs, bandwidth_hz=bandwidth)
    assert inst.shape == (int(0.2 * fs),)
    assert np.median(_trim_edges(inst)) == pytest.approx(freq_hz, abs=1.0)


def test_baseband_frequency_removes_tuning_offset() -> None:
    """A tone received 120 Hz high reads on its nominal frequency once the
    AFC offset is passed in."""
    fs = 48_000
    inst = baseband_frequency(_tone(2100.0 + 120.0, 0.2, fs), fs, offset_hz=120.0)
    assert np.median(_trim_edges(inst)) == pytest.approx(2100.0, abs=1.0)


def test_baseband_frequency_is_quieter_than_hilbert_in_noise() -> None:
    """The point of the narrow filter: on a weak tone the frequency
    estimate scatters far less than the wideband Hilbert track's."""
    fs = 48_000
    tone = _tone(1900.0, 0.5, fs)
    # 3 dB SNR in a 2500 Hz bandwidth.
    var = 0.5 / 10**0.3 * (fs / 2) / 2500
    noisy = tone + np.random.default_rng(3).normal(0, math.sqrt(var), tone.size)
    from open_sstv.core.dsp_utils import sstv_bandpass  # noqa: PLC0415

    wide = _trim_edges(instantaneous_frequency(sstv_bandpass(noisy, fs), fs))
    narrow = _trim_edges(baseband_frequency(noisy, fs, bandwidth_hz=500.0))
    mad = lambda x: float(np.median(np.abs(x - 1900.0)))  # noqa: E731
    assert mad(narrow) < 0.7 * mad(wide)  # ~0.5 measured


def test_baseband_frequency_handles_short_buffers() -> None:
    assert baseband_frequency(np.zeros(0), 48_000).shape == (0,)
    assert baseband_frequency(np.zeros(1), 48_000).shape == (1,)
    assert baseband_frequency(_tone(1900.0, 0.001, 48_000), 48_000).shape == (48,)


@pytest.mark.parametrize("bandwidth", [0.0, -5.0, 24_000.0])
def test_baseband_frequency_rejects_bad_bandwidth(bandwidth: float) -> None:
    with pytest.raises(ValueError):
        baseband_frequency(np.zeros(100), 48_000, bandwidth_hz=bandwidth)


def test_demod_bandwidth_for_snr_widens_with_snr() -> None:
    widths = [demod_bandwidth_for_snr(s) for s in (-10, 0, 8, 14, 20, 30, 35, 60)]
    assert widths == sorted(widths)
    assert widths[0] == widths[1] == widths[2] == 500.0
    assert widths[-1] == widths[-2] == 1400.0


@pytest.mark.parametrize("snr", [None, float("nan")])
def test_demod_bandwidth_for_snr_defaults_when_unmeasured(snr: float | None) -> None:
    assert demod_bandwidth_for_snr(snr) == DEMOD_BW_DEFAULT_HZ


def test_demod_bandwidth_keeps_old_sharpness() -> None:
    """With a mode known and a usable signal, the cutoff never drops below
    the old demodulator's sharpness for the mode's pixel time (fast
    pixels need more); above that floor the general table applies. On
    very weak signals the floor ramps out and the narrow filter stays."""
    from open_sstv.core.modes import MODE_TABLE, Mode

    def bw(mode: Mode, snr: float | None) -> float:
        return demod_bandwidth_for_snr(snr, MODE_TABLE[mode])

    floors = [bw(m, 8.0) for m in (Mode.MARTIN_M2, Mode.MARTIN_M1, Mode.SCOTTIE_DX)]
    assert floors == sorted(floors, reverse=True)
    assert 740.0 <= floors[0] <= 780.0 and floors[-1] < 600.0
    for m in (Mode.ROBOT_36, Mode.PD_120, Mode.PD_290):
        assert 740.0 <= bw(m, 11.0) <= 780.0
    assert bw(Mode.MARTIN_M2, 11.0) > demod_bandwidth_for_snr(11.0)
    for m in (Mode.MARTIN_M2, Mode.ROBOT_36):
        assert bw(m, 0.0) == bw(m, 3.0) == demod_bandwidth_for_snr(0.0)
        assert demod_bandwidth_for_snr(0.0) < bw(m, 5.0) < bw(m, 8.0)
    assert bw(Mode.MARTIN_M2, None) >= DEMOD_BW_DEFAULT_HZ
    for m in (Mode.MARTIN_M2, Mode.ROBOT_36, Mode.PD_120):
        for snr in (20.0, 30.0):
            assert bw(m, snr) == demod_bandwidth_for_snr(snr)


@pytest.mark.parametrize("mode_name", ["martin_m2", "scottie_s1", "robot_36", "pd_120"])
def test_demod_bandwidth_as_sharp_as_hilbert(mode_name: str) -> None:
    """On a clean card of sharp vertical bars, the cutoff chosen from 8 dB
    SNR up blurs no more than the old bandpass + Hilbert demodulator:
    sharp and grainy keeps callsigns and text readable."""
    from PIL import Image, ImageDraw

    from open_sstv.core import decoder as dec
    from open_sstv.core.dsp_utils import sstv_bandpass
    from open_sstv.core.encoder import encode
    from open_sstv.core.modes import MODE_TABLE, Mode
    from open_sstv.core.sync import first_sync_offset_samples

    fs = 48_000
    mode = Mode(mode_name)
    spec = MODE_TABLE[mode]
    img = Image.new("RGB", (spec.width, spec.display_height), "black")
    draw = ImageDraw.Draw(img)
    for x in range(0, spec.width, 8):
        draw.rectangle([x, 0, x + 3, spec.display_height], fill=(255, 220, 0))
    audio = encode(img, mode, sample_rate=fs).astype(np.float64) / 32768.0
    first = 0.910 * fs + first_sync_offset_samples(spec, fs)
    period = spec.line_time_ms / 1000.0 * fs
    grid = [int(round(first + k * period)) for k in range(spec.height)]
    ref = np.asarray(img, dtype=np.float64)

    def mse(inst: np.ndarray) -> float:
        out = np.asarray(dec._PIXEL_DECODERS[mode](inst, fs, spec, grid))
        return float(np.mean((out.astype(np.float64) - ref[: out.shape[0]]) ** 2))

    hilbert = mse(instantaneous_frequency(sstv_bandpass(audio, fs), fs))
    for snr in (8.0, 12.0):
        chosen = mse(baseband_frequency(audio, fs, bandwidth_hz=demod_bandwidth_for_snr(snr, spec)))
        assert 10 * math.log10(hilbert / chosen) > -0.3


@pytest.mark.parametrize("mode_name", ["martin_m1", "scottie_s2", "robot_36", "pd_120"])
def test_demod_bandwidth_keeps_soft_images_clean(mode_name: str) -> None:
    """A smooth picture has no edges to gain from a wide cutoff, only noise
    to lose. At 20 dB SNR the chosen one stays near the old demodulator;
    a table tuned on sharp graphics alone lost 1 to 2 dB here."""
    from PIL import Image

    from open_sstv.core import decoder as dec
    from open_sstv.core.dsp_utils import sstv_bandpass
    from open_sstv.core.encoder import encode
    from open_sstv.core.modes import MODE_TABLE, Mode
    from open_sstv.core.sync import first_sync_offset_samples

    fs = 48_000
    snr = 20.0
    mode = Mode(mode_name)
    spec = MODE_TABLE[mode]
    h, w = spec.display_height, spec.width
    y, x = np.mgrid[0:h, 0:w]
    ref = np.stack([x / w, y / h, (x / w + 1 - y / h) / 2], axis=-1) * 200 + 28
    img = Image.fromarray(ref.round().astype(np.uint8))
    audio = encode(img, mode, sample_rate=fs).astype(np.float64) / 32768.0
    var = float(np.mean(audio**2)) / 10 ** (snr / 10) * (fs / 2) / 2500
    noisy = audio + np.random.default_rng(3).normal(0.0, np.sqrt(var), audio.size)
    first = 0.910 * fs + first_sync_offset_samples(spec, fs)
    period = spec.line_time_ms / 1000.0 * fs
    grid = [int(round(first + k * period)) for k in range(spec.height)]

    def mse(inst: np.ndarray) -> float:
        out = np.asarray(dec._PIXEL_DECODERS[mode](inst, fs, spec, grid).convert("RGB"))
        return float(np.mean((out.astype(np.float64) - ref) ** 2))

    hilbert = mse(instantaneous_frequency(sstv_bandpass(noisy, fs), fs))
    chosen = mse(baseband_frequency(noisy, fs, bandwidth_hz=demod_bandwidth_for_snr(snr, spec)))
    assert 10 * math.log10(hilbert / chosen) > -0.6
