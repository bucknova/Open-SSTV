# SPDX-License-Identifier: GPL-3.0-or-later
"""Round-trip and unit tests for ``open_sstv.core.decoder``.

The marquee test here is the v1-plan acceptance bound for Robot 36:
encode→decode a 320×240 fixture, assert per-pixel mean absolute luma
error < 5% of the 0..255 range. If this test passes, the entire RX
DSP front-end (dsp_utils → demod → vis → sync → decoder) is wired up
correctly end-to-end and the project has its first proof-of-life
receiver.

Other tests cover the streaming ``Decoder`` wrapper and the
"return None" failure paths so a refactor can't silently start raising.
"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from open_sstv.core.decoder import (
    DecodedImage,
    Decoder,
    ImageComplete,
    ImageInterrupted,
    ImageProgress,
    ImageStarted,
    decode_wav,
)
from open_sstv.core.encoder import encode
from open_sstv.core.modes import MODE_TABLE, Mode

# === helpers ===


def _resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Polyphase resample — test tooling for simulating TX/RX clock drift."""
    from math import gcd  # noqa: PLC0415

    from scipy.signal import resample_poly  # noqa: PLC0415

    g = gcd(src_rate, dst_rate)
    return resample_poly(samples, dst_rate // g, src_rate // g)


def _to_float(samples_int16: np.ndarray) -> np.ndarray:
    """Convert PySSTV's int16 samples to the [-1, 1] float64 buffer the
    decoder expects."""
    return samples_int16.astype(np.float64) / 32768.0


def _make_gradient(width: int = 320, height: int = 240) -> Image.Image:
    """The same horizontal/vertical RGB gradient used in test_vis /
    test_sync. Smooth-but-distinctive content makes per-pixel error
    measurement meaningful: a flat grey image would always pass.
    """
    img = Image.new("RGB", (width, height), color=(0, 0, 0))
    pixels = img.load()
    assert pixels is not None
    for x in range(width):
        for y in range(height):
            pixels[x, y] = (
                x * 255 // (width - 1),
                y * 255 // (height - 1),
                128,
            )
    return img


def _mean_abs_luma_error(decoded: Image.Image, original: Image.Image) -> float:
    """Per-pixel mean absolute luma error in 0..255 units.

    Both images are converted to greyscale before comparison so chroma
    artifacts (which we know are present in Robot 36's subsampled
    chroma) don't dominate the metric. The plan's 5% bound is a luma
    bound for the same reason.
    """
    a = np.asarray(decoded.convert("L"), dtype=np.int32)
    b = np.asarray(original.convert("L"), dtype=np.int32)
    if a.shape != b.shape:
        b = np.asarray(
            original.convert("L").resize(decoded.size, Image.Resampling.LANCZOS),
            dtype=np.int32,
        )
    return float(np.mean(np.abs(a - b)))


# === decode_wav: Robot 36 round-trip (the v1 acceptance test) ===


def test_decode_wav_robot36_round_trip_recovers_image() -> None:
    """End-to-end Robot 36: encode an image, decode it back, assert
    per-pixel mean absolute luma error < 5% of the 0..255 range.

    This is the milestone the v1 plan calls out as 'first end-to-end
    RX milestone'. If it passes, the entire DSP front end works.
    """
    fs = 48_000
    original = _make_gradient(320, 240)
    samples = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))

    result = decode_wav(samples, fs)
    assert result is not None, "Robot 36 round-trip returned None"
    assert isinstance(result, DecodedImage)
    assert result.mode == Mode.ROBOT_36
    assert result.vis_code == 0x08
    assert result.image.size == (320, 240)
    assert result.image.mode == "RGB"

    # < 5% of 255 ≈ 12.75 luma units. The plan calls this 'mean
    # absolute luma error < 5%'.
    err = _mean_abs_luma_error(result.image, original)
    assert err < 12.75, (
        f"Robot 36 round-trip per-pixel mean abs luma error {err:.2f} "
        f"exceeds the 5% (12.75) bound"
    )


def test_decode_wav_robot36_round_trip_at_44100() -> None:
    """Same round-trip at 44.1 kHz to catch any 48 kHz hardcoding."""
    fs = 44_100
    original = _make_gradient(320, 240)
    samples = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))

    result = decode_wav(samples, fs)
    assert result is not None
    assert result.mode == Mode.ROBOT_36
    err = _mean_abs_luma_error(result.image, original)
    assert err < 12.75


def test_decode_wav_robot36_solid_color_recovers_color() -> None:
    """A solid 50% grey image should round-trip to a solid 50% grey
    image (within a luma unit or two of quantization noise)."""
    fs = 48_000
    original = Image.new("RGB", (320, 240), color=(128, 128, 128))
    samples = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))

    result = decode_wav(samples, fs)
    assert result is not None
    luma = np.asarray(result.image.convert("L"))
    # Crop edges where filter ringing lives.
    body = luma[10:-10, 10:-10]
    assert abs(float(body.mean()) - 128.0) < 5.0
    assert float(body.std()) < 5.0


# === decode_wav: failure modes ===


def test_decode_wav_returns_none_for_silence() -> None:
    silence = np.zeros(48_000, dtype=np.float64)
    assert decode_wav(silence, 48_000) is None


def test_decode_wav_returns_none_for_empty_buffer() -> None:
    assert decode_wav(np.array([], dtype=np.float64), 48_000) is None


def test_decode_wav_returns_none_for_2d_input() -> None:
    assert decode_wav(np.zeros((10, 2), dtype=np.float64), 48_000) is None


