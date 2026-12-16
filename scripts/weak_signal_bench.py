#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Weak-signal receive benchmark: decode quality vs. SNR, stage by stage.

SNR is quoted in a **2500 Hz reference bandwidth** (the WSJT / HF
convention: what an SSB receiver passes), not across the whole audio band.
At 48 kHz that is ~10.8 dB harsher than a full-band SNR figure.

For every (mode, SNR, seed) it reports, separately:

* ``vis``    — VIS detected with the right code (1/0)
* ``tim``    — median |line start error| in samples vs. the encoder's exact
               sync positions (only when VIS was found)
* ``psnr``   — PSNR (dB) of the full noisy decode vs. the source image
* ``oracle`` — PSNR of the pixel stage alone: the decoder's demodulator
               (filter width from the measured SNR) with the exact line
               grid. Separates "lost sync" from "noisy pixels".

Scored against the source image, so a clean signal tops out at what the
mode's resolution and colour encoding allow, not at 99 dB.

``--offset`` mistunes the signal by that many Hz (SSB tuning error).

Usage::

    python scripts/weak_signal_bench.py [--modes robot_36,martin_m1]
        [--snr 20,10,5,0] [--seeds 2] [--offset 0] [--jobs 8]
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scipy import signal  # noqa: E402

from open_sstv.core import decoder as dec  # noqa: E402
from open_sstv.core.demod import (  # noqa: E402
    baseband_frequency,
    demod_bandwidth_for_snr,
)
from open_sstv.core.dsp_utils import sstv_bandpass  # noqa: E402
from open_sstv.core.encoder import encode  # noqa: E402
from open_sstv.core.modes import MODE_TABLE, Mode, mode_from_vis  # noqa: E402
from open_sstv.core.sync import first_sync_offset_samples  # noqa: E402
from open_sstv.core.vis import detect_vis_afc  # noqa: E402

FS = 48_000
#: VIS header length as PySSTV emits it: 300 + 10 + 300 ms leader/break,
#: then start + 7 data + parity + stop bits of 30 ms.
VIS_S = 0.910
REF_BW_HZ = 2500.0
LEAD_S = 1.0
TAIL_S = 1.0
TEST_IMAGE = (
    Path(__file__).resolve().parents[1] / "src/open_sstv/assets/testimage.jpg"
)

_clean_cache: dict[str, tuple] = {}


def _clean(mode: Mode):
    if mode.value in _clean_cache:
        return _clean_cache[mode.value]
    spec = MODE_TABLE[mode]
    img = Image.open(TEST_IMAGE).convert("RGB").resize((spec.width, spec.height))
    pcm = encode(img, mode, sample_rate=FS).astype(np.float64) / 32768.0
    lead = np.zeros(int(LEAD_S * FS))
    tail = np.zeros(int(TAIL_S * FS))
    sig = np.concatenate([lead, pcm, tail])
    sig_pow = float(np.mean(pcm**2))
    vis_end = int(round((LEAD_S + VIS_S) * FS))
    period = spec.line_time_ms / 1000.0 * FS
    first = vis_end + first_sync_offset_samples(spec, FS)
    grid = [int(round(first + k * period)) for k in range(spec.height)]
    # Decoded once to get the output shape (PD modes decode two rows per
    # line), then the source image at that shape is the reference.
    shape = np.asarray(
        dec._PIXEL_DECODERS[mode](baseband_frequency(sig, FS), FS, spec, grid)
    ).shape
    ref = np.asarray(
        Image.open(TEST_IMAGE).convert("RGB").resize((shape[1], shape[0]))
    )
    out = (sig, sig_pow, vis_end, grid, ref)
    _clean_cache[mode.value] = out
    return out


def add_noise(sig: np.ndarray, sig_pow: float, snr_db: float, seed: int):
    rng = np.random.default_rng(seed)
    # Noise power in REF_BW equals sig_pow / snr → full-band variance:
    var = sig_pow / 10 ** (snr_db / 10) * (FS / 2) / REF_BW_HZ
    return sig + rng.normal(0.0, np.sqrt(var), sig.size)


