#!/usr/bin/env python3
"""Honest benchmark for the SIGIL-GLYPH symbol layer.

Runs actual encode/decode round-trips and distortion simulations. All numbers
written to benchmark_results.json are measured here — nothing is estimated.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
from pathlib import Path
import sys

import numpy as np
from PIL import Image, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sigil_code as sc
import glyph_symbols as gs


def symbol_recognition_accuracy():
    """Per-symbol classification accuracy under clean/blur/photocopy conditions."""
    proto = sc._glyph_prototypes()
    results = {}
    for name, sigma, gain, bias in (("clean", 0.0, 1.0, 0.0),
                                    ("blur_0.8", 0.8, 1.0, 0.0),
                                    ("blur_1.4_contrast", 1.4, 0.82, 0.06),
                                    ("photocopy", 1.0, 0.70, 0.12)):
        from scipy import ndimage
        degraded = np.stack([
            np.clip(ndimage.gaussian_filter(p, sigma) * gain + bias, 0, 1) for p in proto
        ])
        rec = gs.classify_cells(degraded, proto, confidence_min=0.0)
        correct = sum(r.symbol_id == i for i, r in enumerate(rec))
        results[name] = dict(correct=correct, total=16,
                             accuracy=round(correct / 16, 4),
                             mean_confidence=round(float(np.mean([r.confidence for r in rec])), 3))
    return results


def distortion_suite(page: Image.Image, payload: bytes, label: str, d: Path):
    """Apply realistic print/scan/camera degradations and attempt a full decode."""
    out = {}
    variants = {
        "digital": lambda im: im,
        "print_203dpi_minfilter": lambda im: im.filter(ImageFilter.MinFilter(3)),
        "jpeg_q70": lambda im: _jpeg(im, 70),
        "downscale_1200": lambda im: im.resize((1200, 1200), Image.Resampling.LANCZOS),
        "rotated_8deg": lambda im: im.rotate(8.0, expand=True, fillcolor="white"),
        "blur_then_jpeg": lambda im: _jpeg(im.filter(ImageFilter.GaussianBlur(0.6)), 72),
        "corner_occlusion": lambda im: _occlude(im, 0.10),
        "scratch": lambda im: _scratch(im),
    }
    for name, fn in variants.items():
        t0 = time.perf_counter()
        try:
            tmp = d / f"_v_{label}_{name}.png"
            fn(page.convert("RGB")).save(tmp)
            _, raw, _ = sc.decode_inputs([tmp])
            ok = raw == payload
        except Exception:
            ok = False
        out[f"{label}/{name}"] = dict(decoded=ok, seconds=round(time.perf_counter() - t0, 3))
    return out


def _jpeg(im, q):
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=q)
    return Image.open(buf).convert("RGB")


def _occlude(im, frac):
    im = im.copy()
    a = np.asarray(im).copy()
    h, w = a.shape[:2]
    s = int(min(h, w) * frac)
    a[0:s, 0:s] = 255
    return Image.fromarray(a)


def _scratch(im):
    im = im.copy()
    a = np.asarray(im).copy()
    h, w = a.shape[:2]
    a[h // 3:h // 3 + max(2, h // 120), :] = 255
    return Image.fromarray(a)


def run():
    print("SIGIL-GLYPH benchmark (measured, not estimated)")
    report = {"symbol_recognition": symbol_recognition_accuracy(), "profiles": {}}
    print("  symbol recognition:", report["symbol_recognition"])

    d = Path(tempfile.mkdtemp(prefix="sigil_bench_"))
    payload = os.urandom(2000)
    src = d / "payload.bin"
    src.write_bytes(payload)
    for pname in gs.PROFILE_CHOICES:
        prof = gs.PROFILES[pname]
        out = d / pname
        t0 = time.perf_counter()
        _, man = sc.encode_file(src, out, profile=pname)
        enc_s = round(time.perf_counter() - t0, 3)
        page = Image.open(out / "page_0000.png")
        t0 = time.perf_counter()
        name, raw, st = sc.decode_inputs([out / "page_0000.png"])
        dec_s = round(time.perf_counter() - t0, 3)
        entry = dict(
            glyph_px=prof.cell_px, dpi=prof.dpi, min_print_mm=prof.min_print_mm,
            redundancy_pct=prof.redundancy, header_copies=prof.header_copies,
            grid=man["first_grid"], page_px=man["first_px"],
            encode_s=enc_s, decode_s=dec_s,
            roundtrip_ok=(raw == payload),
            measured_capacity_bytes=man["stream_bytes"],
        )
        entry["distortions"] = distortion_suite(page, payload, pname, d)
        report["profiles"][pname] = entry
        print(f"  {pname}: {entry['page_px']} px, enc {enc_s}s, dec {dec_s}s, "
              f"rt={entry['roundtrip_ok']}")
    fp = Path(__file__).with_name("benchmark_results.json")
    fp.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"Wrote {fp}")
    return report


if __name__ == "__main__":
    run()
