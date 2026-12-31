# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for ``open_sstv.core.vis.detect_vis``.

Two test layers:

* **Synthetic** — directly fabricate a VIS-header buffer with NumPy. Lets
  us cover edge cases (parity mismatch, missing stop bit, leading silence,
  noisy header) without spending time inside PySSTV.
* **Integration** — encode a real image with PySSTV in each of our v1
  modes and assert ``detect_vis`` recovers the right code from the WAV.
  This is the gold standard: if the synthetic tests pass but the
  integration tests fail, our model of the VIS frequency / timing /
  endianness is wrong.
"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from open_sstv.core.encoder import encode
from open_sstv.core.modes import MODE_TABLE, Mode
from open_sstv.core.vis import (
    VIS_BIT0_HZ,
    VIS_BIT1_HZ,
    VIS_BIT_DURATION_S,
    VIS_BREAK_DURATION_S,
    VIS_LEADER_DURATION_S,
    VIS_LEADER_HZ,
    VIS_SYNC_HZ,
    detect_vis,
    detect_vis_afc,
)

# === helpers ===


def _phase_continuous(segments: list[tuple[float, float]], fs: int) -> np.ndarray:
    """Synthesize a phase-continuous concatenation of (freq_hz, duration_s) segments.

    Phase continuity is what makes a real FM signal look smooth to a Hilbert-
    based demodulator; if we just stitched independent sinusoids the
    instantaneous-frequency track would have nasty discontinuities at the
    boundaries that the smoother can't hide.
    """
    out: list[np.ndarray] = []
    phase = 0.0
    for freq, dur in segments:
        n = int(round(dur * fs))
        if n == 0:
            continue
        t = np.arange(n) / fs
        out.append(np.sin(2 * np.pi * freq * t + phase))
        phase = (phase + 2 * np.pi * freq * (n / fs)) % (2 * np.pi)
    return np.concatenate(out).astype(np.float64)


def _synthesize_vis(vis_code: int, fs: int = 48_000) -> np.ndarray:
    """Build a VIS-header-only audio buffer for the given code.

    Mirrors PySSTV's ``gen_freq_bits`` exactly: 300 ms leader, 10 ms break,
    300 ms leader, 30 ms start bit, 7 LSB-first data bits, even-parity bit,
    30 ms stop bit. No image data follows.
    """
    segments: list[tuple[float, float]] = [
        (VIS_LEADER_HZ, VIS_LEADER_DURATION_S),
        (VIS_SYNC_HZ, VIS_BREAK_DURATION_S),
        (VIS_LEADER_HZ, VIS_LEADER_DURATION_S),
        (VIS_SYNC_HZ, VIS_BIT_DURATION_S),  # start bit
    ]
    code = vis_code
    num_ones = 0
    for _ in range(7):
        bit = code & 1
        code >>= 1
        num_ones += bit
        segments.append(
            (VIS_BIT1_HZ if bit == 1 else VIS_BIT0_HZ, VIS_BIT_DURATION_S)
        )
    parity_freq = VIS_BIT1_HZ if num_ones % 2 == 1 else VIS_BIT0_HZ
    segments.append((parity_freq, VIS_BIT_DURATION_S))
    segments.append((VIS_SYNC_HZ, VIS_BIT_DURATION_S))  # stop bit
    return _phase_continuous(segments, fs)


# === synthetic tests ===


@pytest.mark.parametrize(
    "vis_code",
    [
        0x08,  # Robot 36
        0x2C,  # Martin M1
        0x3C,  # Scottie S1
        0x00,  # all zeros (parity = 0)
        0x7F,  # all ones (parity = 1)
        0x55,  # alternating
    ],
)
def test_detect_vis_synthetic_round_trip(vis_code: int) -> None:
    audio = _synthesize_vis(vis_code)
    result = detect_vis(audio, 48_000)
    assert result is not None
    code, end_idx = result
    assert code == vis_code
    # The end index should be within the buffer.
    assert 0 < end_idx <= len(audio)


def test_detect_vis_returns_none_for_silence() -> None:
    silence = np.zeros(48_000, dtype=np.float64)  # 1 second of nothing
    assert detect_vis(silence, 48_000) is None