def test_decode_wav_returns_none_for_truncated_image() -> None:
    """If the buffer ends mid-image we should return None rather than
    decoding garbage rows. We feed a Robot 36 audio buffer truncated
    to half its length."""
    fs = 48_000
    samples = _to_float(
        encode(_make_gradient(320, 240), Mode.ROBOT_36, sample_rate=fs)
    )
    truncated = samples[: samples.size // 2]
    assert decode_wav(truncated, fs) is None


def test_decode_wav_robot36_clock_drift_round_trip() -> None:
    """Simulate ~2000 ppm RX clock drift (47 900 Hz actual vs. 48 000 Hz
    claimed) by resampling a clean Robot 36 encoding to 47 900 Hz and
    handing it to ``decode_wav`` as if it were 48 000 Hz. The line
    tracker (``core/sync_tracker.py``) fits the real per-line period
    and should still produce an image within the plan's 5 % luma bound.

    Without slant correction the cumulative line drift over 240 lines
    is about 45 ms — roughly 15 % of a line period — which pushes the
    Y scans out of their nominal slots and produces a visible diagonal
    slant in the decoded image.
    """
    fs_claimed = 48_000
    fs_actual = 47_900  # ~2083 ppm slower
    original = _make_gradient(320, 240)
    clean = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs_claimed))

    # Resample to the "actual" (slower) rate, then lie to the decoder.
    drifted = _resample(clean, fs_claimed, fs_actual)
    result = decode_wav(drifted, fs_claimed)

    assert result is not None, "clock-drifted Robot 36 returned None"
    assert result.mode == Mode.ROBOT_36
    err = _mean_abs_luma_error(result.image, original)
    assert err < 12.75, (
        f"Slant-corrected Robot 36 at ~2000 ppm drift: luma error "
        f"{err:.2f} exceeds 5 % bound"
    )


def test_decode_wav_robot36_low_snr_still_decodes() -> None:
    """Additive white-noise robustness: Robot 36 must still decode at
    5 dB SNR. Without the bandpass prefilter in ``decode_wav`` the sync
    detector collapses around 12 dB SNR (measured empirically: 39 of
    240 expected sync candidates survive at 12 dB, 0 at 10 dB), so this
    test is the regression guard for that prefilter. No luma-error
    bound — at 5 dB the recovered image is noisy but recognizable, and
    asserting the 12.75 luma bound would bake in a stricter requirement
    than the plan calls for.
    """
    fs = 48_000
    original = _make_gradient(320, 240)
    clean = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))

    sig_pow = float(np.mean(clean**2))
    snr_db = 5.0
    noise_pow = sig_pow / (10.0 ** (snr_db / 10.0))
    rng = np.random.default_rng(42)
    noisy = clean + rng.normal(0.0, float(np.sqrt(noise_pow)), clean.size)

    result = decode_wav(noisy, fs)
    assert result is not None, "Robot 36 at 5 dB SNR returned None"
    assert result.mode == Mode.ROBOT_36
    assert result.image.size == (320, 240)


def test_decode_wav_martin_m1_round_trip_recovers_image() -> None:
    """Phase 2 step 14 adds the Martin M1 per-mode decoder. Assert the
    same 5 %-luma round-trip bound we use for Robot 36 — the DSP front
    end is shared so any regression there shows up here too."""
    fs = 48_000
    original = _make_gradient(320, 256)
    samples = _to_float(
        encode(original, Mode.MARTIN_M1, sample_rate=fs)
    )

    result = decode_wav(samples, fs)
    assert result is not None, "Martin M1 round-trip returned None"
    assert result.mode == Mode.MARTIN_M1
    assert result.vis_code == 0x2C

    error = _mean_abs_luma_error(result.image, original)
    assert error < 12.75, (
        f"Martin M1 round-trip luma error {error:.2f} exceeds 5 % bound"
    )


def test_decode_wav_scottie_s1_round_trip_recovers_image() -> None:
    """Scottie S1 has the mid-line sync quirk (sync sits between blue
    and red scans) — this is the per-mode decoder's acceptance test."""
    fs = 48_000
    original = _make_gradient(320, 256)
    samples = _to_float(
        encode(original, Mode.SCOTTIE_S1, sample_rate=fs)
    )

    result = decode_wav(samples, fs)
    assert result is not None, "Scottie S1 round-trip returned None"
    assert result.mode == Mode.SCOTTIE_S1
    assert result.vis_code == 0x3C

    error = _mean_abs_luma_error(result.image, original)
    assert error < 12.75, (
        f"Scottie S1 round-trip luma error {error:.2f} exceeds 5 % bound"
    )


# === Decoder streaming wrapper ===


def test_decoder_feed_chunked_buffer_yields_image_complete() -> None:
    """The streaming Decoder should produce ImageStarted + ImageComplete
    events once the buffered audio contains a full image, regardless of
    how it was chunked."""
    fs = 48_000
    samples = _to_float(
        encode(_make_gradient(320, 240), Mode.ROBOT_36, sample_rate=fs)
    )
    decoder = Decoder(fs)
    chunk = 4096
    events: list = []
    for start in range(0, samples.size, chunk):
        events.extend(decoder.feed(samples[start : start + chunk]))

    started = [e for e in events if isinstance(e, ImageStarted)]
    completed = [e for e in events if isinstance(e, ImageComplete)]
    assert len(started) == 1
    assert len(completed) == 1
    assert started[0].mode == Mode.ROBOT_36
    assert completed[0].image.size == (320, 240)


def test_decoder_does_not_emit_duplicate_images() -> None:
    """Re-feeding the same audio after a successful decode should not
    re-emit the image. The plan's pull model is one-image-then-reset."""
    fs = 48_000
    samples = _to_float(
        encode(_make_gradient(320, 240), Mode.ROBOT_36, sample_rate=fs)
    )
    decoder = Decoder(fs)
    first = decoder.feed(samples)
    second = decoder.feed(samples[:100])  # any extra feed call
    assert any(isinstance(e, ImageComplete) for e in first)
    assert not any(isinstance(e, ImageComplete) for e in second)


def test_decoder_reset_allows_new_image() -> None:
    """After ``reset()`` the next image-bearing feed should produce a
    fresh ImageComplete."""
    fs = 48_000
    samples = _to_float(
        encode(_make_gradient(320, 240), Mode.ROBOT_36, sample_rate=fs)
    )
    decoder = Decoder(fs)
    decoder.feed(samples)
    decoder.reset()
    events = decoder.feed(samples)
    assert any(isinstance(e, ImageComplete) for e in events)


def test_decoder_feed_silence_returns_no_events() -> None:
    decoder = Decoder(48_000)
    assert decoder.feed(np.zeros(48_000, dtype=np.float64)) == []


