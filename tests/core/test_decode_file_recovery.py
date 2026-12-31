# SPDX-License-Identifier: GPL-3.0-or-later
"""``decode_wav`` on imperfect recordings: false headers, damaged ends."""
from __future__ import annotations

import tracemalloc

import numpy as np
import pytest
from PIL import Image

from open_sstv.core.decoder import decode_wav
from open_sstv.core.encoder import encode
from open_sstv.core.modes import Mode

FS = 11_025


def _picture(mode: Mode = Mode.ROBOT_36) -> np.ndarray:
    ramp = Image.linear_gradient("L").resize((320, 256)).convert("RGB")
    return encode(ramp, mode, sample_rate=FS).astype(np.float64) / 32768.0


def _header(code: int) -> np.ndarray:
    """A well-formed VIS header for *code*."""
    bits = [(code >> i) & 1 for i in range(7)]
    bits.append(sum(bits) % 2)
    tones = [(1900, 0.3), (1200, 0.01), (1900, 0.3), (1200, 0.03)]
    tones += [(1100 if b else 1300, 0.03) for b in bits] + [(1200, 0.03)]
    freq = np.concatenate([np.full(int(d * FS), f, dtype=float) for f, d in tones])
    return 0.5 * np.sin(2 * np.pi * np.cumsum(freq) / FS)


@pytest.fixture(scope="module")
def robot36() -> np.ndarray:
    return _picture()


def test_unknown_header_is_skipped(robot36: np.ndarray) -> None:
    gap = np.zeros(FS)
    result = decode_wav(np.concatenate([gap, _header(0x01), gap, robot36]), FS)
    assert result is not None
    assert result.mode is Mode.ROBOT_36


def test_cut_off_image_does_not_hide_the_next_one(robot36: np.ndarray) -> None:
    """A long-mode header with nothing behind it, then a complete picture."""
    result = decode_wav(np.concatenate([_header(95), np.zeros(FS), robot36]), FS)
    assert result is not None
    assert result.mode is Mode.ROBOT_36


def test_header_found_across_search_windows(robot36: np.ndarray) -> None:
    for start_s in (27.5, 29.6):
        result = decode_wav(np.concatenate([np.zeros(int(start_s * FS)), robot36]), FS)
        assert result is not None, start_s


@pytest.mark.parametrize("damage_s", [0.15, 0.6])
def test_robot36_survives_a_damaged_end(robot36: np.ndarray, damage_s: float) -> None:
    audio = robot36.copy()
    n = int(damage_s * FS)
    audio[-n:] = np.random.default_rng(1).normal(0, 0.3, n)
    result = decode_wav(audio, FS)
    assert result is not None
    clean = decode_wav(robot36, FS)
    assert clean is not None
    good = np.asarray(result.image)[:230].astype(int)
    np.testing.assert_allclose(good, np.asarray(clean.image)[:230], atol=12)


def test_robot36_cut_inside_the_last_line(robot36: np.ndarray) -> None:
    assert decode_wav(robot36[: -int(0.1 * FS)], FS) is not None


def test_memory_does_not_grow_with_the_recording(robot36: np.ndarray) -> None:
    """The whole file used to be filtered at once, about 200 MB a minute."""
    audio = np.concatenate([np.zeros(600 * FS), robot36]).astype(np.float32)
    tracemalloc.start()
    try:
        assert decode_wav(audio, FS) is not None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 60e6