def test_detect_vis_returns_none_for_noise() -> None:
    rng = np.random.default_rng(seed=42)
    noise = rng.standard_normal(48_000).astype(np.float64) * 0.1
    assert detect_vis(noise, 48_000) is None


def test_detect_vis_returns_none_for_empty_buffer() -> None:
    assert detect_vis(np.array([], dtype=np.float64), 48_000) is None


def test_detect_vis_returns_none_for_2d_input() -> None:
    assert detect_vis(np.zeros((10, 2), dtype=np.float64), 48_000) is None


def test_detect_vis_tolerates_leading_silence() -> None:
    """A real RX feed has audio long before the VIS header — make sure
    leading silence doesn't break detection."""
    audio = np.concatenate(
        [np.zeros(int(0.5 * 48_000), dtype=np.float64), _synthesize_vis(0x2C)]
    )
    result = detect_vis(audio, 48_000)
    assert result is not None
    assert result[0] == 0x2C


def test_detect_vis_rejects_buffer_with_only_partial_vis() -> None:
    """If the buffer cuts off mid-VIS (no stop bit), we should fail
    cleanly rather than return a half-decoded code."""
    full = _synthesize_vis(0x2C)
    # Drop the last 100 ms (kills the stop bit and parity).
    truncated = full[: -int(0.1 * 48_000)]
    assert detect_vis(truncated, 48_000) is None


def test_detect_vis_returns_end_index_after_stop_bit() -> None:
    audio = _synthesize_vis(0x08)
    result = detect_vis(audio, 48_000)
    assert result is not None
    _, end_idx = result
    # The buffer is exactly the VIS header — end_idx should land at the
    # very end (within ~1 ms slop for boundary alignment).
    assert abs(end_idx - len(audio)) < int(0.001 * 48_000)


def test_detect_vis_rejects_corrupted_parity() -> None:
    """Flip the parity bit in a synthetic header — detection should fail."""
    # Build the segments manually so we can corrupt the parity.
    vis_code = 0x2C  # Martin M1, num_ones = 3 (odd) => parity should be 1100 Hz
    fs = 48_000
    segments: list[tuple[float, float]] = [
        (VIS_LEADER_HZ, VIS_LEADER_DURATION_S),
        (VIS_SYNC_HZ, VIS_BREAK_DURATION_S),
        (VIS_LEADER_HZ, VIS_LEADER_DURATION_S),
        (VIS_SYNC_HZ, VIS_BIT_DURATION_S),
    ]
    code = vis_code
    for _ in range(7):
        bit = code & 1
        code >>= 1
        segments.append(
            (VIS_BIT1_HZ if bit == 1 else VIS_BIT0_HZ, VIS_BIT_DURATION_S)
        )
    # CORRUPTED parity: send 1300 Hz where it should be 1100 Hz.
    segments.append((VIS_BIT0_HZ, VIS_BIT_DURATION_S))
    segments.append((VIS_SYNC_HZ, VIS_BIT_DURATION_S))
    audio = _phase_continuous(segments, fs)
    assert detect_vis(audio, fs) is None


def test_detect_vis_44_1khz_sample_rate() -> None:
    """Same logic should work at the other common audio rate."""
    audio = _synthesize_vis(0x08, fs=44_100)
    result = detect_vis(audio, 44_100)
    assert result is not None
    assert result[0] == 0x08


# === integration tests against real PySSTV-encoded WAVs ===