def test_decoder_rejects_2d_feed() -> None:
    decoder = Decoder(48_000)
    events = decoder.feed(np.zeros((10, 2), dtype=np.float64))
    assert len(events) == 1
    # Should be a DecodeError, but we keep this assertion structural.
    assert events[0].__class__.__name__ == "DecodeError"


def test_decoder_rejects_non_positive_sample_rate() -> None:
    with pytest.raises(ValueError, match="positive"):
        Decoder(0)
    with pytest.raises(ValueError, match="positive"):
        Decoder(-1)


# === cancel event tests ===


def test_set_cancel_event_accepted() -> None:
    """set_cancel_event() should accept a threading.Event without raising."""
    import threading

    decoder = Decoder(48_000)
    ev = threading.Event()
    decoder.set_cancel_event(ev)   # no exception
    decoder.set_cancel_event(None)  # detach is also valid


def test_cancel_event_not_set_does_not_abort() -> None:
    """A cancel event that is never set must not suppress decode output."""
    import threading

    fs = 48_000
    img = _make_gradient(320, 240)
    samples_int16 = encode(img, Mode.ROBOT_36, sample_rate=fs)
    samples = _to_float(samples_int16)

    ev = threading.Event()
    decoder = Decoder(fs)
    decoder.set_cancel_event(ev)

    all_events: list = []
    for chunk in np.array_split(samples, 20):
        all_events.extend(decoder.feed(chunk))

    types = [e.__class__.__name__ for e in all_events]
    assert "ImageStarted" in types, "Expected ImageStarted when cancel is clear"
    assert "ImageComplete" in types, "Expected ImageComplete when cancel is clear"


def test_cancel_during_decoding_returns_no_events() -> None:
    """Setting the cancel event during DECODING state must produce no
    ImageProgress or ImageComplete events from that flush."""
    import threading

    fs = 48_000
    img = _make_gradient(320, 240)
    samples_int16 = encode(img, Mode.ROBOT_36, sample_rate=fs)
    samples = _to_float(samples_int16)

    ev = threading.Event()
    decoder = Decoder(fs)
    decoder.set_cancel_event(ev)

    # Feed until VIS is detected (state → DECODING), collect ImageStarted.
    chunks = np.array_split(samples, 40)
    started = False
    for chunk in chunks:
        for event in decoder.feed(chunk):
            if event.__class__.__name__ == "ImageStarted":
                started = True
        if started:
            break

    assert started, "Need to reach DECODING state for this test"

    # Set the cancel event and feed one more chunk — must produce no events.
    ev.set()
    events_after_cancel = decoder.feed(chunks[-1] if len(chunks) > 1 else samples[:1000])
    assert events_after_cancel == [], (
        f"Expected no events after cancel, got {events_after_cancel}"
    )


def test_cancel_event_cleared_by_reset() -> None:
    """After reset() the cancel event is clear so future decodes proceed."""
    import threading

    decoder = Decoder(48_000)
    ev = threading.Event()
    decoder.set_cancel_event(ev)

    ev.set()
    assert decoder._is_cancelled()

    decoder.reset()
    # reset() on the Decoder just clears buffer state; the RxWorker's
    # reset() slot is responsible for clearing the threading.Event.
    # Simulate that here.
    ev.clear()
    assert not decoder._is_cancelled()


def test_is_cancelled_without_event() -> None:
    """_is_cancelled() must return False when no event is registered."""
    decoder = Decoder(48_000)
    assert not decoder._is_cancelled()


def test_detach_cancel_event() -> None:
    """After set_cancel_event(None) a set event no longer cancels decoding."""
    import threading

    decoder = Decoder(48_000)
    ev = threading.Event()
    decoder.set_cancel_event(ev)
    ev.set()
    assert decoder._is_cancelled()

    decoder.set_cancel_event(None)
    assert not decoder._is_cancelled()


# === Weak-signal line timing and AFC (core.sync_tracker / detect_vis_afc) ===


def _hf_noise(x: np.ndarray, snr_db: float, seed: int = 1) -> np.ndarray:
    """White noise at ``snr_db`` in a 2500 Hz bandwidth (HF convention —
    ~9.8 dB harsher than a full-band figure at 48 kHz)."""
    var = float(np.mean(x**2)) / 10 ** (snr_db / 10) * 24_000 / 2500
    return x + np.random.default_rng(seed).normal(0.0, np.sqrt(var), x.size)


def _ssb_shift(x: np.ndarray, offset_hz: float, fs: int = 48_000) -> np.ndarray:
    from scipy.signal import hilbert  # noqa: PLC0415

    return np.real(hilbert(x) * np.exp(2j * np.pi * offset_hz * np.arange(x.size) / fs))


