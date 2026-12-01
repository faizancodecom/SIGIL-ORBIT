#!/usr/bin/env python3
"""Measured benchmark for SIGIL 4.0 (chroma4 / chroma8 / mono).

Every number written to benchmark_results.json is produced by an actual test run:
round-trips across all three optical modes, camera distortion, perspective warp,
thermal ink bleed, and Reed-Solomon damage recovery. Nothing is estimated.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sigil_code as sc


def _perspective_warp(im: Image.Image) -> Image.Image:
    w, h = im.size
    src = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float64)
    dst = np.array([
        [w * 0.08, h * 0.04],
        [w * 0.90, h * 0.11],
        [w * 0.96, h * 0.94],
        [w * 0.03, h * 0.88],
    ], dtype=np.float64)
    A, b = [], []
    for (sx, sy), (dx, dy) in zip(src, dst):
        A.append([dx, dy, 1, 0, 0, 0, -sx * dx, -sx * dy])
        b.append(sx)
        A.append([0, 0, 0, dx, dy, 1, -sy * dx, -sy * dy])
        b.append(sy)
    coeffs = np.linalg.solve(np.array(A), np.array(b))
    return im.transform(
        (w, h),
        Image.Transform.PERSPECTIVE,
        coeffs.tolist(),
        resample=Image.Resampling.BILINEAR,
        fillcolor=(245, 245, 245),
    )


def roundtrip_suite():
    d = Path(tempfile.mkdtemp(prefix="sigil4_bench_"))
    out = {}
    payloads = (
        ("url_29b", b"https://sigil.dev/hello-world", "url.txt"),
        ("binary_2kb", os.urandom(2000), "blob.bin"),
        ("text_3kb", ("SIGIL 4.0 benchmark line\n" * 120).encode("utf-8"), "note.txt"),
        ("json_1kb", json.dumps({"items": list(range(120)), "ok": True}).encode("utf-8"), "data.json"),
    )
    for label, payload, name in payloads:
        src = d / name
        src.write_bytes(payload)
        out[label] = {}
        for mode in ("chroma4", "chroma8", "mono"):
            t0 = time.perf_counter()
            paths, man = sc.encode_file(src, d / f"out_{label}_{mode}", mode=mode, ecc="balanced")
            enc_s = time.perf_counter() - t0
            t0 = time.perf_counter()
            _, recovered, stats = sc.decode_inputs(paths)
            dec_s = time.perf_counter() - t0
            out[label][mode] = dict(
                bytes=len(payload),
                exact=recovered == payload,
                grid=man["first_grid"],
                px=man["first_px"],
                bits_per_module=man["bits_per_module"],
                encode_s=round(enc_s, 3),
                decode_s=round(dec_s, 3),
            )
    return out


def camera_and_distortion():
    d = Path(tempfile.mkdtemp(prefix="sigil4_cam_"))
    data = os.urandom(1500)
    src = d / "cam.bin"
    src.write_bytes(data)
    out = {}

    for mode in ("chroma4", "chroma8", "mono"):
        paths, man = sc.encode_file(src, d / f"src_{mode}", mode=mode, ecc="balanced")
        im = Image.open(paths[0]).convert("RGB")
        tw = int(im.width * 0.65)
        rot_im = (
            im.resize((tw, int(im.height * tw / im.width)), Image.Resampling.BILINEAR)
            .rotate(137.0, expand=True, resample=Image.Resampling.BILINEAR, fillcolor="white")
            .filter(ImageFilter.GaussianBlur(0.4))
        )
        fp_rot = d / f"rot137_{mode}.jpg"
        rot_im.save(fp_rot, "JPEG", quality=75)
        t0 = time.perf_counter()
        _, rec_r, st_r = sc.decode_inputs([fp_rot])

        fp_persp = d / f"persp_{mode}.jpg"
        _perspective_warp(im).filter(ImageFilter.GaussianBlur(0.4)).save(fp_persp, "JPEG", quality=78)
        _, rec_p, st_p = sc.decode_inputs([fp_persp])

        out[mode] = dict(
            grid=man["first_grid"],
            px=man["first_px"],
            rot137_065x_jpeg75_exact=rec_r == data,
            rot137_decode_s=st_r["elapsed_s"],
            perspective_jpeg78_exact=rec_p == data,
            perspective_decode_s=st_p["elapsed_s"],
        )

    # Thermal ink-bleed test (mono)
    paths_m, _ = sc.encode_file(src, d / "therm_src", mode="mono", ecc="balanced")
    t_im = (
        Image.open(paths_m[0])
        .convert("L")
        .filter(ImageFilter.MinFilter(3))
        .rotate(7.0, expand=True, resample=Image.Resampling.BILINEAR, fillcolor=255)
        .point(lambda p: 0 if p < 140 else 255)
        .convert("RGB")
    )
    fp_t = d / "thermal.png"
    t_im.save(fp_t)
    _, rec_t, st_t = sc.decode_inputs([fp_t])
    out["mono"]["thermal_bleed_exact"] = rec_t == data
    out["mono"]["thermal_decode_s"] = st_t["elapsed_s"]
    return out


def damage_recovery():
    d = Path(tempfile.mkdtemp(prefix="sigil4_dmg_"))
    data = os.urandom(1600)
    src = d / "damage.bin"
    src.write_bytes(data)
    out = {}

    for ecc_name, cases in (
        ("balanced", (("erased_20pct", 0.20),)),
        ("strong", (("erased_32pct", 0.32),)),
        ("armored", (("erased_40pct", 0.40), ("erased_45pct", 0.45))),
    ):
        paths, man = sc.encode_file(src, d / f"out_{ecc_name}", mode="chroma4", ecc=ecc_name)
        base = np.asarray(Image.open(paths[0]).convert("RGB")).copy()
        res = dict(grid=man["first_grid"], px=man["first_px"], redundancy_pct=man["redundancy_pct"],
                   damage_recovery_pct=man["damage_recovery_pct"])
        for label, frac in cases:
            arr = base.copy()
            x0 = int(arr.shape[1] * (1.0 - frac))
            arr[:, x0:] = 255
            fp = d / f"{ecc_name}_{label}.png"
            Image.fromarray(arr).save(fp)
            try:
                _, recovered, stats = sc.decode_inputs([fp])
                res[label] = dict(
                    exact=recovered == data,
                    clean_blocks=f"{stats['blocks_clean']}/{stats['blocks_total']}",
                    decode_s=stats["elapsed_s"],
                )
            except Exception as exc:
                res[label] = dict(exact=False, error=f"{type(exc).__name__}: {exc}")
        out[ecc_name] = res
    return out


if __name__ == "__main__":
    results = dict(
        format="SIGIL-4.0 (SIGIL-NEXUS)",
        version=sc.__version__,
        roundtrip=roundtrip_suite(),
        camera_and_distortion=camera_and_distortion(),
        damage_recovery=damage_recovery(),
    )
    fp = Path(__file__).resolve().parent / "benchmark_results.json"
    fp.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))
    print("wrote", fp)