@pytest.fixture(scope="module")
def gradient_image() -> Image.Image:
    # A simple horizontal gradient — content doesn't matter for VIS detection,
    # we just need a real image to feed to PySSTV.
    img = Image.new("RGB", (320, 256), color=(0, 0, 0))
    pixels = img.load()
    assert pixels is not None
    for x in range(320):
        for y in range(256):
            pixels[x, y] = (x * 255 // 319, y * 255 // 255, 128)
    return img


@pytest.mark.parametrize(
    "mode",
    [Mode.ROBOT_36, Mode.MARTIN_M1, Mode.SCOTTIE_S1],
)
def test_detect_vis_against_real_pysstv_encoder(
    mode: Mode, gradient_image: Image.Image
) -> None:
    """Encode an image with the actual PySSTV encoder and decode the VIS.

    This is the integration test the v1 plan calls out: if our model of
    the VIS frequencies, timings, or bit ordering is wrong, this is the
    test that catches it.
    """
    samples_int16 = encode(gradient_image, mode, sample_rate=48_000)
    # Convert to float64 in [-1, 1] for the detector. We deliberately do
    # this conversion in-line rather than via dsp_utils.to_mono_float32
    # so the test exercises detect_vis's amplitude-invariance directly.
    samples = samples_int16.astype(np.float64) / 32768.0

    result = detect_vis(samples, 48_000)
    assert result is not None, f"VIS not detected in real {mode.value} encoding"
    code, end_idx = result
    assert code == MODE_TABLE[mode].vis_code
    # The end index should be in the leader-plus-VIS region, well before
    # the bulk of the image data.
    leader_plus_vis_samples = int((0.6 + 0.3) * 48_000)
    assert end_idx < leader_plus_vis_samples + int(0.05 * 48_000)



def _header_without_leader(vis_code: int, lead_s: float, fs: int = 48_000) -> np.ndarray:
    """Start bit + data + parity + stop, preceded by ``lead_s`` of leader."""
    full = _synthesize_vis(vis_code, fs)
    skip = int(round((2 * VIS_LEADER_DURATION_S + VIS_BREAK_DURATION_S - lead_s) * fs))
    return full[skip:]


@pytest.mark.parametrize("lead_s", [0.0, 0.003, 0.050])
def test_detect_vis_rejects_header_without_room_for_leader(lead_s: float) -> None:
    """v0.6.14 audit (VIS low): a start bit within the first few ms of the
    buffer used to skip the leader check entirely (and a short window was
    judged on a few ms of audio), so noise at the head of a freshly
    trimmed IDLE buffer could pass as a VIS. No room for the 200 ms
    leader window must now count as a failed leader check."""
    assert detect_vis(_header_without_leader(0x3C, lead_s), 48_000) is None


def test_detect_vis_accepts_header_with_only_second_leader_half() -> None:
    """The check window is 200 ms of the 300 ms second leader half, so a
    recording that clipped the first half still decodes."""
    audio = _header_without_leader(0x3C, VIS_LEADER_DURATION_S)
    result = detect_vis(audio, 48_000)
    assert result is not None and result[0] == 0x3C


# === AFC (detect_vis_afc) ===


def _mistuned(audio: np.ndarray, offset_hz: float, fs: int = 48_000) -> np.ndarray:
    """Single-sideband frequency shift: every tone moves by ``offset_hz``."""
    from scipy.signal import hilbert  # noqa: PLC0415

    n = np.arange(audio.size)
    return np.real(hilbert(audio) * np.exp(2j * np.pi * offset_hz * n / fs))


def _bandpassed(audio: np.ndarray, fs: int = 48_000) -> np.ndarray:
    from open_sstv.core.dsp_utils import sstv_bandpass  # noqa: PLC0415

    return sstv_bandpass(audio, fs)


def test_detect_vis_afc_on_frequency_matches_detect_vis() -> None:
    """On frequency, AFC reports zero offset and the same code/end as the
    plain detector — so on-tune decodes are unchanged by AFC."""
    audio = _bandpassed(np.concatenate([_synthesize_vis(0x2C), np.zeros(4800)]))
    plain = detect_vis(audio, 48_000)
    afc = detect_vis_afc(audio, 48_000)
    assert plain is not None and afc is not None
    assert (afc.code, afc.end, afc.offset_hz) == (plain[0], plain[1], 0.0)


@pytest.mark.parametrize("offset", [-165.0, -90.0, 45.0, 120.0, 170.0])
def test_detect_vis_afc_recovers_mistuned_header(offset: float) -> None:
    """The fixed 1100–1300 Hz bands lose the header somewhere past ±90 Hz
    of SSB mistuning; AFC decodes it and measures the offset to within
    1 Hz."""
    audio = _bandpassed(
        _mistuned(np.concatenate([_synthesize_vis(0x2C), np.zeros(4800)]), offset)
    )
    if abs(offset) >= 120:
        assert detect_vis(audio, 48_000) is None
    got = detect_vis_afc(audio, 48_000)
    assert got is not None
    assert got.code == 0x2C
    assert got.offset_hz == pytest.approx(offset, abs=1.0)


def test_detect_vis_afc_offset_is_unbiased_in_noise() -> None:
    """The leader measurement must not drift toward the centre of the
    bandpassed noise (a wideband phase estimator was ~35 Hz off at 3 dB)."""
    clean = np.concatenate([_synthesize_vis(0x2C), np.zeros(4800)])
    rng = np.random.default_rng(11)
    # 3 dB SNR in a 2500 Hz bandwidth.
    var = float(np.mean(clean**2)) / 10 ** 0.3 * 24_000 / 2500
    noisy = _mistuned(clean, 100.0) + rng.normal(0, np.sqrt(var), clean.size)
    got = detect_vis_afc(_bandpassed(noisy), 48_000)
    assert got is not None and got.code == 0x2C
    assert got.offset_hz == pytest.approx(100.0, abs=3.0)


def test_detect_vis_afc_returns_none_for_noise() -> None:
    rng = np.random.default_rng(5)
    for _ in range(5):
        noise = rng.normal(0, 0.1, 3 * 48_000)
        assert detect_vis_afc(_bandpassed(noise), 48_000) is None


@pytest.mark.parametrize(("snr_db", "offset"), [(0.0, 0.0), (10.0, 100.0), (25.0, -60.0)])
def test_detect_vis_afc_measures_leader_snr(snr_db: float, offset: float) -> None:
    """The header reports its SNR (2500 Hz bandwidth) to within ~1.5 dB,
    mistuned or not; the decoders size the pixel demodulator from it."""
    clean = np.concatenate([_synthesize_vis(0x2C), np.zeros(4800)])
    var = 0.5 / 10 ** (snr_db / 10) * 24_000 / 2500  # unit-amplitude tones
    rng = np.random.default_rng(21)
    noisy = _mistuned(clean, offset) + rng.normal(0, np.sqrt(var), clean.size)
    got = detect_vis_afc(_bandpassed(noisy), 48_000)
    assert got is not None and got.code == 0x2C
    assert got.snr_db == pytest.approx(snr_db, abs=1.5)


def test_detect_vis_afc_clean_header_reads_high_snr() -> None:
    audio = _bandpassed(np.concatenate([_synthesize_vis(0x2C), np.zeros(4800)]))
    got = detect_vis_afc(audio, 48_000)
    assert got is not None and got.snr_db > 40.0


# === Matched header search (weak signals) ===


@pytest.mark.parametrize(
    ("snr_db", "offset", "seed"),
    [(-3.0, 0.0, 1), (-6.0, 0.0, 2), (-6.0, 120.0, 3), (-6.0, -100.0, 4)],
)
def test_detect_vis_afc_decodes_headers_below_zero_db(
    snr_db: float, offset: float, seed: int
) -> None:
    """The frequency-run detector loses the header below ~0 dB (2500 Hz);
    the matched search, which scores tone energies against the whole
    header, still decodes it at −6 dB, mistuned or not."""
    clean = np.concatenate([np.zeros(24_000), _synthesize_vis(0x2C), np.zeros(24_000)])
    var = 0.5 / 10 ** (snr_db / 10) * 24_000 / 2500  # unit-amplitude tones
    rng = np.random.default_rng(seed)
    noisy = _mistuned(clean, offset) + rng.normal(0, np.sqrt(var), clean.size)
    got = detect_vis_afc(_bandpassed(noisy), 48_000)
    assert got is not None
    assert got.code == 0x2C
    assert got.offset_hz == pytest.approx(offset, abs=5.0)
    vis_end = 24_000 + _synthesize_vis(0x2C).size
    assert abs(got.end - vis_end) < 0.002 * 48_000


def test_detect_vis_afc_ignores_image_content() -> None:
    """Flat areas of an image are steady tones that pass the leader gate;
    the header template (start, stop and FSK bits) must reject them.
    Sliding 3 s windows over a PD 120 image, whose flat test content
    once produced spurious VIS hits, must find no header."""
    spec = MODE_TABLE[Mode.PD_120]
    rng = np.random.default_rng(9)
    blocks = rng.integers(0, 256, size=(spec.height // 31, spec.width // 32, 3))
    img = Image.fromarray(blocks.astype(np.uint8)).resize((spec.width, spec.height))
    audio = encode(img, Mode.PD_120, sample_rate=48_000).astype(np.float64) / 32768.0
    body = _bandpassed(audio[int(0.95 * 48_000) :])
    for start in range(0, body.size - 3 * 48_000, 48_000):
        assert detect_vis_afc(body[start : start + 3 * 48_000], 48_000) is None


def _wobbly_leader_header(vis_code: int, fs: int = 48_000) -> np.ndarray:
    """A header whose leader wanders ±90 Hz at 7 Hz: it passes the run
    detector's leader check but not the AFC leader-purity check."""
    clean = _synthesize_vis(vis_code, fs)
    n_lead = int(round((2 * VIS_LEADER_DURATION_S + VIS_BREAK_DURATION_S) * fs))
    t = np.arange(n_lead) / fs
    leader = np.sin(np.cumsum(2 * np.pi * (VIS_LEADER_HZ + 90 * np.sin(2 * np.pi * 7 * t)) / fs))
    return np.concatenate([leader, clean[n_lead:]])


@pytest.mark.parametrize("gap_s", [0.0, 0.3])
def test_detect_vis_afc_run_search_continues_past_rejected_header(
    gap_s: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A header the AFC checks reject must not hide a real one later in
    the buffer from the run detector (it used to stop at its first hit
    per trial, leaving only the matched search to find the real one)."""
    import open_sstv.core.vis as vis  # noqa: PLC0415

    fs = 48_000
    lead = np.concatenate([np.zeros(4800), _wobbly_leader_header(0x3C), np.zeros(int(gap_s * fs))])
    audio = _bandpassed(np.concatenate([lead, _synthesize_vis(0x2C), np.zeros(9600)]))
    assert detect_vis(audio, fs) is not None  # the wobbly header passes the runs
    monkeypatch.setattr(vis, "_matched_scan", lambda *_: None)
    got = detect_vis_afc(audio, fs)
    assert got is not None and got.code == 0x2C
    assert abs(got.end - (lead.size + _synthesize_vis(0x2C).size)) < 0.001 * fs


@pytest.mark.parametrize(("snr_db", "seed"), [(None, 0), (-6.0, 3)])
def test_detect_vis_afc_result_does_not_depend_on_buffer_cut(
    snr_db: float | None, seed: int
) -> None:
    """The live decoder runs the search on every feed, so the first
    buffer that holds the header must not get a different (or truncated)
    answer from a longer one. A header is reported only once half a bit
    of audio follows it, by the run detector and the matched search
    alike."""
    fs = 48_000
    header = _synthesize_vis(0x2C)
    tail = 0.5 * np.sin(2 * np.pi * 1500.0 * np.arange(fs) / fs)
    audio = np.concatenate([np.zeros(24_000), header, tail])
    if snr_db is not None:
        var = 0.5 / 10 ** (snr_db / 10) * 24_000 / 2500
        audio = audio + np.random.default_rng(seed).normal(0, np.sqrt(var), audio.size)
    vis_end = 24_000 + header.size
    results = set()
    for cut in range(vis_end - int(0.04 * fs), vis_end + int(0.06 * fs), 96):
        got = detect_vis_afc(_bandpassed(audio[:cut]), fs)
        if got is not None:
            results.add((got.code, got.end, got.offset_hz))
    assert len(results) == 1
    code, end, _ = results.pop()
    assert code == 0x2C and abs(end - vis_end) < 0.002 * fs


def test_matched_scan_bounds_its_search_after_a_long_tone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long steady 1900 Hz stretch (tune-up carrier) merges with the
    leader into one candidate; the matched search must still find the
    header at its end without building running sums over all of it."""
    import open_sstv.core.vis as vis  # noqa: PLC0415

    fs = 48_000
    carrier = np.sin(2 * np.pi * VIS_LEADER_HZ * np.arange(20 * fs) / fs)
    header = _synthesize_vis(0x2C)
    audio = _bandpassed(np.concatenate([carrier, header, np.zeros(9600)]))
    sizes: list[int] = []
    real = vis._tone_fractions

    def spy(arr: np.ndarray, *args: object) -> object:
        sizes.append(arr.size)
        return real(arr, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(vis, "_tone_fractions", spy)
    got = vis._matched_scan(audio, fs)
    assert got is not None and got[0] == 0x2C
    assert abs(got[1] - (carrier.size + header.size)) < 0.002 * fs
    assert sizes and max(sizes) < 3 * fs