def mistune(sig: np.ndarray, offset_hz: float) -> np.ndarray:
    """Shift every tone by ``offset_hz`` (single-sideband frequency shift)."""
    if not offset_hz:
        return sig
    n = np.arange(sig.size)
    return np.real(signal.hilbert(sig) * np.exp(2j * np.pi * offset_hz * n / FS))


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2))
    return 99.0 if mse == 0 else 10 * np.log10(255.0**2 / mse)


def run_one(args: tuple[str, float, int, float]) -> dict:
    mode_name, snr_db, seed, offset_hz = args
    mode = Mode(mode_name)
    spec = MODE_TABLE[mode]
    sig, sig_pow, vis_end_true, grid_true, ref = _clean(mode)
    noisy = add_noise(mistune(sig, offset_hz), sig_pow, snr_db, seed)
    filt = sstv_bandpass(noisy, FS)
    res = {"mode": mode_name, "snr": snr_db, "seed": seed}

    v = detect_vis_afc(filt, FS)
    afc = v.offset_hz if v is not None else 0.0
    if afc:
        filt = sstv_bandpass(noisy, FS, afc)
    snr = v.snr_db if v is not None else None
    inst = baseband_frequency(
        noisy, FS, bandwidth_hz=demod_bandwidth_for_snr(snr, spec), offset_hz=afc
    )

    # Pixel stage with oracle timing (and the measured AFC offset).
    oracle = np.asarray(dec._PIXEL_DECODERS[mode](inst, FS, spec, grid_true))
    res["oracle"] = psnr(oracle, ref)

    res["vis"] = int(v is not None and mode_from_vis(v.code) == mode)
    res["vis_err"] = float("nan") if v is None else v.end - vis_end_true
    res["tim"] = float("nan")
    res["psnr"] = float("nan")
    if res["vis"]:
        grid = dec._line_grid(spec, filt, FS, v.end, afc, refine=True)
        if len(grid) >= spec.height:
            res["tim"] = float(
                np.median(np.abs(np.asarray(grid[: spec.height]) - np.asarray(grid_true)))
            )
        r = dec.decode_wav(noisy, FS)
        if r is not None and r.mode == mode:
            res["psnr"] = psnr(np.asarray(r.image.convert("RGB")), ref)
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--modes", default="robot_36,martin_m1,scottie_s1,pd_120")
    ap.add_argument("--snr", default="20,15,10,7,5,3,1,-1,-3")
    ap.add_argument("--seeds", type=int, default=2)
    ap.add_argument("--offset", type=float, default=0.0)
    ap.add_argument("--jobs", type=int, default=8)
    a = ap.parse_args()
    modes = a.modes.split(",")
    snrs = [float(s) for s in a.snr.split(",")]
    tasks = [
        (m, s, k, a.offset) for m in modes for s in snrs for k in range(a.seeds)
    ]
    with ProcessPoolExecutor(a.jobs) as ex:
        results = list(ex.map(run_one, tasks))

    print(f"offset {a.offset:+.0f} Hz | "
          f"SNR in {REF_BW_HZ:.0f} Hz | vis = VIS ok fraction | tim = median "
          f"line-start err (samples) | psnr/oracle vs source image (dB)")
    for m in modes:
        print(f"\n{m}")
        print(f"{'SNR':>6} {'vis':>5} {'tim':>7} {'psnr':>7} {'oracle':>7}")
        for s in snrs:
            rs = [r for r in results if r["mode"] == m and r["snr"] == s]
            vis = np.mean([r["vis"] for r in rs])
            tim = np.nanmedian([r["tim"] for r in rs]) if any(
                np.isfinite(r["tim"]) for r in rs) else float("nan")
            ps = [r["psnr"] if np.isfinite(r["psnr"]) else 0.0 for r in rs]
            orc = np.mean([r["oracle"] for r in rs])
            print(f"{s:>6.1f} {vis:>5.2f} {tim:>7.1f} {np.mean(ps):>7.1f} {orc:>7.1f}")


if __name__ == "__main__":
    main()