def test_decode_wav_robot36_at_zero_db_snr() -> None:
    """At 0 dB SNR (2500 Hz) the threshold sync detector found too few
    syncs and ``decode_wav`` returned None; the sync tracker keeps the
    whole grid, so the image comes back recognisably. The narrow pixel
    demodulator brings the error down from ~45 (bandpass + Hilbert) to
    ~29."""
    fs = 48_000
    original = _make_gradient(320, 240)
    clean = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))
    pad = np.zeros(fs // 2)
    noisy = _hf_noise(np.concatenate([pad, clean, pad]), 0.0)
    result = decode_wav(noisy, fs)
    assert result is not None
    assert result.mode == Mode.ROBOT_36
    # Noisy, but the gradient is there: well below the ~85 MAE of a
    # decode that has lost line sync, or of pure noise.
    assert _mean_abs_luma_error(result.image, original) < 35.0


def _weak_martin_m4(snr_db: float) -> tuple[np.ndarray, Image.Image]:
    fs = 48_000
    original = _make_gradient(320, MODE_TABLE[Mode.MARTIN_M4].height)
    clean = _to_float(encode(original, Mode.MARTIN_M4, sample_rate=fs))
    pad = np.zeros(fs // 2)
    return _hf_noise(np.concatenate([pad, clean, pad]), snr_db), original


def test_decode_wav_narrow_demod_at_three_db_snr() -> None:
    """At 3 dB SNR the header measures the SNR and the pixel demodulator
    narrows its filter to match: luma error ~16, against ~27 with the
    old 1000–2500 Hz bandpass + Hilbert demodulator."""
    noisy, original = _weak_martin_m4(3.0)
    result = decode_wav(noisy, 48_000)
    assert result is not None
    assert result.mode == Mode.MARTIN_M4
    assert _mean_abs_luma_error(result.image, original) < 20.0


def test_live_decoder_narrow_demod_at_three_db_snr() -> None:
    """The streaming path picks the same narrow filter."""
    noisy, original = _weak_martin_m4(3.0)
    dec = Decoder(48_000)
    events = []
    for i in range(0, noisy.size, 4800):
        events.extend(dec.feed(noisy[i : i + 4800]))
    done = [e for e in events if isinstance(e, ImageComplete)]
    assert len(done) == 1
    assert _mean_abs_luma_error(done[0].image, original) < 20.0


@pytest.mark.parametrize("offset", [-140.0, 150.0])
def test_decode_wav_corrects_mistuning(offset: float) -> None:
    """±150 Hz of SSB mistuning used to lose the VIS outright (and ±60 Hz
    already shifted every luma value by ~19 levels). AFC measures the
    offset on the leader and removes it, so the image matches an
    on-frequency decode."""
    fs = 48_000
    original = _make_gradient(320, 256)
    audio = _to_float(encode(original, Mode.MARTIN_M4, sample_rate=fs))
    pad = np.zeros(fs // 4)
    shifted = _ssb_shift(np.concatenate([pad, audio, pad]), offset)
    result = decode_wav(shifted, fs)
    assert result is not None
    assert result.mode == Mode.MARTIN_M4
    assert _mean_abs_luma_error(result.image, original) < 12.75


def test_live_decoder_corrects_mistuning() -> None:
    """The streaming path gets the AFC offset too (incremental decoder)."""
    fs = 48_000
    original = _make_gradient(320, 256)
    audio = _to_float(encode(original, Mode.MARTIN_M4, sample_rate=fs))
    pad = np.zeros(fs // 4)
    shifted = _ssb_shift(np.concatenate([pad, audio, pad]), 130.0)
    dec = Decoder(fs)
    events = []
    for i in range(0, shifted.size, 4800):
        events.extend(dec.feed(shifted[i : i + 4800]))
    done = [e for e in events if isinstance(e, ImageComplete)]
    assert len(done) == 1
    assert _mean_abs_luma_error(done[0].image, original) < 12.75


def test_live_decoder_flywheels_through_a_fade() -> None:
    """QSB: 3 s of the signal vanishing into noise mid-image used to stall
    the live decode (no sync candidates → no progress → watchdog). The
    tracker bridges the gap on its prediction, so the image completes and
    rows after the fade are still in the right place."""
    fs = 48_000
    original = _make_gradient(320, MODE_TABLE[Mode.MARTIN_M4].height)
    audio = _to_float(encode(original, Mode.MARTIN_M4, sample_rate=fs))
    pad = np.zeros(fs // 4)
    audio = np.concatenate([pad, audio, pad])
    faded = audio.copy()
    start = pad.size + int(10.0 * fs)
    faded[start : start + 3 * fs] = 0.0
    faded = _hf_noise(faded, 20.0)
    dec = Decoder(fs)
    events = []
    for i in range(0, faded.size, 4800):
        events.extend(dec.feed(faded[i : i + 4800]))
    done = [e for e in events if isinstance(e, ImageComplete)]
    assert len(done) == 1
    got = np.asarray(done[0].image.convert("L"), dtype=float)
    ref = np.asarray(original.convert("L"), dtype=float)
    # Rows decoded after the fade (the last quarter) match the original.
    assert np.abs(got[-32:] - ref[-32:]).mean() < 12.75


def test_live_decoder_stops_when_transmission_ends() -> None:
    """A transmission that stops halfway must not be flywheeled out to a
    "complete" image of noise: the tracker reports the signal lost after
    ~10 s without syncs, rows stop, and the RX watchdog keeps the partial
    image as before."""
    fs = 48_000
    original = _make_gradient(320, 256)
    audio = _to_float(encode(original, Mode.MARTIN_M2, sample_rate=fs))
    pad = np.zeros(fs // 4)
    half = pad.size + audio.size // 2
    cut = np.concatenate([pad, audio[: audio.size // 2], np.zeros(audio.size)])
    cut = _hf_noise(cut, 20.0)
    dec = Decoder(fs)
    events = []
    for i in range(0, cut.size, 4800):
        events.extend(dec.feed(cut[i : i + 4800]))
    assert not [e for e in events if isinstance(e, ImageComplete)]
    progress = [e for e in events if isinstance(e, ImageProgress)]
    assert progress
    last = progress[-1].lines_decoded
    line_s = MODE_TABLE[Mode.MARTIN_M2].line_time_ms / 1000
    rows_at_cut = (half - pad.size) / fs / line_s
    # Stops within ~12 s of flywheel past the end of the signal.
    assert rows_at_cut - 2 <= last <= rows_at_cut + 12.0 / line_s + 8


def _feed_live(audio: np.ndarray, fs: int = 48_000) -> list:
    dec = Decoder(fs)
    events: list = []
    for i in range(0, audio.size, 4800):
        events.extend(dec.feed(audio[i : i + 4800]))
    return events


def test_live_decoder_reacquires_after_a_timing_jump() -> None:
    """On air, a sender's sound card replayed 100 ms of audio mid-image.
    Every later sync arrived 100 ms late, far outside the tracker's search
    window, so the rest of the image smeared and then stopped. The
    tracker now finds the syncs again within a few lines."""
    fs = 48_000
    original = _make_gradient(320, 256)
    audio = _to_float(encode(original, Mode.MARTIN_M2, sample_rate=fs))
    pad = np.zeros(fs // 4)
    at = audio.size * 2 // 5
    rep = int(0.1016 * fs)
    jumped = np.concatenate([pad, audio[:at], audio[at - rep : at], audio[at:], pad])
    done = [
        e for e in _feed_live(_hf_noise(jumped, 20.0)) if isinstance(e, ImageComplete)
    ]
    assert len(done) == 1
    got = np.asarray(done[0].image.convert("L"), dtype=float)
    ref = np.asarray(original.convert("L"), dtype=float)
    # Rows from a few lines after the jump to the end match the original.
    assert np.abs(got[120:] - ref[120:]).mean() < 12.75


def test_live_decoder_keeps_decoding_a_late_fade() -> None:
    """A signal that fades out in the last fifth of the image still
    completes: those rows are noisy but often hold the callsign. Main
    draws them too; stopping there made our image the shorter one."""
    fs = 48_000
    original = _make_gradient(320, 256)
    audio = _to_float(encode(original, Mode.MARTIN_M2, sample_rate=fs))
    pad = np.zeros(fs // 4)
    cut = audio.size * 4 // 5
    faded = np.concatenate([pad, audio[:cut], np.zeros(audio.size - cut), pad])
    done = [
        e for e in _feed_live(_hf_noise(faded, 20.0)) if isinstance(e, ImageComplete)
    ]
    assert len(done) == 1
    got = np.asarray(done[0].image.convert("L"), dtype=float)
    ref = np.asarray(original.convert("L"), dtype=float)
    assert np.abs(got[:200] - ref[:200]).mean() < 12.75


def test_robot36_batch_and_live_decodes_agree() -> None:
    """OP2-15: the saved (batch) and live Robot 36 images must match — they
    share the line tracker and the slowrx sampler; batch only refines the
    grid, so on a clean signal they agree to within a level or two."""
    fs = 48_000
    original = _make_gradient(320, 240)
    audio = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))
    pad = np.zeros(fs // 4)
    audio = np.concatenate([pad, audio, pad])
    batch = decode_wav(audio, fs)
    dec = Decoder(fs)
    events = []
    for i in range(0, audio.size, 4800):
        events.extend(dec.feed(audio[i : i + 4800]))
    live = [e for e in events if isinstance(e, ImageComplete)]
    assert batch is not None and len(live) == 1
    diff = np.abs(
        np.asarray(batch.image, dtype=float) - np.asarray(live[0].image, dtype=float)
    )
    assert diff.mean() < 2.0


# === PD chroma sampling (batch decoder) ===================================
#
# The batch and incremental decoders each own a copy of the chroma pixel
# sampler.  Between v0.1.13 and v0.6.10 they disagreed: the incremental
# copy was fixed to reject only the sync band, while this one still
# clamped any chroma below 15 % of the signalling band (byte 38) to
# neutral 128.  Chroma is coded 0-255 around a neutral 128, so a low value
# is a *saturated* pixel (Cb≈0 is fully yellow, Cr≈0 fully cyan) — the
# clamp erased exactly the most colourful pixels in the frame.  Only the
# PD family reaches this path, so every PD image decoded from a WAV lost
# its saturated yellows, cyans and greens.  These three tests are the
# batch-side mirrors of the ``_sample_pixels_inc`` guards in
# tests/core/test_incremental_decoder.py.


def test_batch_sample_pixels_chroma_does_not_clamp_low_values() -> None:
    """Low chroma frequencies decode as themselves, not 128."""
    from open_sstv.core.decoder import _sample_pixels
    from open_sstv.core.demod import SSTV_BLACK_HZ, SSTV_WHITE_HZ

    width = 16
    total_samples = width * 100
    # Byte 10 → 1531.4 Hz, well under the old 15 % floor (~1620 Hz).
    target_byte = 10
    target_freq = SSTV_BLACK_HZ + (
        (target_byte / 255.0) * (SSTV_WHITE_HZ - SSTV_BLACK_HZ)
    )
    inst = np.full(total_samples, target_freq, dtype=np.float64)

    out = _sample_pixels(
        inst, 0.0, float(total_samples), width, total_samples, chroma=True
    )
    assert abs(int(out[0]) - target_byte) <= 2, (
        f"_sample_pixels: chroma byte {target_byte} decoded as {out[0]} "
        "— floor clamp regression?"
    )


def test_batch_sample_pixels_chroma_rejects_sync_band_leakage() -> None:
    """Sync-band frequencies still clamp chroma to neutral 128."""
    from open_sstv.core.decoder import _sample_pixels
    from open_sstv.core.demod import SSTV_SYNC_HZ

    width = 16
    total_samples = width * 100
    inst = np.full(total_samples, float(SSTV_SYNC_HZ), dtype=np.float64)

    out = _sample_pixels(
        inst, 0.0, float(total_samples), width, total_samples, chroma=True
    )
    assert int(out[0]) == 128, (
        f"_sample_pixels: sync-band chroma decoded as {out[0]}, expected "
        "neutral 128"
    )


def test_batch_and_incremental_chroma_samplers_agree() -> None:
    """The two chroma samplers must produce identical rows.

    The PD bug above existed only because these two copies drifted.  A
    frame decoded live off the air and the same frame decoded from a WAV
    import have to land on the same pixels, so sweep the whole chroma
    range plus the sync band through both and require a byte-for-byte
    match.
    """
    from open_sstv.core.decoder import _sample_pixels
    from open_sstv.core.demod import SSTV_BLACK_HZ, SSTV_SYNC_HZ, SSTV_WHITE_HZ
    from open_sstv.core.incremental_decoder import _sample_pixels_inc

    width = 32
    total_samples = width * 100
    freqs = [float(SSTV_SYNC_HZ), 1350.0, 1450.0]
    freqs += [
        SSTV_BLACK_HZ + (b / 255.0) * (SSTV_WHITE_HZ - SSTV_BLACK_HZ)
        for b in (0, 1, 10, 38, 39, 128, 254, 255)
    ]
    for freq in freqs:
        inst = np.full(total_samples, freq, dtype=np.float64)
        for chroma in (True, False):
            batch = _sample_pixels(
                inst, 0.0, float(total_samples), width, total_samples,
                chroma=chroma,
            )
            inc = _sample_pixels_inc(
                inst, 0.0, float(total_samples), width, total_samples,
                chroma=chroma,
            )
            assert np.array_equal(batch, inc), (
                f"samplers disagree at {freq:.1f} Hz (chroma={chroma}): "
                f"batch={batch.tolist()} inc={inc.tolist()}"
            )


def test_pd_roundtrip_preserves_saturated_chroma() -> None:
    """A saturated-yellow PD-90 frame survives encode → decode.

    Pure yellow is Cb ≈ 0 under full-range BT.601 — precisely the value
    the old 15 % floor replaced with neutral 128, which turned the whole
    frame pale pink.  Uses PD-90 because it is the shortest PD mode.
    """
    from open_sstv.core.decoder import decode_wav

    spec = MODE_TABLE[Mode.PD_90]
    height = spec.height * 2
    img = Image.new("RGB", (spec.width, height), (255, 255, 0))

    fs = 48_000
    samples = encode(img, Mode.PD_90, sample_rate=fs).astype(np.float64)
    result = decode_wav(samples, fs)

    assert result is not None
    assert result.mode == Mode.PD_90
    # Sample the interior, away from the right-edge chroma guard and the
    # first/last rows where sync search can clip a scan.
    arr = np.array(result.image.convert("RGB"), dtype=float)
    interior = arr[8:-8, 8:-16]
    assert interior[..., 0].mean() > 235, "red channel lost"
    assert interior[..., 1].mean() > 235, "green channel lost"
    assert interior[..., 2].mean() < 25, (
        f"blue channel is {interior[..., 2].mean():.1f}, expected ~0 — "
        "saturated chroma was clamped to neutral"
    )


# === v0.6.14 audit D-H1 / D-H2 / D-M1 / Decoder.reset ===


def _audio_for(mode: Mode, img: Image.Image, fs: int = 48_000) -> np.ndarray:
    audio = _to_float(encode(img, mode, sample_rate=fs))
    pad = np.zeros(fs // 4)
    return np.concatenate([pad, audio, pad])


def _blank_syncs(audio: np.ndarray, mode: Mode, lines: list[int], fs: int = 48_000) -> np.ndarray:
    """Overwrite line ``lines``' sync pulses with a 1500 Hz porch tone."""
    from open_sstv.core.sync import line0_sync_hint  # noqa: PLC0415
    from open_sstv.core.vis import detect_vis  # noqa: PLC0415

    spec = MODE_TABLE[mode]
    _code, vis_end = detect_vis(audio, fs)
    line0 = line0_sync_hint(spec, fs, vis_end)
    period = spec.line_time_ms / 1000 * fs
    n = int(spec.sync_pulse_ms / 1000 * fs) + 96
    out = audio.copy()
    t = np.arange(n) / fs
    for line in lines:
        s = int(line0 + line * period) - 48
        out[s:s + n] = 0.5 * np.sin(2 * np.pi * 1500.0 * t)
    return out


def _live_complete(audio: np.ndarray, fs: int = 48_000, chunk: int = 4800):
    dec = Decoder(fs)
    events = []
    for i in range(0, audio.size, chunk):
        events.extend(dec.feed(audio[i:i + chunk]))
    return [e for e in events if isinstance(e, ImageComplete)]


def _mae(a: Image.Image, b: Image.Image) -> float:
    return float(np.abs(
        np.asarray(a.convert("RGB"), dtype=float) - np.asarray(b.convert("RGB"), dtype=float)
    ).mean())


@pytest.mark.parametrize("lines", [[0], [1], [0, 1]])
def test_missed_leading_sync_martin_m4_batch_and_live(lines: list[int]) -> None:
    """D-H1: one missed sync on line 0/1 used to lose the image (batch
    returned None; live never completed)."""
    img = _make_gradient(320, 128)
    clean = _audio_for(Mode.MARTIN_M4, img)
    ref = decode_wav(clean, 48_000)
    assert ref is not None
    damaged = _blank_syncs(clean, Mode.MARTIN_M4, lines)

    batch = decode_wav(damaged, 48_000)
    assert batch is not None
    assert _mae(batch.image, ref.image) < 2.0

    live = _live_complete(damaged)
    assert len(live) == 1
    assert _mae(live[0].image, ref.image) < 2.0


@pytest.mark.parametrize("lines", [[0], [1], [2], [0, 1]])
def test_missed_early_sync_robot36_keeps_chroma_parity(lines: list[int]) -> None:
    """D-H1 + D-H2: a missed sync among the first three used to send live
    Robot 36 to the (now removed) line-pair backend (MAE ~32) or stall,
    and swap Cr/Cb in the batch path. Saturated colour makes a parity
    swap obvious."""
    img = Image.new("RGB", (320, 240), (220, 40, 40))
    clean = _audio_for(Mode.ROBOT_36, img)
    ref = decode_wav(clean, 48_000)
    assert ref is not None
    damaged = _blank_syncs(clean, Mode.ROBOT_36, lines)

    batch = decode_wav(damaged, 48_000)
    assert batch is not None
    assert _mae(batch.image, ref.image) < 3.0

    live = _live_complete(damaged)
    assert len(live) == 1
    assert _mae(live[0].image, ref.image) < 3.0


def test_feed_does_not_reconcatenate_buffer_while_decoding() -> None:
    """D-M1: in DECODING the incremental backend gets only the new chunk
    and the retained buffer is never re-joined per feed."""
    from unittest.mock import patch  # noqa: PLC0415

    img = _make_gradient(320, 128)
    audio = _audio_for(Mode.MARTIN_M4, img)
    dec = Decoder(48_000)
    chunk = 4800
    pos = 0
    while dec._state.value == "idle":
        dec.feed(audio[pos:pos + chunk])
        pos += chunk
    fed_sizes: list[int] = []
    real_feed = dec._incremental_dec.feed

    def spy(x):
        fed_sizes.append(x.size)
        return real_feed(x)

    with (
        patch.object(dec._incremental_dec, "feed", side_effect=spy),
        patch.object(Decoder, "_joined", side_effect=AssertionError("joined")),
    ):
        for _ in range(20):
            dec.feed(audio[pos:pos + chunk])
            pos += chunk
    assert fed_sizes == [chunk] * 20
    assert dec._buffered == sum(a.size for a in dec._buffer)


@pytest.mark.parametrize("chunk", [None, 48_000])
def test_back_to_back_images_in_one_feed_both_decode(chunk: int | None) -> None:
    """Decoder.reset low: completion used to drop the rest of the chunk,
    so a buffer holding two transmissions only yielded the first."""
    img_a = _make_gradient(320, 128)
    img_b = Image.new("RGB", (320, 128), (30, 200, 90))
    audio = np.concatenate([
        _audio_for(Mode.MARTIN_M4, img_a), _audio_for(Mode.MARTIN_M4, img_b),
    ])
    if chunk is None:
        events = Decoder(48_000).feed(audio)
        completes = [e for e in events if isinstance(e, ImageComplete)]
    else:
        completes = _live_complete(audio, chunk=chunk)
    assert len(completes) == 2
    second = np.asarray(completes[1].image, dtype=float)
    assert np.abs(second - np.array([30, 200, 90])).mean() < 10


# === Sync start: images whose VIS was missed ===


def _colour_blocks(width: int, height: int) -> Image.Image:
    """Colourful blocks, so swapped Robot 36 chroma would show."""
    rng = np.random.default_rng(4)
    small = rng.integers(0, 256, size=(height // 8, width // 8, 3)).astype(np.uint8)
    return Image.fromarray(small).resize((width, height), Image.NEAREST)


def _live_events(audio: np.ndarray, **kwargs: object) -> list:
    dec = Decoder(48_000, **kwargs)  # type: ignore[arg-type]
    events = []
    for i in range(0, audio.size, 4800):
        events.extend(dec.feed(audio[i : i + 4800]))
    return events


def test_live_decoder_sync_start_mid_image() -> None:
    """Tuning in 10 s into a Robot 36 image at 5 dB SNR: no VIS, but
    with ``sync_start`` the decoder recognises the mode from the line
    sync and paints the rest of the image from the top. Its rows are the
    source's rows from where it joined (an even line, so the chroma is
    not swapped), and as clean as a decode that saw the VIS."""
    fs = 48_000
    spec = MODE_TABLE[Mode.ROBOT_36]
    original = _colour_blocks(spec.width, spec.height)
    clean = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))
    noisy = _hf_noise(np.concatenate([clean, np.zeros(fs)]), 5.0)
    vis_end = int(0.910 * fs)
    joined = noisy[vis_end + 10 * fs :]

    assert not [e for e in _live_events(joined) if isinstance(e, ImageStarted)]

    events = _live_events(joined, sync_start=True)
    started = [e for e in events if isinstance(e, ImageStarted)]
    assert len(started) == 1 and started[0].mode == Mode.ROBOT_36
    partial = np.asarray(
        [e for e in events if isinstance(e, ImageProgress)][-1].image, dtype=float
    )
    ref = np.asarray(original, dtype=float)
    full = decode_wav(noisy, fs)
    assert full is not None
    # The detector waits for ~10 s of history and starts at its first
    # line: line 67 or 68 of the source (10 s / 150 ms).
    errs = {
        row: float(np.abs(partial[:40] - ref[row : row + 40]).mean()) for row in range(60, 76)
    }
    row = min(errs, key=errs.get)
    assert row % 2 == 0
    full_rows = np.asarray(full.image, dtype=float)[row : row + 40]
    vis_err = float(np.abs(full_rows - ref[row : row + 40]).mean())
    assert errs[row] < vis_err + 5.0


def test_vis_takes_over_from_sync_start() -> None:
    """A sync start must not deafen the decoder to a real VIS. Tuning in
    mid-way through a Scottie DX image starts it from line sync; when
    that signal stops and a Robot 36 image with a VIS follows, the
    Robot 36 image starts and completes. The Scottie DX image is not
    run for its remaining four minutes: ``ImageInterrupted`` ends it,
    with its recording, so the caller can keep what was decoded."""
    fs = 48_000
    dx = _to_float(encode(_colour_blocks(320, 256), Mode.SCOTTIE_DX, sample_rate=fs))
    r36_src = _colour_blocks(320, 240)
    r36 = _to_float(encode(r36_src, Mode.ROBOT_36, sample_rate=fs))
    mid_dx = dx[int(0.910 * fs) + 60 * fs :][: 16 * fs]
    audio = _hf_noise(np.concatenate([mid_dx, np.zeros(fs // 2), r36, np.zeros(fs)]), 10.0)

    events = _live_events(audio, sync_start=True)
    started = [e.mode for e in events if isinstance(e, ImageStarted)]
    assert started == [Mode.SCOTTIE_DX, Mode.ROBOT_36]
    completed = [e for e in events if isinstance(e, ImageComplete)]
    assert [e.mode for e in completed] == [Mode.ROBOT_36]
    assert _mean_abs_luma_error(completed[0].image, r36_src) < 25.0
    kinds = [type(e) for e in events if not isinstance(e, ImageProgress)]
    assert kinds == [ImageStarted, ImageInterrupted, ImageStarted, ImageComplete]
    cut = next(e for e in events if isinstance(e, ImageInterrupted))
    assert cut.mode == Mode.SCOTTIE_DX
    # The recording holds the sync start's look-back and the DX lines.
    assert cut.audio is not None and cut.audio.size > 12 * fs
    dx_lines = [e.lines_decoded for e in events
                if isinstance(e, ImageProgress) and e.mode == Mode.SCOTTIE_DX]
    assert max(dx_lines) >= 8


@pytest.mark.parametrize(("lines", "gap_s"), [(200, 10.0), (200, 3.0), (120, 10.0)])
def test_vis_takes_over_from_a_lost_image(lines: int, gap_s: float) -> None:
    """Verify that the next image decodes after the first transmission stops.

    ``lines`` sets how many lines of the first image to transmit.
    ``gap_s`` sets the delay in seconds before the next transmission.
    The cases cover signal loss before and after the three-quarter mark,
    including a 3 s gap where the next header arrives before loss detection.

    Expect ``ImageInterrupted`` with the partial recording before the
    second image starts.
    """
    fs = 48_000
    spec = MODE_TABLE[Mode.MARTIN_M2]
    first = _to_float(encode(_colour_blocks(320, 256), Mode.MARTIN_M2, sample_rate=fs))
    cut = first[: int((0.910 + lines * spec.line_time_ms / 1000.0) * fs)]
    src = _colour_blocks(320, 240)
    second = _to_float(encode(src, Mode.ROBOT_36, sample_rate=fs))
    audio = _hf_noise(
        np.concatenate([cut, np.zeros(int(gap_s * fs)), second, np.zeros(fs)]), 15.0
    )

    events = [e for e in _live_events(audio) if not isinstance(e, ImageProgress)]
    assert [type(e) for e in events] == [
        ImageStarted, ImageInterrupted, ImageStarted, ImageComplete,
    ]
    assert events[1].mode == Mode.MARTIN_M2
    assert events[1].audio is not None and events[1].audio.size >= cut.size
    assert events[3].mode == Mode.ROBOT_36
    assert _mean_abs_luma_error(events[3].image, src) < 25.0


def test_lost_image_does_not_restart_from_its_own_vis() -> None:
    """Verify that the first VIS search after signal loss skips the original header."""
    fs = 48_000
    head = _to_float(encode(_colour_blocks(320, 256), Mode.MARTIN_M2, sample_rate=fs))
    sig = np.concatenate([head[: int(1.2 * fs)], np.zeros(15 * fs)])
    rng = np.random.default_rng(1)
    events = _live_events(sig + rng.normal(0.0, 0.1, sig.size))
    assert len([e for e in events if isinstance(e, ImageStarted)]) == 1
    assert not [e for e in events if isinstance(e, ImageInterrupted)]


def test_vis_watch_window_stays_bounded() -> None:
    """The VIS hunt kept up during a sync-start image looks at the last
    few seconds only. Its window once grew with the image, so each check
    took longer (0.9 s per check late in a Martin M2), and the worker
    thread that also feeds the waterfall stalled once a second."""
    fs = 48_000
    dx = _to_float(encode(_colour_blocks(320, 256), Mode.SCOTTIE_DX, sample_rate=fs))
    audio = _hf_noise(dx[int(0.910 * fs) + 60 * fs :][: 45 * fs], 10.0)
    dec = Decoder(fs, sync_start=True)
    peak = 0
    for i in range(0, audio.size, 4800):
        dec.feed(audio[i : i + 4800])
        peak = max(peak, sum(c.size for c in dec._vis_watch))
    assert dec._from_sync_start
    # The 3 s window plus up to one 1 s check interval gathered since.
    assert peak <= int(4.0 * fs) + 4800


def test_decode_wav_without_vis_uses_line_sync() -> None:
    """A recording whose VIS header is missing still decodes."""
    fs = 48_000
    original = _make_gradient(320, 240)
    clean = _to_float(encode(original, Mode.ROBOT_36, sample_rate=fs))
    headless = np.concatenate([np.zeros(fs), clean[int(0.910 * fs) :], np.zeros(fs)])
    result = decode_wav(_hf_noise(headless, 10.0), fs)
    assert result is not None
    assert result.mode == Mode.ROBOT_36
    # ~17 on this smooth gradient: at 10 dB the pixel filter keeps the old
    # demodulator's sharpness (for text), which lets more noise through.
    assert _mean_abs_luma_error(result.image, original) < 20.0


def test_partial_buffer_holds_the_image_being_decoded() -> None:
    """The RX watchdog saves a truncated image's audio from
    ``partial_buffer``: the audio fed since the image began while
    decoding, nothing when idle."""
    fs = 48_000
    audio = _to_float(encode(_colour_blocks(320, 240), Mode.ROBOT_36, sample_rate=fs))
    dec = Decoder(fs)
    assert dec.partial_buffer() is None
    half = audio[: audio.size // 2]
    for i in range(0, half.size, 4800):
        dec.feed(half[i : i + 4800])
    buf = dec.partial_buffer()
    assert buf is not None
    # From just before the VIS (the idle trim keeps up to 3 s) to now.
    assert half.size - 3 * fs <= buf.size <= half.size
    np.testing.assert_allclose(buf[-4800:], half[-4800:])
    dec.reset()
    assert dec.partial_buffer() is None


def test_decode_wav_skips_header_with_unknown_code() -> None:
    """A header with an unknown code (noise, or a mode we do not decode)
    ahead of a real transmission is skipped, as the live decoder does,
    rather than ending the decode."""
    from open_sstv.core.modes import mode_from_vis  # noqa: PLC0415
    from tests.core.test_vis import _synthesize_vis  # noqa: PLC0415

    fs = 48_000
    assert mode_from_vis(0x01) is None
    image_audio = _audio_for(Mode.MARTIN_M4, _make_gradient(320, 128))
    ref = decode_wav(image_audio, fs)
    assert ref is not None
    audio = np.concatenate([np.zeros(fs // 4), 0.5 * _synthesize_vis(0x01), image_audio])
    result = decode_wav(audio, fs)
    assert result is not None and result.mode == Mode.MARTIN_M4
    assert _mae(result.image, ref.image) < 2.0


@pytest.mark.parametrize(("mode", "lines"), [(Mode.ROBOT_36, 2), (Mode.MARTIN_M1, 1)])
def test_sync_start_skips_a_first_line_just_before_the_buffer(mode: Mode, lines: int) -> None:
    """Phase refinement can leave the first sync a few samples before the
    buffer. That line is skipped — for Robot 36 a whole line pair, so the
    image still starts on a Cr line rather than with Cr and Cb swapped."""
    from open_sstv.core.decoder import _sync_start_vis_end  # noqa: PLC0415
    from open_sstv.core.sync_detect import SyncLock  # noqa: PLC0415

    fs = 48_000
    period = MODE_TABLE[mode].line_time_ms / 1000 * fs
    lock = SyncLock(mode=mode, first_sync=-3.0, period=period, offset_hz=0.0, lines=60, z=10.0)
    assert _sync_start_vis_end(MODE_TABLE[mode], fs, lock) == round(-3.0 + lines * period)
