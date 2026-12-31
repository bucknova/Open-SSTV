# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for ``open_sstv.core.encoder``.

These run without any audio hardware: the encoder is pure-Python and returns
a NumPy array. We test against a tiny synthetic gradient image (no on-disk
fixtures) so the suite stays fast and deterministic.

Acceptance bound on duration: encoded length must be within 5% of the
mode's body duration *plus* the ~600 ms VIS leader. PySSTV always emits
the leader, so a strict equality check would fail.
"""
from __future__ import annotations

import math

import numpy as np
import pytest
from PIL import Image

from open_sstv.core.encoder import DEFAULT_SAMPLE_RATE, encode
from open_sstv.core.modes import MODE_TABLE, Mode

# 5% tolerance is comfortably above the VIS-leader overhead (~0.9 s) on the
# longest mode (Martin M1, ~114 s body) where 0.9/114 ≈ 0.8%.
DURATION_TOLERANCE = 0.05


@pytest.fixture(scope="module")
def gradient_image() -> Image.Image:
    """A 200x200 RGB gradient that exercises the resize-to-mode path.

    Deliberately *not* a mode-native size so every test verifies the
    facade's Pillow resize step is wired up.
    """
    img = Image.new("RGB", (200, 200))
    pixels = img.load()
    assert pixels is not None
    for y in range(200):
        for x in range(200):
            pixels[x, y] = (x % 256, y % 256, (x + y) % 256)
    return img


@pytest.mark.parametrize("mode", list(Mode))
def test_encode_returns_int16_mono(gradient_image: Image.Image, mode: Mode) -> None:
    samples = encode(gradient_image, mode)

    assert isinstance(samples, np.ndarray)
    assert samples.dtype == np.int16
    assert samples.ndim == 1
    assert samples.size > 0


@pytest.mark.parametrize("mode", list(Mode))
def test_encode_duration_within_tolerance(
    gradient_image: Image.Image, mode: Mode
) -> None:
    samples = encode(gradient_image, mode)
    actual_s = samples.size / DEFAULT_SAMPLE_RATE
    expected_s = MODE_TABLE[mode].total_duration_s

    # Encoded length includes the VIS leader, so it can only run *longer*
    # than the body-only duration; never shorter.
    assert actual_s >= expected_s, (
        f"{mode.value}: encoded {actual_s:.3f}s shorter than body {expected_s:.3f}s"
    )
    assert actual_s <= expected_s * (1 + DURATION_TOLERANCE), (
        f"{mode.value}: encoded {actual_s:.3f}s exceeds {DURATION_TOLERANCE * 100:.0f}% "
        f"slop above body {expected_s:.3f}s"
    )


@pytest.mark.parametrize("mode", list(Mode))
def test_encode_uses_full_int16_range(
    gradient_image: Image.Image, mode: Mode
) -> None:
    """A real SSTV waveform sweeps 1500–2300 Hz at full amplitude — the
    quantizer should be using close to the full int16 range. If something
    is silently halving the amplitude (e.g. wrong ``bits`` arg) the peak
    will collapse and this test will catch it."""
    samples = encode(gradient_image, mode)
    peak = int(np.max(np.abs(samples)))
    assert peak > 30_000, (
        f"{mode.value}: peak amplitude {peak} is suspiciously low — encoder "
        f"may be quantizing to the wrong bit depth"
    )


def test_encode_accepts_path(tmp_path, gradient_image: Image.Image) -> None:
    png_path = tmp_path / "fixture.png"
    gradient_image.save(png_path)

    samples = encode(png_path, Mode.ROBOT_36)

    assert samples.size > 0
    assert samples.dtype == np.int16


def test_encode_resizes_non_native_image(gradient_image: Image.Image) -> None:
    """The 200x200 fixture is not Robot36's 320x240 native size; the
    facade must resize before handing the image to PySSTV. If the resize
    is missing PySSTV's ``getpixel`` will fall off the right edge of the
    image and either crash or wrap into garbage."""
    samples = encode(gradient_image, Mode.ROBOT_36)
    assert samples.size > 0


def test_encode_rejects_unknown_mode(gradient_image: Image.Image) -> None:
    with pytest.raises(ValueError, match="Unsupported SSTV mode"):
        encode(gradient_image, "not_a_mode")  # type: ignore[arg-type]


def test_encode_accepts_rgba_image() -> None:
    """RGBA / palette / grayscale inputs all need to flow through the
    facade — `_prepare_image` converts to RGB up front."""
    rgba = Image.new("RGBA", (50, 50), (10, 20, 30, 128))
    samples = encode(rgba, Mode.ROBOT_36)
    assert samples.size > 0


def test_encode_accepts_grayscale_image() -> None:
    gray = Image.new("L", (50, 50), 128)
    samples = encode(gray, Mode.ROBOT_36)
    assert samples.size > 0


def test_robot36_chroma_pairing_uses_strict_zip(monkeypatch: pytest.MonkeyPatch) -> None:
    """L2: the Robot-36 even/odd chroma pairings must call ``zip`` with
    ``strict=True`` so a future bug that diverges row lengths fails loudly
    instead of silently dropping pixels off the shorter row.

    The encoder builds both lists from the same ``range(self.WIDTH)``, so
    a real-image test can never trigger the mismatch — the guard is purely
    a future-bug catcher.  We verify the contract by spying on the module-
    level ``zip`` name (Python looks up names through module globals before
    falling back to builtins, so a name shadow on the encoder module is
    seen by the comprehensions inside ``gen_image_tuples``).
    """
    from open_sstv.core import encoder as encoder_module

    captured_kwargs: list[dict] = []
    real_zip = zip

    def spy_zip(*args, **kwargs):
        captured_kwargs.append(kwargs)
        return real_zip(*args, **kwargs)

    monkeypatch.setattr(encoder_module, "zip", spy_zip, raising=False)
    encode(Image.new("RGB", (320, 240), (128, 128, 128)), Mode.ROBOT_36)

    strict_calls = [k for k in captured_kwargs if k.get("strict") is True]
    # Per-line: one Cr pairing + one Cb pairing × 120 line-pairs = 240.
    # Allow some slack in case PySSTV calls zip elsewhere; the lower bound
    # of 2 is the meaningful invariant (at least the two Robot-36 pairings).
    assert len(strict_calls) >= 2, (
        f"Expected at least two zip(..., strict=True) calls in the "
        f"Robot-36 chroma path, saw kwargs: {captured_kwargs!r}"
    )


def test_zip_strict_raises_value_error_on_mismatched_lengths() -> None:
    """L2: documents the strictness contract the encoder relies on.

    ``zip(a, b, strict=True)`` raises ``ValueError`` when ``a`` and ``b``
    have unequal lengths, which is exactly the failure mode we want for
    a divergent even/odd row pair in Robot-36 encoding — silent
    truncation would corrupt an entire transmission.
    """
    with pytest.raises(ValueError):
        list(zip([1, 2, 3], [1, 2], strict=True))


# ---------------------------------------------------------------------------
# The mode table and the encoder must agree about every mode
# ---------------------------------------------------------------------------


class TestModeTableMatchesEncoder:
    """``line_time_ms`` must equal what the encoder actually emits.

    The decoder derives every channel offset from ``line_time_ms``, so if
    the table and the encoder disagree the app mis-decodes its own
    transmissions — and, more to the point, everyone else's.

    Wraase SC2-120 was 1.5 ms/line short: PySSTV emits a porch before every
    channel while the table modelled a single leading porch, so green and
    blue were sampled 0.5 ms and 1.0 ms early on every line. It went
    unnoticed because ``scripts/roundtrip_all_modes.py`` — the only
    end-to-end audit over the table — still imported the pre-rename
    ``sstv_app`` package and had been dead code since.
    """

    @pytest.mark.parametrize("mode", sorted(Mode, key=lambda m: m.value))
    def test_line_time_matches_pysstv(self, mode: Mode) -> None:
        from PIL import Image

        from open_sstv.core.encoder import _PYSSTV_CLASSES
        from open_sstv.core.modes import MODE_TABLE

        spec = MODE_TABLE[mode]
        cls = _PYSSTV_CLASSES[mode]
        # Build at the encoder's own image size: the PD modes carry two
        # image rows per transmitted line, so PySSTV's HEIGHT is twice the
        # spec's line count.  spec.height is always the number of lines on
        # the air, which is what line_time_ms is per.
        enc = cls(Image.new("RGB", (cls.WIDTH, cls.HEIGHT)), 48000, 16)
        emitted_ms = sum(ms for _freq, ms in enc.gen_image_tuples())
        per_line = emitted_ms / spec.height

        assert per_line == pytest.approx(spec.line_time_ms, abs=1e-6), (
            f"{mode.value}: table says {spec.line_time_ms} ms/line but the "
            f"encoder emits {per_line} ms/line — the decoder derives every "
            f"channel offset from the table value, so they must agree"
        )


# === v0.6.14 audit D-L3: Scottie spec channel timing ===


@pytest.mark.parametrize(
    ("mode", "pixel_ms", "line_ms"),
    [
        (Mode.SCOTTIE_S1, 0.4320, 428.22),
        (Mode.SCOTTIE_S2, 0.2752, 277.692),
        (Mode.SCOTTIE_DX, 1.0800, 1050.3),
        (Mode.SCOTTIE_S3, 0.4320, 428.22),
        (Mode.SCOTTIE_S4, 0.2752, 277.692),
    ],
)
def test_scottie_line_matches_spec_layout(mode: Mode, pixel_ms: float, line_ms: float) -> None:
    """SEP 1.5 | G | SEP 1.5 | B | SYNC 9 | PORCH 1.5 | R, 320 px per
    channel at the slowrx / Barber pixel time. PySSTV's split was 1.1 %
    short per channel with an extra gap after each scan."""
    from open_sstv.core.encoder import _PYSSTV_CLASSES  # noqa: PLC0415

    cls = _PYSSTV_CLASSES[mode]
    sstv = cls(Image.new("RGB", (cls.WIDTH, cls.HEIGHT)), 48_000, 16)
    tuples = list(sstv.gen_image_tuples())
    per_line = len(tuples) // cls.HEIGHT
    line = tuples[:per_line]
    assert per_line == 3 * 320 + 4  # 3 scans + SEP, SEP, SYNC, PORCH
    assert line[0] == (1500, 1.5)
    assert line[321] == (1500, 1.5)
    assert line[642] == (1200, 9.0)
    assert line[643] == (1500, 1.5)
    pixels = [d for i, (_f, d) in enumerate(line) if i not in (0, 321, 642, 643)]
    assert pixels == pytest.approx([pixel_ms] * 960)
    assert sum(d for _f, d in line) == pytest.approx(line_ms, abs=1e-9)
    assert MODE_TABLE[mode].line_time_ms == pytest.approx(line_ms, abs=1e-9)
    # math.fsum: plain sum() over ~250k floats drifts ~1e-6 on Python 3.11
    # (3.12+ sums with compensation), which failed CI on 3.11 only.
    assert math.fsum(d for _f, d in tuples) == pytest.approx(line_ms * cls.HEIGHT, abs=1e-6)


def test_encode_applies_exif_orientation(tmp_path) -> None:
    """A portrait phone photo used to go out sideways from the CLI."""
    photo = Image.new("RGB", (320, 240), "black")
    photo.paste("white", (0, 0, 160, 240))
    exif = Image.Exif()
    exif[0x0112] = 6
    tagged, plain = tmp_path / "tagged.jpg", tmp_path / "plain.png"
    photo.save(tagged, exif=exif, quality=100, subsampling=0)
    photo.rotate(-90, expand=True).save(plain)
    a = encode(tagged, Mode.ROBOT_36, sample_rate=11_025)
    b = encode(plain, Mode.ROBOT_36, sample_rate=11_025)
    assert a.size == b.size
    assert np.corrcoef(a[: 11_025 * 5], b[: 11_025 * 5])[0, 1] > 0.99
