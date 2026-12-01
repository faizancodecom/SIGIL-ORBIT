#!/usr/bin/env python3
"""
SIGIL-ORBIT — one-page printable visual data encoding.

Created by Faizan (FAIZAN DEV).

Default physical layer: bold 1-bit square-module GRID (6 px modules, 4 corner
calibration markers, 5x repeated CRC header). Optional layer: a 16-symbol
visual alphabet (4 bits/glyph) implemented in glyph_symbols.py.

Pipeline: media pre-compression -> framed/CRC container -> zlib/LZMA ->
chunking -> Cauchy GF(2^8) Reed-Solomon + coprime interleaving -> symbols ->
ONE printable black-and-white page. Decoding reverses it and refuses to guess
damaged data: CRC failures become erasures, RS reconstructs them, SHA-256
verifies the original file.

Developer API: encode_bytes(), encode_file(), decode_image(), decode_inputs().

Usage:
    python sigil_code.py selftest
    python sigil_code.py serve [port]
    python sigil_code.py encode <file> [out_dir] [--profile COMPACT|STANDARD|HIGH_RELIABILITY]
    python sigil_code.py decode <files_or_pdf_or_zip...> [-o out_path]
"""

import argparse
import hashlib
import io
import json
import lzma
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
from PIL import Image, ImageDraw, ImageOps
from scipy import ndimage

# One-page posters can be legitimately huge (e.g. 200x200 crests @ 72 px = 14k² px).
Image.MAX_IMAGE_PIXELS = None

# ----------------------------------------------------------------------------
# Constants & Thermal-Safe Geometry Specs
# ----------------------------------------------------------------------------
MAGIC_HDR = b"SO"
GLYPH_PX = 72                       # Bold 72x72 px Thermal-Safe Alignment Crest (4 bytes/glyph) — CAMERA READABLE!
ANCHOR_TL_R = 0.88                  # TL outer bullseye radius in glyph units (fits inside 2x2 corner cutout)
ANCHOR_OUT_R = 0.80                 # TR/BL/BR outer ring radius in glyph units
QUIET_U = 0.40                      # Tight outer quiet zone

INK_BLACK = 0                       # Pure 1-bit thermal black (#000000)
INK_RGB = (0, 0, 0)
LAYER_SLICES = (slice(0, 4), slice(4, 12), slice(12, 28), slice(28, 32))

# Chunk formats aligned strictly to 4 bytes (1 Crest = 4 bytes!)
CHUNK_SPECS = {
    0: (14, 2, 16, 4),    # 4 glyphs  (2x2) -> 14 B data + 2 B CRC16 (tiny payloads)
    1: (30, 2, 32, 8),    # 8 glyphs  (2x4) -> 30 B data + 2 B CRC16 (compact/medium)
    2: (60, 4, 64, 16),   # 16 glyphs (4x4) -> 60 B data + 4 B CRC32 (large payloads)
}
CHUNK_BAND_H = {0: 2, 1: 2, 2: 4}

PAGE_MAX_G = {
    "compact":  14,   # ~14x14 small card — large bold readable symbols
    "balanced": 18,   # ~18x18 balanced — good camera readability
    "large":    24,   # ~24x24 large page — more data, still readable
    "max":      36,   # ~36x36 starting grid — video/large files (grows to fit 1 page)
}
SINGLE_PAGE_MAX_G = 120            # Preferred ceiling for the one code page (keeps crests scannable)
SINGLE_PAGE_HARD_G = 1020          # Absolute ceiling (header 10-bit limit) — never spill to page 2

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".3gp"}
TEXT_EXTS = {".txt", ".md", ".json", ".csv", ".log", ".url", ".xml", ".yaml", ".yml"}


# ----------------------------------------------------------------------------
# Checksums & GF(2^8) Cauchy Reed-Solomon
# ----------------------------------------------------------------------------
def crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def crc16_ccitt(data: bytes) -> int:
    c = 0xFFFF
    for b in data:
        c ^= (b << 8) & 0xFFFF
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if c & 0x8000 else (c << 1) & 0xFFFF
    return c & 0xFFFF


GF8_EXP = np.zeros(512, dtype=np.uint8)
GF8_LOG = np.zeros(256, dtype=np.uint8)
_x = 1
for _i in range(255):
    GF8_EXP[_i] = _x
    GF8_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    GF8_EXP[_i] = GF8_EXP[_i - 255]

GF8_MUL = np.zeros((256, 256), dtype=np.uint8)
for _a in range(1, 256):
    _la = int(GF8_LOG[_a])
    for _b in range(1, 256):
        GF8_MUL[_a, _b] = GF8_EXP[_la + int(GF8_LOG[_b])]

GF8_INV = np.zeros(256, dtype=np.uint8)
for _a in range(1, 256):
    GF8_INV[_a] = GF8_EXP[255 - int(GF8_LOG[_a])]


def cauchy_matrix(k: int, r: int) -> np.ndarray:
    if k + r > 255:
        raise ValueError(f"GF(2^8) block limit exceeded: {k}+{r} > 255")
    i = np.arange(r, dtype=np.int32)[:, None]
    j = np.arange(k, dtype=np.int32)[None, :]
    return GF8_INV[i ^ (r + j)]


def rs_encode_block(chunks: np.ndarray, r: int) -> np.ndarray:
    G = cauchy_matrix(chunks.shape[0], r)
    return np.bitwise_xor.reduce(GF8_MUL[G[:, :, None], chunks[None, :, :]], axis=1)


def rs_decode_block(known: dict, k: int, r: int, dlen: int) -> np.ndarray:
    out = np.zeros((k, dlen), dtype=np.uint8)
    missing, present = [], []
    for j in range(k):
        if j in known:
            out[j] = known[j]
            present.append(j)
        else:
            missing.append(j)
    m = len(missing)
    if m == 0:
        return out
    repairs = [(idx - k, known[idx]) for idx in sorted(known) if idx >= k]
    if len(repairs) < m:
        raise ValueError(f"Needs {m} repair chunks, only {len(repairs)} survived")
    repairs = repairs[:m]
    G = cauchy_matrix(k, r)
    A = np.zeros((m, m), dtype=np.uint8)
    rhs = np.zeros((m, dlen), dtype=np.uint8)
    miss_arr = np.array(missing, dtype=np.int32)
    pres_arr = np.array(present, dtype=np.int32)
    for row_i, (rep_idx, rep_data) in enumerate(repairs):
        c = G[rep_idx]
        rhs[row_i] = rep_data
        if len(pres_arr):
            rhs[row_i] ^= np.bitwise_xor.reduce(GF8_MUL[c[pres_arr, None], out[pres_arr]], axis=0)
        A[row_i] = c[miss_arr]
    for col in range(m):
        piv = next((r_i for r_i in range(col, m) if A[r_i, col]), None)
        if piv is None:
            raise ValueError("Singular Cauchy submatrix")
        if piv != col:
            A[[col, piv]] = A[[piv, col]]
            rhs[[col, piv]] = rhs[[piv, col]]
        inv = int(GF8_INV[A[col, col]])
        if inv != 1:
            A[col] = GF8_MUL[inv, A[col]]
            rhs[col] = GF8_MUL[inv, rhs[col]]
        for r_i in range(m):
            if r_i != col and A[r_i, col]:
                f = int(A[r_i, col])
                A[r_i] ^= GF8_MUL[f, A[col]]
                rhs[r_i] ^= GF8_MUL[f, rhs[col]]
    for i, m_idx in enumerate(missing):
        out[m_idx] = rhs[i]
    return out


def plan_rs_blocks(k_total: int, red_pct: int):
    max_k = min(140, max(32, int(round(240 / (1.0 + red_pct / 100.0)))))
    n_blk = max(1, (k_total + max_k - 1) // max_k)
    base, rem = divmod(k_total, n_blk)
    blocks = []
    for b in range(n_blk):
        kb = base + (1 if b < rem else 0)
        rb = max(1, int(math.ceil(kb * red_pct / 100.0)))
        if kb + rb > 255:
            rb = 255 - kb
        blocks.append((kb, rb))
    return blocks


def coprime_stride(n: int) -> int:
    if n <= 2:
        return 1
    s = max(1, int(round(n * 0.6180339887498949)))
    while math.gcd(s, n) != 1:
        s += 1
        if s >= n:
            return 1
    return s


# ----------------------------------------------------------------------------
# Smart Media Pre-Compression (AVIF Image + FFmpeg Video + LZMA/Zlib Data)
# ----------------------------------------------------------------------------
def _find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for cand in (r"D:\softwares\ffmpeg.exe", r"C:\ffmpeg\bin\ffmpeg.exe"):
        if os.path.isfile(cand):
            return cand
    return None


def compress_image_smart(raw: bytes, orig_name: str, target_bytes: int = 2100):
    try:
        im = Image.open(io.BytesIO(raw))
        if im.mode in ("RGBA", "LA", "PA"):
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            bg.alpha_composite(im.convert("RGBA"))
            im = bg.convert("RGB")
        elif im.mode != "RGB":
            im = im.convert("RGB")
    except Exception:
        return raw, orig_name, False

    w, h = im.size
    best_bytes, best_name = raw, orig_name
    stem = Path(orig_name).stem or "image"
    dim_caps = [None, 1280, 960, 720, 512, 384, 288, 224]
    qualities = [58, 45, 36, 28, 22, 16, 10]

    for cap in dim_caps:
        if cap is not None and max(w, h) <= cap:
            continue
        im_cur = im if cap is None else im.resize(
            (max(1, int(round(w * cap / max(w, h)))), max(1, int(round(h * cap / max(w, h))))),
            Image.Resampling.LANCZOS,
        )
        for q in qualities:
            buf = io.BytesIO()
            try:
                im_cur.save(buf, "AVIF", quality=q, speed=6)
                cand, cname = buf.getvalue(), f"{stem}.avif"
            except Exception:
                buf = io.BytesIO()
                im_cur.save(buf, "WEBP", quality=q, method=6)
                cand, cname = buf.getvalue(), f"{stem}.webp"
            if len(cand) < len(best_bytes):
                best_bytes, best_name = cand, cname
            if len(cand) <= target_bytes:
                return cand, cname, True

    return best_bytes, best_name, best_bytes is not raw


def _probe_video_duration(ffmpeg_exe: str, src_fp: Path) -> float:
    try:
        p = subprocess.run([ffmpeg_exe, "-i", str(src_fp)], capture_output=True, text=True, timeout=15)
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
        if m:
            return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))
    except Exception:
        pass
    return 15.0


def compress_video_smart(raw: bytes, orig_name: str, target_bytes: int = 120000):
    if len(raw) <= target_bytes:
        return raw, orig_name, False
    ff = _find_ffmpeg()
    if not ff:
        return raw, orig_name, False

    stem = Path(orig_name).stem or "video"
    tmp_dir = Path(tempfile.mkdtemp(prefix="sigil_vid_"))
    try:
        in_fp = tmp_dir / Path(orig_name).name
        out_fp = tmp_dir / f"{stem}_compact.mp4"
        in_fp.write_bytes(raw)
        dur = max(1.0, _probe_video_duration(ff, in_fp))
        total_kbps = max(22, min(320, int((target_bytes * 8) / dur / 1000.0 * 0.90)))
        vcodecs = [
            ["-c:v", "h264_mf", "-pix_fmt", "yuv420p"],
            ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"],
            ["-c:v", "mpeg4"],
        ]
        # Escalate from readable to tiny until the whole clip reaches target.
        a24 = ["-c:a", "aac", "-b:a", "24k", "-ac", "1"]
        a16 = ["-c:a", "aac", "-b:a", "16k", "-ar", "16000", "-ac", "1"]
        a8 = ["-c:a", "aac", "-b:a", "8k", "-ar", "8000", "-ac", "1"]
        tiers = [
            (320 if target_bytes <= 220000 else 480, 12 if dur >= 6.0 else 15, a24, total_kbps),
            (240, 8, a16, max(10, int(total_kbps * 0.6))),
            (160, 6, a16, max(7, int(total_kbps * 0.35))),
            (96, 4, a8, 6),
            (64, 3, a8, 4),
        ]
        best = None
        for width_cap, fps_cap, audio_args, kbps in tiers:
            for vc in vcodecs:
                v_args = [*vc, "-b:v", f"{kbps}k"]
                cmd = [
                    ff, "-y", "-i", str(in_fp),
                    "-map", "0:v:0", "-map", "0:a?",
                    "-vf", f"scale='min({width_cap},iw)':-2,fps={fps_cap}",
                    *v_args,
                    *audio_args,
                    "-movflags", "+faststart",
                    str(out_fp),
                ]
                try:
                    subprocess.run(cmd, capture_output=True, timeout=180)
                except Exception:
                    continue
                if not out_fp.exists():
                    continue
                sz = out_fp.stat().st_size
                if not (1000 < sz < len(raw)):
                    continue
                if sz <= target_bytes:
                    return out_fp.read_bytes(), f"{stem}.mp4", True
                if best is None or sz < len(best):
                    best = out_fp.read_bytes()
        if best is not None and len(best) > target_bytes:
            # Final camera-friendly tier: smallest still playable A/V package.
            cmd = [ff, "-y", "-i", str(in_fp), "-map", "0:v:0", "-map", "0:a?",
                   "-vf", "scale='min(48,iw)':-2,fps=2", *vcodecs[0], "-b:v", "3k",
                   *a8, "-movflags", "+faststart", str(out_fp)]
            try:
                subprocess.run(cmd, capture_output=True, timeout=180)
                if out_fp.exists() and 1000 < out_fp.stat().st_size < len(best):
                    best = out_fp.read_bytes()
            except Exception:
                pass
        if best is not None:
            return best, f"{stem}.mp4", True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return raw, orig_name, False


def _smart_compress(payload: bytes):
    n = len(payload)
    if n < 48:
        return payload, 0
    best, cid = payload, 0
    if n <= 25 * 1024 * 1024:
        z = zlib.compress(payload, level=6)
        if len(z) < len(best) * 0.97:
            best, cid = z, 1
        if n <= 2 * 1024 * 1024:
            lz = lzma.compress(payload, preset=3)
            if len(lz) < len(best) * 0.97:
                best, cid = lz, 2
    else:
        sample = payload[:262144]
        if len(zlib.compress(sample, level=3)) < len(sample) * 0.94:
            z = zlib.compress(payload, level=4)
            if len(z) < len(best) * 0.97:
                best, cid = z, 1
    return best, cid


def _smart_decompress(stream: bytes, comp_id: int) -> bytes:
    if comp_id == 0:
        return stream
    if comp_id == 1:
        return zlib.decompress(stream)
    if comp_id == 2:
        return lzma.decompress(stream)
    raise ValueError(f"Unknown compression id {comp_id}")


# ----------------------------------------------------------------------------
# 32-Bit Decoupled Thermal-Grade Alignment Crest & Deconvolution Decoder
# ----------------------------------------------------------------------------
def _build_crest_basis(S: int = GLYPH_PX):
    """
    32-bit (4 FULL BYTES/glyph!) Decoupled 4+8+16+4 Thermal Crest inside SxS cell:
    Leaves 0.15S (~7px) white gap between adjacent cells & wide valleys between layers:
      0..3   : 4 inner quadrant orbs (90 deg, r = 0.13S) — zero center collision!
      4..11  : 8 floating octagon chords (r = 0.255S, trimmed 18%..82%)
      12..27 : 16 outer dial rays (22.5 deg, r = 0.320S .. 0.425S)
      28..31 : 4 corner satellite alignment orbs ((±0.37S, ±0.37S))
    """
    SS = 4
    S4 = S * SS
    cx4 = cy4 = (S4 - 1) / 2.0
    basis = np.zeros((32, S, S), dtype=np.float32)

    dr_in = max(4, int(round(S * 0.060 * SS)))   # inner orb dot radius — bolder at 72px
    st_mid = max(4, int(round(S * 0.068 * SS)))  # octagon chord stroke width
    st_out = max(4, int(round(S * 0.072 * SS)))  # outer ray stroke width — clearly visible

    ri = 0.130 * S4
    for k in range(4):
        a = (k + 0.5) * math.pi / 2.0
        px, py = cx4 + ri * math.cos(a), cy4 + ri * math.sin(a)
        im = Image.new("L", (S4, S4), 0); d = ImageDraw.Draw(im)
        d.ellipse([px - dr_in, py - dr_in, px + dr_in, py + dr_in], fill=255)
        basis[k] = np.asarray(im.resize((S, S), Image.Resampling.BOX), dtype=np.float32) / 255.0

    rv = 0.255 * S4
    v8 = [(cx4 + rv * math.cos(k * math.pi / 4.0), cy4 + rv * math.sin(k * math.pi / 4.0)) for k in range(8)]
    for k in range(8):
        ax, ay = v8[k]; bx, by = v8[(k + 1) % 8]
        p0 = (ax + 0.18 * (bx - ax), ay + 0.18 * (by - ay))
        p1 = (ax + 0.82 * (bx - ax), ay + 0.82 * (by - ay))
        im = Image.new("L", (S4, S4), 0); d = ImageDraw.Draw(im)
        d.line([p0, p1], fill=255, width=st_mid)
        basis[4 + k] = np.asarray(im.resize((S, S), Image.Resampling.BOX), dtype=np.float32) / 255.0

    r2_0, r2_1 = 0.320 * S4, 0.425 * S4
    for k in range(16):
        a = k * math.pi / 8.0
        p0 = (cx4 + r2_0 * math.cos(a), cy4 + r2_0 * math.sin(a))
        p1 = (cx4 + r2_1 * math.cos(a), cy4 + r2_1 * math.sin(a))
        im = Image.new("L", (S4, S4), 0); d = ImageDraw.Draw(im)
        d.line([p0, p1], fill=255, width=st_out)
        basis[12 + k] = np.asarray(im.resize((S, S), Image.Resampling.BOX), dtype=np.float32) / 255.0

    cr = max(4, int(round(S * 0.072 * SS)))   # corner satellite orb radius — bold & clear
    c_off = 0.37 * S4
    for idx, (sx, sy) in enumerate([(-1, -1), (1, -1), (1, 1), (-1, 1)]):
        px, py = cx4 + sx * c_off, cy4 + sy * c_off
        im = Image.new("L", (S4, S4), 0); d = ImageDraw.Draw(im)
        d.ellipse([px - cr, py - cr, px + cr, py + cr], fill=255)
        basis[28 + idx] = np.asarray(im.resize((S, S), Image.Resampling.BOX), dtype=np.float32) / 255.0

    hub = np.zeros((S, S), dtype=bool)
    valid_px = np.ones(S * S, dtype=bool)
    Bv = basis.reshape(32, S * S)
    pinv = np.linalg.solve(Bv @ Bv.T + 0.08 * np.eye(32, dtype=np.float32), Bv)
    return basis, hub.astype(np.float32), valid_px, pinv


CREST_BASIS, CREST_HUB, CREST_VALID_PX, PINV_32 = _build_crest_basis(GLYPH_PX)


# ----------------------------------------------------------------------------
# Deterministic Coordinate Whitening & Flush-Anchor Matrix Layout
# ----------------------------------------------------------------------------
def _cell_whiten_masks(rc_arr: np.ndarray) -> np.ndarray:
    r = rc_arr[:, 0].astype(np.uint64)
    c = rc_arr[:, 1].astype(np.uint64)
    z = (r * np.uint64(0x9E3779B97F4A7C15)) ^ (c * np.uint64(0xBF58476D1CE4E5B9)) ^ np.uint64(0x517CC1B727220A95)
    z = (z ^ (z >> np.uint64(30))) * np.uint64(0xBF58476D1CE4E5B9)
    z = (z ^ (z >> np.uint64(27))) * np.uint64(0x94D049BB133111EB)
    return ((z ^ (z >> np.uint64(31))) & np.uint64(0xFFFFFFFF)).astype(np.uint32)


HDR_WHITEN32 = np.array([0xA53C96E1, 0x39E2B417, 0xC4951F62, 0x6F18D2A4, 0x91D35B4E], dtype=np.uint32)


def orbit_grid_coords(Gx: int, Gy: int, band_h: int = 2):
    """
    Flush-corner grid:
      - 4 Circular Anchors sit cleanly inside the 2x2 corner cutouts (0..1, Gx-2..Gx-1)
      - 5-glyph Header copies (20 B = 16 B metadata + 4 B CRC32) sit right beside anchors!
      - Every remaining cell between anchors holds data seamlessly (zero empty corridors!).
    """
    if Gx < 10 or Gy < 5:
        raise ValueError(f"Orbit grid {Gx}x{Gy} too small (min 10x5)")

    anchor_cells = set()
    for r in (0, 1, Gy - 2, Gy - 1):
        for c in (0, 1, Gx - 2, Gx - 1):
            anchor_cells.add((r, c))

    # Place 5 header glyphs at row 0 & row Gy-1 right beside the 2x2 anchors
    if Gx >= 14:
        copies_rc = [
            [(0, 2 + c) for c in range(5)],
            [(0, Gx - 7 + c) for c in range(5)],
            [(Gy - 1, 2 + c) for c in range(5)],
            [(Gy - 1, Gx - 7 + c) for c in range(5)],
        ]
    else:
        copies_rc = [
            [(0, 2 + c) for c in range(5)],
            [(Gy - 1, Gx - 7 + c) for c in range(5)],
        ]

    reserved = set(anchor_cells) | {rc for grp in copies_rc for rc in grp}
    data_list = []
    for rb in range(0, Gy, band_h):
        cols = range(Gx) if (rb // band_h) % 2 == 0 else range(Gx - 1, -1, -1)
        r_end = min(Gy, rb + band_h)
        for c in cols:
            for r in range(rb, r_end):
                if (r, c) not in reserved:
                    data_list.append((r, c))
    return copies_rc, np.array(data_list, dtype=np.int32)


def rc_to_uv(rc_arr: np.ndarray) -> np.ndarray:
    return np.stack([rc_arr[:, 1].astype(np.float64) + 0.5, rc_arr[:, 0].astype(np.float64) + 0.5], axis=1)


def compute_orbit_grid(need_k: int, chunk_id: int, red_pct: int, max_G: int):
    _, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]

    def _cap(Gx: int, Gy: int) -> int:
        n_res = 16 + (20 if Gx >= 14 else 10)  # 4 x 2x2 corner anchors + 20 or 10 header glyphs
        return (Gx * Gy - n_res) // g_per_chunk

    blks = plan_rs_blocks(need_k, red_pct)
    need_tot = need_k + sum(rb for _, rb in blks)
    need_glyphs = need_tot * g_per_chunk

    if _cap(max_G, max_G) >= need_tot:
        g_try = max(10, int(math.ceil(math.sqrt(need_glyphs + 36))))
        while _cap(g_try, max(5, int(math.ceil((need_glyphs + (36 if g_try >= 14 else 26)) / g_try)))) < need_tot:
            g_try += 1
        Gy = max(5, int(math.ceil((need_glyphs + (36 if g_try >= 14 else 26)) / g_try)))
        while _cap(g_try, Gy) < need_tot:
            Gy += 1
        return g_try, Gy, need_k, sum(rb for _, rb in blks), blks

    avail = _cap(max_G, max_G)
    lo, hi = 1, avail
    best = (1, 1, [(1, 1)])
    while lo <= hi:
        mid = (lo + hi) // 2
        b = plan_rs_blocks(mid, red_pct)
        r_sum = sum(rb for _, rb in b)
        if mid + r_sum <= avail:
            best = (mid, r_sum, b)
            lo = mid + 1
        else:
            hi = mid - 1
    return max_G, max_G, best[0], best[1], best[2]


# ----------------------------------------------------------------------------
# Header & 32-Bit Chunk Packing
# ----------------------------------------------------------------------------
def pack_orbit_header(comp: int, chunk_id: int, red_pct: int,
                      Gx: int, Gy: int, page_idx: int, total_pages: int,
                      page_k: int, file_id: int) -> np.ndarray:
    """Pack 16 B payload + 4 B CRC32 = 20 B = 5 x 32-bit glyphs."""
    flags = (comp & 3) | ((chunk_id & 3) << 2)
    packed_geo = (Gx & 0x3FF) | ((Gy & 0x3FF) << 10) | ((page_k & 0xFFF) << 20)
    h16 = struct.pack("<2sBBIHHI", MAGIC_HDR, flags, red_pct, packed_geo, page_idx, total_pages, file_id)
    h20 = h16 + struct.pack("<I", crc32_bytes(h16))
    vals = np.frombuffer(h20, dtype="<u4").copy()
    return vals ^ HDR_WHITEN32


def unpack_orbit_header(vals32: np.ndarray):
    clean = (vals32.astype(np.uint32) ^ HDR_WHITEN32).astype("<u4")
    b20 = clean.tobytes()
    if b20[:2] != MAGIC_HDR:
        return None
    if crc32_bytes(b20[:16]) != struct.unpack_from("<I", b20, 16)[0]:
        return None
    _, flags, red_pct, packed_geo, page_idx, total_pages, file_id = struct.unpack("<2sBBIHHI", b20[:16])
    return dict(
        comp=flags & 3,
        chunk_id=(flags >> 2) & 3,
        red_pct=red_pct,
        Gx=packed_geo & 0x3FF,
        Gy=(packed_geo >> 10) & 0x3FF,
        page_K=(packed_geo >> 20) & 0xFFF,
        page_index=page_idx,
        total_pages=total_pages,
        file_id=file_id,
    )


def chunks_to_glyph32(chunks: np.ndarray, chunk_id: int) -> np.ndarray:
    n, _ = chunks.shape
    _, clen, _, _ = CHUNK_SPECS[chunk_id]
    crcs = np.empty((n, clen), dtype=np.uint8)
    for i in range(n):
        row = chunks[i].tobytes()
        if clen == 2:
            crcs[i] = np.frombuffer(struct.pack("<H", crc16_ccitt(row)), dtype=np.uint8)
        else:
            crcs[i] = np.frombuffer(struct.pack("<I", crc32_bytes(row)), dtype=np.uint8)
    return np.ascontiguousarray(np.hstack([chunks, crcs]).reshape(-1, 4)).view("<u4").ravel()


def _chunk_crc_ok(row: bytes, dlen: int, clen: int) -> bool:
    if clen == 2:
        return crc16_ccitt(row[:dlen]) == struct.unpack_from("<H", row, dlen)[0]
    return crc32_bytes(row[:dlen]) == struct.unpack_from("<I", row, dlen)[0]


def glyph32_to_valid_chunks(gvals: np.ndarray, n_chunks: int, chunk_id: int) -> dict:
    dlen, clen, ctot, g_per_chunk = CHUNK_SPECS[chunk_id]
    need = n_chunks * g_per_chunk
    raw = np.ascontiguousarray(gvals[:need].astype("<u4")).view(np.uint8).reshape(n_chunks, ctot)
    valid = {}
    for i in range(n_chunks):
        row = raw[i].tobytes()
        if _chunk_crc_ok(row, dlen, clen):
            valid[i] = raw[i, :dlen]
    return valid


def _rescue_soft_chunks(gvals: np.ndarray, weights: np.ndarray, phys_indices: list,
                        chunk_id: int, layer_thrs: np.ndarray) -> dict:
    """Soft-bit Chase-1 fallback for damaged chunks using exact per-layer Otsu thresholds."""
    dlen, clen, ctot, g_per_chunk = CHUNK_SPECS[chunk_id]
    margins = np.abs(weights - layer_thrs[None, :])
    rescued = {}
    for pidx in phys_indices:
        gs = pidx * g_per_chunk
        ge = gs + g_per_chunk
        m_sub = margins[gs:ge]
        order = np.argsort(m_sub, axis=None)
        base_g = gvals[gs:ge].copy()
        for flat_i in order[:10]:
            if float(m_sub.ravel()[flat_i]) >= 0.28:
                break
            g_off, bit_k = divmod(int(flat_i), 32)
            gv = base_g.copy()
            gv[g_off] ^= (np.uint32(1) << np.uint32(bit_k))
            b4 = np.ascontiguousarray(gv.astype("<u4")).view(np.uint8).reshape(ctot)
            if _chunk_crc_ok(b4.tobytes(), dlen, clen):
                rescued[pidx] = b4[:dlen]
                break
    return rescued


# ----------------------------------------------------------------------------
# Pure 1-Bit Thermal Black & White Canvas Rendering + Streaming PDF
# ----------------------------------------------------------------------------
def _anchor_uvs(Gx: int, Gy: int):
    return [(1.0, 1.0), (Gx - 1.0, 1.0), (1.0, Gy - 1.0), (Gx - 1.0, Gy - 1.0)]


def render_orbit_page(Gx: int, Gy: int, hdr_vals32: np.ndarray, data_vals32: np.ndarray, band_h: int = 2) -> np.ndarray:
    S = GLYPH_PX
    pad_px = int(round(QUIET_U * S))
    W = Gx * S + 2 * pad_px
    H = Gy * S + 2 * pad_px

    canvas = np.full((H, W), 255.0, dtype=np.float32)
    copies_rc, d_rc = orbit_grid_coords(Gx, Gy, band_h=band_h)
    n_fill = min(len(data_vals32), len(d_rc))
    shifts32 = np.arange(32, dtype=np.uint32)[None, :]

    if n_fill > 0:
        w_vals = data_vals32[:n_fill] ^ _cell_whiten_masks(d_rc[:n_fill])
        bits32 = ((w_vals[:, None] >> shifts32) & np.uint32(1)).astype(np.float32)
        g_img = np.where(
            np.clip(CREST_HUB[None, :, :] + np.tensordot(bits32, CREST_BASIS, axes=([1], [0])), 0.0, 1.0) > 0.42,
            float(INK_BLACK), 255.0,
        ).astype(np.float32)
        for k in range(n_fill):
            r, c = int(d_rc[k, 0]), int(d_rc[k, 1])
            x0, y0 = pad_px + c * S, pad_px + r * S
            canvas[y0:y0 + S, x0:x0 + S] = g_img[k]

    if n_fill < len(d_rc):
        tail_rc = d_rc[n_fill:]
        idle_vals = np.full(len(tail_rc), 0x0FF00FF0, dtype=np.uint32) ^ _cell_whiten_masks(tail_rc)
        tbits = ((idle_vals[:, None] >> shifts32) & np.uint32(1)).astype(np.float32)
        t_img = np.where(
            np.clip(CREST_HUB[None, :, :] + np.tensordot(tbits, CREST_BASIS, axes=([1], [0])), 0.0, 1.0) > 0.42,
            float(INK_BLACK), 255.0,
        ).astype(np.float32)
        for k in range(len(tail_rc)):
            r, c = int(tail_rc[k, 0]), int(tail_rc[k, 1])
            x0, y0 = pad_px + c * S, pad_px + r * S
            canvas[y0:y0 + S, x0:x0 + S] = t_img[k]

    # Render 5-glyph corner headers edge-to-edge beside anchors
    bits_h = ((hdr_vals32[:, None] >> shifts32) & np.uint32(1)).astype(np.float32)
    h_img = np.where(
        np.clip(CREST_HUB[None, :, :] + np.tensordot(bits_h, CREST_BASIS, axes=([1], [0])), 0.0, 1.0) > 0.42,
        float(INK_BLACK), 255.0,
    ).astype(np.float32)
    for grp in copies_rc:
        for k, (r, c) in enumerate(grp):
            x0, y0 = pad_px + c * S, pad_px + r * S
            canvas[y0:y0 + S, x0:x0 + S] = h_img[k]

    im_rgb = Image.fromarray(canvas.astype(np.uint8), mode="L").convert("RGB")
    dr = ImageDraw.Draw(im_rgb)

    # Flush 2x2 Circular Concentric Bullseyes with wide white moats (never merge under thermal bloom!)
    for idx, (au, av) in enumerate(_anchor_uvs(Gx, Gy)):
        cx = pad_px + au * S
        cy = pad_px + av * S
        if idx == 0:
            r_out, r_mid, r_in = ANCHOR_TL_R * S, 0.54 * S, 0.32 * S
        else:
            r_out, r_mid, r_in = ANCHOR_OUT_R * S, 0.48 * S, 0.22 * S
        dr.ellipse([cx - r_out, cy - r_out, cx + r_out, cy + r_out], fill=INK_RGB)
        dr.ellipse([cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid], fill=(255, 255, 255))
        dr.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], fill=INK_RGB)

    return np.asarray(im_rgb, dtype=np.uint8)


class StreamingPDFWriter:
    def __init__(self, pdf_path: Path):
        self.fp = open(pdf_path, "wb")
        self.fp.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        self.offsets = {}
        self.page_ids = []
        self.next_id = 3

    def _write_obj(self, oid: int, body: bytes):
        self.offsets[oid] = self.fp.tell()
        self.fp.write(f"{oid} 0 obj\n".encode("ascii"))
        self.fp.write(body)
        self.fp.write(b"\nendobj\n")

    def add_rgb_array(self, rgb: np.ndarray):
        h, w, _ = rgb.shape
        raw_rows = np.empty((h, 1 + w * 3), dtype=np.uint8)
        raw_rows[:, 0] = 0
        raw_rows[:, 1:] = rgb.reshape(h, w * 3)
        z = zlib.compress(raw_rows.tobytes(), level=6)

        im_id = self.next_id
        ct_id = self.next_id + 1
        pg_id = self.next_id + 2
        self.next_id += 3

        im_dict = (
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
            f"/DecodeParms << /Predictor 10 /Colors 3 /BitsPerComponent 8 /Columns {w} >> "
            f"/Length {len(z)} >>\nstream\n"
        ).encode("ascii") + z + b"\nendstream"
        self._write_obj(im_id, im_dict)

        pw, ph = w * 0.72, h * 0.72
        ct = f"q {pw:.2f} 0 0 {ph:.2f} 0 0 cm /Im0 Do Q".encode("ascii")
        self._write_obj(ct_id, f"<< /Length {len(ct)} >>\nstream\n".encode("ascii") + ct + b"\nendstream")
        pg_body = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw:.2f} {ph:.2f}] "
            f"/Resources << /XObject << /Im0 {im_id} 0 R >> >> /Contents {ct_id} 0 R >>"
        ).encode("ascii")
        self._write_obj(pg_id, pg_body)
        self.page_ids.append(pg_id)

    def close(self):
        kids = " ".join(f"{pid} 0 R" for pid in self.page_ids)
        self._write_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        self._write_obj(2, f"<< /Type /Pages /Count {len(self.page_ids)} /Kids [{kids}] >>".encode("ascii"))
        xref_pos = self.fp.tell()
        max_id = self.next_id - 1
        self.fp.write(f"xref\n0 {max_id + 1}\n0000000000 65535 f \n".encode("ascii"))
        for oid in range(1, max_id + 1):
            self.fp.write(f"{self.offsets[oid]:010d} 00000 n \n".encode("ascii"))
        self.fp.write(f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
        self.fp.close()


def extract_pdf_images(pdf_path: Path) -> list:
    data = pdf_path.read_bytes()
    imgs = []
    pos = 0
    while True:
        st_idx = data.find(b"stream", pos)
        if st_idx < 0:
            break
        obj_start = data.rfind(b"obj", max(0, st_idx - 800), st_idx)
        hdr_start = obj_start if obj_start >= 0 else data.rfind(b"<<", max(0, st_idx - 800), st_idx)
        if hdr_start < 0:
            pos = st_idx + 6
            continue
        hdr_b = data[hdr_start:st_idx]
        if b"/Subtype /Image" not in hdr_b:
            pos = st_idx + 6
            continue
        stream_start = st_idx + 6
        if data[stream_start:stream_start + 2] == b"\r\n":
            stream_start += 2
        elif data[stream_start:stream_start + 1] in (b"\r", b"\n"):
            stream_start += 1
        hdr = hdr_b.decode("latin1", errors="ignore")
        wm = re.search(r"/Width\s+(\d+)", hdr)
        hm = re.search(r"/Height\s+(\d+)", hdr)
        lm = re.search(r"/Length\s+(\d+)", hdr)
        if not (wm and hm and lm):
            pos = stream_start
            continue
        w, h, slen = int(wm.group(1)), int(hm.group(1)), int(lm.group(1))
        raw_stream = data[stream_start:stream_start + slen]
        pos = stream_start + slen
        if b"/DCTDecode" in hdr_b:
            imgs.append(Image.open(io.BytesIO(raw_stream)).convert("RGB"))
            continue
        if b"/FlateDecode" not in hdr_b:
            continue
        dec = zlib.decompress(raw_stream)
        cs = re.search(r"/ColorSpace\s+/(\w+)", hdr)
        n_comp = 1 if (cs and cs.group(1) == "DeviceGray") else 3
        pm = re.search(r"/Predictor\s+(\d+)", hdr)
        pred = int(pm.group(1)) if pm else 1
        row_bytes = w * n_comp
        if pred >= 10:
            arr = np.frombuffer(dec, dtype=np.uint8, count=h * (1 + row_bytes)).reshape(h, 1 + row_bytes)
            ftype = arr[:, 0]
            pix = arr[:, 1:].copy()
            if np.any(ftype != 0):
                recon = pix.astype(np.int32)
                for r in range(h):
                    ft = ftype[r]
                    if ft == 1:
                        for c in range(n_comp, row_bytes):
                            recon[r, c] = (recon[r, c] + recon[r, c - n_comp]) & 0xFF
                    elif ft == 2 and r > 0:
                        recon[r] = (recon[r] + recon[r - 1]) & 0xFF
                pix = recon.astype(np.uint8)
        else:
            pix = np.frombuffer(dec, dtype=np.uint8, count=h * row_bytes).reshape(h, row_bytes)
        mode = "L" if n_comp == 1 else "RGB"
        imgs.append(Image.fromarray(pix.reshape(h, w) if n_comp == 1 else pix.reshape(h, w, 3), mode=mode).convert("RGB"))
    return imgs


# ----------------------------------------------------------------------------
# GRID — bold square-module pattern (phone-camera friendly, 6 px modules)
# ----------------------------------------------------------------------------
MODULE_PX = 6                    # bold solid 6x6 px modules + 1px ink spread survive camera blur
INK_SPREAD = 0                   # 6px modules alone are bold; no bleed into white neighbours
MARKER_MOD = 12                  # larger 12x12 module concentric-square corner markers (camera robust)
MARKER_MOAT = 4                  # white moat (modules) so blur/ink-spread never fuses marker with data
GRID_MARGIN_MOD = 3
HEADER_WORDS = 5
HEADER_COPIES = 5                # 5x repeated header → majority vote repairs damaged geometry
GRID_PREFERRED_N = 140           # ~840 px poster — normal phone camera can capture it
GRID_HARD_N = 1000               # absolute ceiling for non-media payloads

_SH32 = np.arange(32, dtype=np.uint32)[None, :]
_POW32 = (np.uint32(1) << _SH32)


def _words_to_bits(words: np.ndarray) -> np.ndarray:
    w = np.asarray(words, dtype=np.uint32)
    return ((w[:, None] >> _SH32) & np.uint32(1)).astype(np.uint8).ravel()


def _bits_to_words(bits: np.ndarray) -> np.ndarray:
    n = len(bits) // 32
    b = bits[:n * 32].reshape(n, 32).astype(np.uint32)
    return (b * _POW32).sum(axis=1).astype(np.uint32)


def _grid_module_order(Nx: int, Ny: int):
    moat = MARKER_MOD + MARKER_MOAT
    for r in range(Ny):
        for c in range(Nx):
            corner = (r < moat or r >= Ny - moat) and (c < moat or c >= Nx - moat)
            if not corner:
                yield r, c


def _grid_capacity_words(N: int) -> int:
    total = N * N - 4 * (MARKER_MOD + MARKER_MOAT) * (MARKER_MOD + MARKER_MOAT)
    return max(0, total - HEADER_WORDS * 32 * HEADER_COPIES) // 32


def _grid_max_stream(N: int, chunk_id: int, red_pct: int) -> int:
    dlen, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]
    avail = _grid_capacity_words(N) // g_per_chunk
    lo, hi, best = 1, max(1, avail), 1
    while lo <= hi:
        mid = (lo + hi) // 2
        blks = plan_rs_blocks(mid, red_pct)
        if mid + sum(rb for _, rb in blks) <= avail:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return best * dlen


def _grid_render(N: int, hdr_words: np.ndarray, data_words: np.ndarray) -> np.ndarray:
    M = MODULE_PX
    pad = GRID_MARGIN_MOD * M
    W = H = N * M + 2 * pad
    canvas = np.full((H, W), 255, dtype=np.uint8)
    bits = np.concatenate([np.tile(_words_to_bits(hdr_words), HEADER_COPIES),
                           _words_to_bits(data_words)])
    for (r, c), bit in zip(_grid_module_order(N, N), bits):
        if bit:
            y0, x0 = pad + r * M, pad + c * M
            canvas[y0:y0 + M, x0:x0 + M] = INK_BLACK
    for r0, c0 in ((0, 0), (0, N - MARKER_MOD), (N - MARKER_MOD, 0), (N - MARKER_MOD, N - MARKER_MOD)):
        y0, x0 = pad + r0 * M, pad + c0 * M
        s = MARKER_MOD * M
        canvas[y0:y0 + s, x0:x0 + s] = INK_BLACK
        ring = 2 * M
        core = max(M, (MARKER_MOD - 8) * M)
        canvas[y0 + ring:y0 + s - ring, x0 + ring:x0 + s - ring] = 255
        cc = (s - core) // 2
        canvas[y0 + cc:y0 + cc + core, x0 + cc:x0 + cc + core] = INK_BLACK
    if INK_SPREAD:
        ink = ndimage.binary_dilation(canvas < 128, iterations=INK_SPREAD)
        canvas[ink] = INK_BLACK
    return np.dstack([canvas, canvas, canvas])


def _ink_threshold(vals: np.ndarray) -> float:
    """Widest internal gap between the two ink modes (robust to camera/thermal bloom skew)."""
    v = np.sort(np.asarray(vals, dtype=np.float32).ravel())
    if v.size < 24:
        return 0.77
    lo = int(v.size * 0.35)
    hi = max(int(v.size * 0.60), lo + 2)
    gaps = np.diff(v[lo:hi])
    k = int(np.argmax(gaps)) + lo
    return float(np.clip((v[k] + v[k + 1]) * 0.5, 0.25, 0.98))


def _find_grid_markers(gray: np.ndarray, thr: float = None, min_px: int = 8,
                       fill_lo: float = 0.62, fill_hi: float = 0.92,
                       prefer_large: bool = False):
    h, w = gray.shape
    if thr is None:
        thr = (float(np.percentile(gray, 2)) + float(np.percentile(gray, 98))) * 0.5
    sb = gray < thr
    lab, n = ndimage.label(sb, structure=np.ones((3, 3), dtype=bool))
    if n < 4:
        raise ValueError("GRID markers not found")
    cands = []
    for i, sl in enumerate(ndimage.find_objects(lab), start=1):
        if sl is None:
            continue
        yy, xx = sl
        bh, bw = yy.stop - yy.start, xx.stop - xx.start
        if bw < min_px or bh < min_px or not (0.5 <= bw / bh <= 2.0):
            continue
        if bw * bh > 0.02 * h * w:  # markers are small; data blobs are not
            continue
        comp = lab[sl] == i
        if not (fill_lo <= comp.sum() / float(bw * bh) <= fill_hi):
            continue
        ys, xs = np.nonzero(comp)
        cands.append(dict(x=float(xs.mean()) + xx.start, y=float(ys.mean()) + yy.start,
                          bw=bw, bh=bh))
    if len(cands) < 4:
        raise ValueError(f"Only {len(cands)} GRID marker candidates")
    picked = []
    reach = 0.30 * max(h, w)
    for cx, cy in ((0, 0), (w, 0), (0, h), (w, h)):
        near = [c for c in cands if math.hypot(c["x"] - cx, c["y"] - cy) <= reach] or cands
        if prefer_large:
            p = min(near, key=lambda c: (-c["bw"], (c["x"] - cx) ** 2 + (c["y"] - cy) ** 2))
        else:
            p = min(near, key=lambda c: (c["x"] - cx) ** 2 + (c["y"] - cy) ** 2)
        picked.append(p)
        cands.remove(p)
    # A heavily rotated/blurred corner can fuse with data and be replaced by a
    # small stray blob — infer that corner from the other three (parallelogram).
    sizes = np.array([c["bw"] for c in picked], dtype=np.float32)
    med = float(np.median(sizes))
    bad = int(np.argmax(np.abs(sizes - med)))
    if sizes[bad] < 0.72 * med or sizes[bad] > 1.45 * med:
        good = [picked[i] for i in range(4) if i != bad]
        X = {i: np.array([p["x"], p["y"]]) for i, p in zip([j for j in range(4) if j != bad], good)}
        if bad == 0:
            pos = X[1] + X[2] - X[3]
        elif bad == 1:
            pos = X[0] + X[3] - X[2]
        elif bad == 2:
            pos = X[0] + X[3] - X[1]
        else:
            pos = X[1] + X[2] - X[0]
        picked[bad] = dict(x=float(pos[0]), y=float(pos[1]), bw=med * MARKER_MOD, bh=med * MARKER_MOD)
    tl, tr, bl, br = picked
    S = float(np.median([c["bw"] for c in picked])) / MARKER_MOD
    return tl, tr, bl, br, S


def _grid_homography(tl, tr, bl, br, N: int) -> np.ndarray:
    h = MARKER_MOD * 0.5
    a, b = h / N, (N - h) / N
    uv = [(a, a), (b, a), (a, b), (b, b)]
    return _solve_homography([
        (uv[0][0], uv[0][1], tl["x"], tl["y"]),
        (uv[1][0], uv[1][1], tr["x"], tr["y"]),
        (uv[2][0], uv[2][1], bl["x"], bl["y"]),
        (uv[3][0], uv[3][1], br["x"], br["y"]),
    ])


def _sample_grid_modules(gray: np.ndarray, H: np.ndarray, uv: np.ndarray,
                         bg: float, fg: float, k: int = 5, step: float = 1.0) -> np.ndarray:
    offs = (np.arange(k, dtype=np.float64) - (k - 1) / 2.0) / k * step
    oy, ox = np.meshgrid(offs, offs, indexing="ij")
    ox, oy = ox.ravel()[None, :], oy.ravel()[None, :]
    u = np.asarray(uv)[:, 0:1] + ox
    v = np.asarray(uv)[:, 1:2] + oy
    den = H[6] * u + H[7] * v + 1.0
    px = np.clip((H[0] * u + H[1] * v + H[2]) / den, 0.0, gray.shape[1] - 1.001)
    py = np.clip((H[3] * u + H[4] * v + H[5]) / den, 0.0, gray.shape[0] - 1.001)
    x0, y0 = np.floor(px).astype(np.int32), np.floor(py).astype(np.int32)
    fx, fy = (px - x0).astype(np.float32), (py - y0).astype(np.float32)
    vals = (gray[y0, x0] * (1 - fx) * (1 - fy) + gray[y0, x0 + 1] * fx * (1 - fy)
            + gray[y0 + 1, x0] * (1 - fx) * fy + gray[y0 + 1, x0 + 1] * fx * fy).mean(axis=1)
    return np.clip((bg - vals) / max(bg - fg, 24.0), 0.0, 1.0).astype(np.float32)


def _find_camera_markers(gray: np.ndarray, fg: float, bg: float):
    """Locate the four calibration markers with multiple threshold strategies."""
    local = ndimage.uniform_filter(gray, size=max(31, int(min(gray.shape) * 0.06)) | 1)
    local_norm = np.clip(128 + (gray - local) * 2.0, 0, 255)
    attempts = (
        ((fg + bg) * 0.5, 0.48, 0.92),
        (_otsu_threshold(gray), 0.45, 0.94),
        ((fg + bg) * 0.42, 0.42, 0.95),
        ((fg + bg) * 0.58, 0.45, 0.94),
        (128.0, 0.42, 0.95),
    )
    last = None
    best = None
    for source in (gray, local_norm):
        for thr, lo, hi in attempts:
            try:
                found = _find_grid_markers(source, thr, fill_lo=lo, fill_hi=hi, prefer_large=True)
                sizes = np.array([c["bw"] for c in found[:4]], dtype=np.float32)
                dist = np.mean([math.hypot(c["x"] - cx, c["y"] - cy)
                                for c, (cx, cy) in zip(found[:4],
                                    ((0, 0), (gray.shape[1], 0), (0, gray.shape[0]),
                                     (gray.shape[1], gray.shape[0])))])
                score = float(np.median(sizes) - 2.0 * np.std(sizes) - 0.05 * dist)
                if best is None or score > best[0]:
                    best = (score, found)
            except Exception as e:
                last = e
    if best is not None:
        return best[1]
    raise last


def _decode_grid_page(img: Image.Image):
    img = ImageOps.exif_transpose(img)
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    fg, bg = float(np.percentile(gray, 2)), float(np.percentile(gray, 98))
    tl, tr, bl, br, _ = _find_camera_markers(gray, fg, bg)
    d_top = math.hypot(tr["x"] - tl["x"], tr["y"] - tl["y"])
    d_left = math.hypot(bl["x"] - tl["x"], bl["y"] - tl["y"])
    d = (d_top + d_left) * 0.5
    # Marker bbox is unreliable after camera blur (its ring erodes to the core),
    # so search a wide module-count range using only one cheap header copy.
    n_lo = max(20, int(d / 30.0))
    n_hi = min(GRID_HARD_N, int(d * 1.6))
    info, H, order, N = None, None, None, None
    for n_try in range(n_lo, n_hi + 1):
        h_try = _grid_homography(tl, tr, bl, br, n_try)
        ord_try = list(_grid_module_order(n_try, n_try))
        hrc = np.array(ord_try[:HEADER_WORDS * 32 * HEADER_COPIES], dtype=np.int32)
        if hrc.ndim != 2 or len(hrc) < HEADER_WORDS * 32 * HEADER_COPIES:
            continue
        uv = np.stack([(hrc[:, 1] + 0.5) / n_try, (hrc[:, 0] + 0.5) / n_try], axis=1)
        ink = _sample_grid_modules(gray, h_try, uv, bg, fg, step=1.0 / n_try).reshape(HEADER_COPIES, -1)
        for tv in (0.50, 0.60, 0.70, 0.78, 0.84, 0.88, 0.92, 0.96, _ink_threshold(ink)):
            votes = (ink > tv).sum(axis=0)
            cand = unpack_orbit_header(_bits_to_words((votes > HEADER_COPIES // 2).astype(np.uint8)))
            if cand is not None and cand["Gx"] == n_try and cand["Gy"] == n_try:
                info, H, order, N = cand, h_try, ord_try, n_try
                break
        if info is not None:
            break
    if info is None:
        raise ValueError("GRID header not found or corrupted")

    dlen, clen, ctot, g_per_chunk = CHUNK_SPECS[info["chunk_id"]]
    blks = plan_rs_blocks(info["page_K"], info["red_pct"])
    n_used = info["page_K"] + sum(rb for _, rb in blks)
    n_words = n_used * g_per_chunk
    d_rc = np.array(order[HEADER_WORDS * 32 * HEADER_COPIES:], dtype=np.int32)[:n_words * 32]
    uv = np.stack([(d_rc[:, 1] + 0.5) / N, (d_rc[:, 0] + 0.5) / N], axis=1)
    weights = _sample_grid_modules(gray, H, uv, bg, fg, step=1.0 / N).reshape(n_words, 32)
    thresholds = (0.50, 0.60, 0.70, 0.78, 0.84, 0.88, 0.92, 0.96, _ink_threshold(weights))
    last_err = None
    for dthr in thresholds:
        try:
            gvals = _bits_to_words((weights > dthr).astype(np.uint8).ravel())
            phys_valid = glyph32_to_valid_chunks(gvals, n_used, info["chunk_id"])
            stride = coprime_stride(n_used)
            perm_phys = (np.arange(n_used, dtype=np.int64) * stride) % n_used
            inv_map = np.empty(n_used, dtype=np.int32)
            inv_map[perm_phys] = np.arange(n_used, dtype=np.int64)
            logical_valid = {int(inv_map[k]): v for k, v in phys_valid.items()}

            src_out, src_off, par_off = [], 0, info["page_K"]
            for kb, rb in blks:
                blk_known, blk_map = {}, []
                for j in range(kb):
                    lg = src_off + j
                    blk_map.append((j, lg))
                    if lg in logical_valid:
                        blk_known[j] = logical_valid[lg]
                for j in range(rb):
                    lg = par_off + j
                    blk_map.append((kb + j, lg))
                    if lg in logical_valid:
                        blk_known[kb + j] = logical_valid[lg]
                try:
                    src_out.append(rs_decode_block(blk_known, kb, rb, dlen))
                except ValueError:
                    miss = [int(perm_phys[lg]) for bj, lg in blk_map if bj not in blk_known]
                    rescued = _rescue_soft_chunks(gvals, weights, miss, info["chunk_id"],
                                                  np.full(32, dthr, np.float32))
                    for bj, lg in blk_map:
                        pidx = int(perm_phys[lg])
                        if pidx in rescued:
                            blk_known[bj] = rescued[pidx]
                            phys_valid[pidx] = rescued[pidx]
                    src_out.append(rs_decode_block(blk_known, kb, rb, dlen))
                src_off += kb
                par_off += rb
            return info, np.vstack(src_out).tobytes(), len(phys_valid), n_used
        except ValueError as e:
            last_err = e
    raise last_err


# ----------------------------------------------------------------------------
# SIGIL-GLYPH physical layer — 16 printable symbols, 4 bits per glyph
# ----------------------------------------------------------------------------
import glyph_symbols as _gs  # structured symbol dictionary (independent module)

GLYPH_PROFILE = "STANDARD"   # overridden by --profile / UI


def _glyph_profile(name: str = None):
    return _gs.PROFILES.get(name or GLYPH_PROFILE, _gs.PROFILES[GLYPH_PROFILE])


def _glyph_order(N: int, prof):
    return list(_gs.symbol_order(N, prof.marker_side, prof.moat))


def _glyph_capacity_words(N: int, prof) -> int:
    order = _glyph_order(N, prof)
    return max(0, len(order) - 40 * prof.header_copies) // 8


def _glyph_max_stream(N: int, chunk_id: int, red_pct: int, prof) -> int:
    dlen, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]
    avail = _glyph_capacity_words(N, prof) // g_per_chunk
    lo, hi, best = 1, max(1, avail), 1
    while lo <= hi:
        mid = (lo + hi) // 2
        blks = plan_rs_blocks(mid, red_pct)
        if mid + sum(rb for _, rb in blks) <= avail:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return best * dlen


def _glyph_render(N: int, hdr_words: np.ndarray, data_words: np.ndarray, prof) -> np.ndarray:
    bits = np.concatenate([np.tile(_words_to_bits(hdr_words), prof.header_copies),
                           _words_to_bits(data_words)])
    if len(bits) % _gs.BITS_PER_SYMBOL:
        bits = np.concatenate([bits, np.zeros((-len(bits)) % _gs.BITS_PER_SYMBOL, dtype=np.uint8)])
    symbols = _gs.bits_to_symbols(bits)
    order = _glyph_order(N, prof)
    return _gs.render_symbol_page(N, prof.cell_px, order[:len(symbols)], symbols,
                                  prof.marker_side, prof.moat, prof.margin_cells)


def _glyph_homography(tl, tr, bl, br, N: int, prof) -> np.ndarray:
    a = (prof.marker_side * 0.5) / N
    b = (N - prof.marker_side * 0.5) / N
    return _solve_homography([
        (a, a, tl["x"], tl["y"]), (b, a, tr["x"], tr["y"]),
        (a, b, bl["x"], bl["y"]), (b, b, br["x"], br["y"]),
    ])


def _sample_symbol_cells(gray: np.ndarray, H: np.ndarray, uv: np.ndarray,
                         bg: float, fg: float, n: int, k: int = 12) -> np.ndarray:
    """Bilinearly sample k x k ink maps, one per glyph cell centre."""
    offs = (np.arange(k, dtype=np.float64) - (k - 1) / 2.0) / k * (1.0 / n)
    oy, ox = np.meshgrid(offs, offs, indexing="ij")
    ox, oy = ox.ravel()[None, :], oy.ravel()[None, :]
    u = np.asarray(uv)[:, 0:1] + ox
    v = np.asarray(uv)[:, 1:2] + oy
    den = H[6] * u + H[7] * v + 1.0
    px = np.clip((H[0] * u + H[1] * v + H[2]) / den, 0.0, gray.shape[1] - 1.001)
    py = np.clip((H[3] * u + H[4] * v + H[5]) / den, 0.0, gray.shape[0] - 1.001)
    x0, y0 = np.floor(px).astype(np.int32), np.floor(py).astype(np.int32)
    fx, fy = px - x0, py - y0
    vals = (gray[y0, x0] * (1 - fx) * (1 - fy) + gray[y0, x0 + 1] * fx * (1 - fy)
            + gray[y0 + 1, x0] * (1 - fx) * fy + gray[y0 + 1, x0 + 1] * fx * fy)
    ink = np.clip((bg - vals) / max(bg - fg, 24.0), 0.0, 1.0)
    return ink.reshape(-1, k, k).astype(np.float32)


def _glyph_prototypes(k: int = 12):
    small = []
    for i in range(16):
        im = Image.fromarray(_gs.render_glyph(i, 18))
        small.append(1.0 - np.asarray(im.resize((k, k), Image.Resampling.BILINEAR), dtype=np.float32) / 255.0)
    return np.stack(small)


def _decode_glyph_page(img: Image.Image, prof):
    img = ImageOps.exif_transpose(img)
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    fg, bg = float(np.percentile(gray, 2)), float(np.percentile(gray, 98))
    tl, tr, bl, br, _ = _find_grid_markers(gray, (fg + bg) * 0.5,
                                           min_px=max(8, int(prof.cell_px * 0.45)),
                                           fill_lo=0.70, fill_hi=1.0, prefer_large=True)
    d = 0.5 * (math.hypot(tr["x"] - tl["x"], tr["y"] - tl["y"])
               + math.hypot(bl["x"] - tl["x"], bl["y"] - tl["y"]))
    proto = _glyph_prototypes()
    mbw = float(np.median([c["bw"] for c in (tl, tr, bl, br)]))
    n_center = int(round(d / max(1.0, mbw / prof.marker_side) + prof.marker_side))
    n_lo = max(20, n_center - 8)
    n_hi = min(1000, n_center + 8)
    info, H, order, N = None, None, None, None
    for n_try in range(n_lo, n_hi + 1):
        h_try = _glyph_homography(tl, tr, bl, br, n_try, prof)
        ord_try = _glyph_order(n_try, prof)
        hsym = ord_try[:40 * prof.header_copies]
        uv = np.array([[(c + 0.5) / n_try, (r + 0.5) / n_try] for r, c in hsym])
        cells = _sample_symbol_cells(gray, h_try, uv, bg, fg, n_try)

        def _check(v):
            c = unpack_orbit_header(_bits_to_words(_gs.symbols_to_bits(v)))
            return c if (c is not None and c["Gx"] == n_try and c["Gy"] == n_try) else None

        cand = None
        for thr in (None, 0.40, 0.55, 0.70, 0.82):
            rec = _gs.classify_cells(cells, proto, binarize=thr)
            per_copy = np.array([[rec[j * 40 + i].symbol_id for i in range(40)]
                                 for j in range(prof.header_copies)], dtype=np.uint8)
            voted = np.zeros(40, dtype=np.uint8)
            for i in range(40):
                vals, cnt = np.unique(per_copy[:, i], return_counts=True)
                voted[i] = vals[np.argmax(cnt)]
            cand = _check(voted)
            if cand is None:
                # Single-symbol substitution repair for disagreeing copies.
                for i in range(40):
                    vals, cnt = np.unique(per_copy[:, i], return_counts=True)
                    if len(vals) < 2 or cnt.max() - cnt[np.argsort(cnt)[-2]] > 1:
                        continue
                    alt = vals[np.argsort(cnt)[-2]]
                    v = voted.copy()
                    v[i] = alt
                    cand = _check(v)
                    if cand is not None:
                        break
            if cand is not None:
                break
        if cand is not None:
            info, H, order, N = cand, h_try, ord_try, n_try
            break
    if info is None:
        raise ValueError("GLYPH header not found or corrupted")

    cid, red_pct, page_k = info["chunk_id"], info["red_pct"], info["page_K"]
    blks = plan_rs_blocks(page_k, red_pct)
    n_used = page_k + sum(rb for _, rb in blks)
    n_words = n_used * CHUNK_SPECS[cid][3]
    n_sym = n_words * 8
    drc = order[40 * prof.header_copies:][:n_sym]
    uv = np.array([[(c + 0.5) / N, (r + 0.5) / N] for r, c in drc])
    cells = _sample_symbol_cells(gray, H, uv, bg, fg, N)
    rec = _gs.classify_cells(cells, proto)
    ids = np.array([r.symbol_id for r in rec], dtype=np.uint8)
    conf = np.array([r.confidence for r in rec], dtype=np.float32)
    gvals = _bits_to_words(_gs.symbols_to_bits(ids))
    phys_valid = glyph32_to_valid_chunks(gvals, n_used, cid)
    stride = coprime_stride(n_used)
    perm_phys = (np.arange(n_used, dtype=np.int64) * stride) % n_used
    inv_map = np.empty(n_used, dtype=np.int32)
    inv_map[perm_phys] = np.arange(n_used, dtype=np.int64)
    logical_valid = {int(inv_map[k]): v for k, v in phys_valid.items()}

    src_out, src_off, par_off = [], 0, page_k
    dlen = CHUNK_SPECS[cid][0]
    for kb, rb in blks:
        known, blk_map = {}, []
        for j in range(kb):
            lg = src_off + j
            blk_map.append((j, lg))
            if lg in logical_valid:
                known[j] = logical_valid[lg]
        for j in range(rb):
            lg = par_off + j
            blk_map.append((kb + j, lg))
            if lg in logical_valid:
                known[kb + j] = logical_valid[lg]
        try:
            src_out.append(rs_decode_block(known, kb, rb, dlen))
        except ValueError:
            miss = [int(perm_phys[lg]) for bj, lg in blk_map if bj not in known]
            rescued = _rescue_soft_chunks(gvals, conf.reshape(-1, 32), miss, cid,
                                          np.full(32, 0.025, np.float32))
            for bj, lg in blk_map:
                pidx = int(perm_phys[lg])
                if pidx in rescued:
                    known[bj] = rescued[pidx]
                    phys_valid[pidx] = rescued[pidx]
            src_out.append(rs_decode_block(known, kb, rb, dlen))
        src_off += kb
        par_off += rb
    return info, np.vstack(src_out).tobytes(), len(phys_valid), n_used


# ----------------------------------------------------------------------------
# Encode Pipeline
# ----------------------------------------------------------------------------
def _single_page_max_stream(max_G: int, chunk_id: int, red_pct: int) -> int:
    dlen, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]
    n_res = 16 + (20 if max_G >= 14 else 10)
    avail = (max_G * max_G - n_res) // g_per_chunk
    lo, hi = 1, max(1, avail)
    best_k = 1
    while lo <= hi:
        mid = (lo + hi) // 2
        blks = plan_rs_blocks(mid, red_pct)
        if mid + sum(rb for _, rb in blks) <= avail:
            best_k = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best_k * dlen


def encode_file(src_path: Path, out_dir: Path, page_size: str = "balanced",
                redundancy: float = 0.35, compress_images: bool = True,
                img_target_bytes: int = 2100, vid_target_bytes: int = 120000,
                progress_cb=None, make_pdf: bool = True, make_zip: bool = True,
                profile: str = None):
    """
    Encode one file onto exactly one black-and-white page.

    Pipeline: media pre-compression -> framing/CRC -> zlib/LZMA -> chunking ->
    Cauchy Reed-Solomon + coprime interleaving -> physical symbols -> render.

    `profile=None` uses the camera-optimised 1-bit GRID layer. Pass
    COMPACT/STANDARD/HIGH_RELIABILITY for the 16-symbol glyph language.
    Returns (page_paths, manifest); the manifest includes the SHA-256 of the
    stored payload and is hard-limited to one page.
    """
    src_path = Path(src_path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    max_G = PAGE_MAX_G.get(page_size, PAGE_MAX_G["balanced"])
    red_pct = max(5, min(65, int(round(redundancy * 100))))
    use_glyph = profile is not None
    prof = _glyph_profile(profile) if use_glyph else None
    if profile:
        red_pct = max(5, min(65, int(round(prof.redundancy * 100))))

    raw_orig = src_path.read_bytes()
    orig_bytes = len(raw_orig)
    stored_name = src_path.name
    media_compressed = False
    suf = src_path.suffix.lower()
    is_image = suf in IMAGE_EXTS
    is_video = suf in VIDEO_EXTS

    raw = raw_orig
    if compress_images and is_image and len(raw) > 900:
        # Keep default AVIF target within the preferred one-page poster grid.
        est_budget = _single_page_max_stream(SINGLE_PAGE_MAX_G, 1, red_pct) - 48
        eff_target = img_target_bytes if img_target_bytes > 2100 else min(img_target_bytes, max(600, est_budget))
        raw, stored_name, media_compressed = compress_image_smart(raw, src_path.name, target_bytes=eff_target)

    def _pack_stream(data: bytes, name: str):
        crc = crc32_bytes(data)
        nb = name.encode("utf-8")[:240]
        container = struct.pack("<H", len(nb)) + nb + struct.pack("<QI", len(data), crc) + data
        comp, cid = _smart_compress(container)
        return struct.pack("<I", len(comp)) + comp, cid, crc

    def _chunk_id_for(st: bytes) -> int:
        if len(st) <= 1200:
            return 0
        if len(st) <= 12000:
            return 1
        return 2

    stream, comp_id, raw_crc = _pack_stream(raw, stored_name)
    chunk_id = _chunk_id_for(stream)
    stream_len = len(stream)
    file_id = crc32_bytes(stream)

    # Videos: squeeze until the whole clip fits the preferred one-page GRID.
    if compress_images and is_video and len(raw_orig) > vid_target_bytes:
        cap = _glyph_max_stream(GRID_PREFERRED_N, 2, red_pct, prof) if use_glyph else _grid_max_stream(GRID_PREFERRED_N, 2, red_pct)
        fit_target = min(vid_target_bytes, max(1200, cap - 64))
        cand, cname, changed = compress_video_smart(raw_orig, src_path.name, target_bytes=fit_target)
        if changed:
            raw, stored_name, media_compressed = cand, cname, True
            stream, comp_id, raw_crc = _pack_stream(raw, stored_name)
            stream_len, chunk_id, file_id = len(stream), _chunk_id_for(stream), crc32_bytes(stream)

    dlen, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]

    # ONE PAGE, ALWAYS — 4-bit SIGIL-GLYPH symbols instead of 1-bit modules.
    N = 80 if use_glyph else 120

    def _cap(nn):
        return _glyph_max_stream(nn, chunk_id, red_pct, prof) if use_glyph else _grid_max_stream(nn, chunk_id, red_pct)

    while _cap(N) < stream_len and N < GRID_PREFERRED_N:
        N += 4
    while _cap(N) < stream_len and N < GRID_HARD_N:
        N += 4
    need_k = max(1, (stream_len + dlen - 1) // dlen)
    if _cap(N) < need_k * dlen:
        cap_kb = _cap(GRID_HARD_N) // 1024
        raise ValueError(
            f"Payload is {stream_len // 1024} KB but one page holds at most ~{cap_kb} KB "
            f"at {red_pct}% redundancy. Compress the input more or lower --red."
        )
    Gx = Gy = N
    blks = plan_rs_blocks(need_k, red_pct)
    page_plans = [(Gx, Gy, need_k, sum(rb for _, rb in blks), blks, 0, stream_len)]

    total_pages = 1
    pdf = StreamingPDFWriter(out_dir / "codebook.pdf") if make_pdf else None
    zf = zipfile.ZipFile(out_dir / "pages.zip", "w", compression=zipfile.ZIP_STORED) if make_zip else None

    page_paths = []
    t0 = time.perf_counter()
    band_h = CHUNK_BAND_H[chunk_id]
    for pi, (Gx, Gy, pk, pr, blks, off, take) in enumerate(page_plans):
        chunk_bytes = stream[off:off + take]
        pad = pk * dlen - len(chunk_bytes)
        if pad:
            chunk_bytes = chunk_bytes + b"\x00" * pad
        src_arr = np.frombuffer(chunk_bytes, dtype=np.uint8).reshape(pk, dlen)

        all_src, all_par = [], []
        pos = 0
        for kb, rb in blks:
            sub = src_arr[pos:pos + kb]
            all_src.append(sub)
            all_par.append(rs_encode_block(sub, rb))
            pos += kb
        logical = np.vstack(all_src + all_par)
        n_used = pk + pr

        stride = coprime_stride(n_used)
        idx = np.arange(n_used, dtype=np.int64)
        inv_perm = np.empty(n_used, dtype=np.int32)
        inv_perm[(idx * stride) % n_used] = idx
        phys_chunks = logical[inv_perm]

        data_vals32 = chunks_to_glyph32(phys_chunks, chunk_id)
        hdr_vals32 = pack_orbit_header(comp_id, chunk_id, red_pct, Gx, Gy, pi, total_pages, pk, file_id)
        rgb = _glyph_render(Gx, hdr_vals32, data_vals32, prof) if use_glyph else _grid_render(Gx, hdr_vals32, data_vals32)

        fp = out_dir / f"page_{pi:04d}.png"
        Image.fromarray(rgb).convert("1", dither=Image.Dither.NONE).save(fp, optimize=False)
        page_paths.append(fp)

        if pdf is not None:
            pdf.add_rgb_array(rgb)
        if zf is not None:
            zf.write(fp, arcname=fp.name)
        if progress_cb:
            progress_cb(pi + 1, total_pages)

    if pdf is not None:
        pdf.close()
    if zf is not None:
        zf.close()

    elapsed = time.perf_counter() - t0
    gx0, gy0 = page_plans[0][0], page_plans[0][1]
    cell = prof.cell_px if use_glyph else MODULE_PX
    margin = prof.margin_cells if use_glyph else GRID_MARGIN_MOD
    w0 = gx0 * cell + 2 * margin * cell
    h0 = gy0 * cell + 2 * margin * cell
    manifest = dict(
        format="SIGIL-ORBIT-GLYPH" if use_glyph else "SIGIL-ORBIT-GRID",
        name=stored_name,
        orig_name=src_path.name,
        orig_bytes=orig_bytes,
        payload_bytes=len(raw),
        stream_bytes=stream_len,
        img_compressed=media_compressed,
        compression=["raw", "zlib", "lzma"][comp_id],
        redundancy_pct=red_pct,
        pages=total_pages,
        first_grid=f"{gx0}x{gy0}",
        first_px=f"{w0}x{h0}",
        glyph_px=cell,
        bits_per_glyph=4 if use_glyph else 1,
        bytes_per_word=4,
        pattern=f"GLYPH-{prof.name}" if use_glyph else "GRID-4PX",
        profile=prof.name if use_glyph else None,
        dpi=prof.dpi if use_glyph else None,
        min_print_mm=prof.min_print_mm if use_glyph else None,
        symbol_dictionary_size=16 if use_glyph else 1,
        file_id=file_id,
        sha256=hashlib.sha256(raw).hexdigest(),
        elapsed_s=round(elapsed, 3),
    )
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return page_paths, manifest


# ----------------------------------------------------------------------------
# Scale-, Rotation-, Shadow-, & Thermal-Bleed-Invariant Decoder
# ----------------------------------------------------------------------------
def _otsu_threshold(gray: np.ndarray) -> float:
    g8 = np.clip(gray, 0, 255).astype(np.uint8)
    hist = np.bincount(g8.ravel(), minlength=256).astype(np.float64)
    total = hist.sum(); s = np.dot(np.arange(256), hist)
    wB = sumB = 0.0; best = -1.0; thr = 128.0
    for i in range(256):
        wB += hist[i]
        if not wB: continue
        wF = total - wB
        if not wF: break
        sumB += i * hist[i]
        v = wB * wF * (sumB / wB - (s - sumB) / wF) ** 2
        if v > best: best, thr = v, float(i)
    return thr


def _otsu_1d_float(vals: np.ndarray, lo: float = -0.1, hi: float = 1.6, fallback: float = 0.44) -> float:
    """Bimodal minimum-density valley detector + Otsu fallback (robust under skewed thermal bloom)."""
    if vals.size < 40 or float(vals.max() - vals.min()) < 0.25:
        return fallback
    nb = 85
    hist, edges = np.histogram(np.clip(vals, lo, hi), bins=nb, range=(lo, hi))
    centers = 0.5 * (edges[:-1] + edges[1:])
    m_lo_idx = int(np.argmax(hist * (centers < 0.65)))
    m_hi_idx = int(np.argmax(hist * (centers >= 0.65)))
    if m_hi_idx > m_lo_idx + 2:
        sub = hist[m_lo_idx:m_hi_idx + 1]
        min_v = int(sub.min())
        tied = np.nonzero(sub <= max(min_v, 1))[0]
        if len(tied):
            splits = np.split(tied, np.where(np.diff(tied) != 1)[0] + 1)
            longest = max(splits, key=len)
            idx = m_lo_idx + int(round(0.5 * (longest[0] + longest[-1])))
            return float(max(0.32, min(1.20, centers[idx])))
    return fallback


def _layer_otsu_thresholds(weights: np.ndarray, default_thr: float = 0.44) -> np.ndarray:
    thrs = np.full(32, default_thr, dtype=np.float32)
    for sl in LAYER_SLICES:
        thrs[sl] = _otsu_1d_float(weights[:, sl].ravel(), fallback=default_thr)
    return thrs


def _solve_homography(src_dst: list) -> np.ndarray:
    A = np.zeros((8, 8), dtype=np.float64)
    b = np.zeros(8, dtype=np.float64)
    for k, (u, v, x, y) in enumerate(src_dst):
        A[2 * k] = [u, v, 1.0, 0.0, 0.0, 0.0, -u * x, -v * x]; b[2 * k] = x
        A[2 * k + 1] = [0.0, 0.0, 0.0, u, v, 1.0, -u * y, -v * y]; b[2 * k + 1] = y
    return np.linalg.solve(A, b)


def _find_circular_anchors(gray: np.ndarray, thr=None):
    h, w = gray.shape
    max_dim = 1400
    scale = min(1.0, max_dim / max(h, w))
    sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    if scale < 1.0:
        gs = np.asarray(
            Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8)).resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
    else:
        gs = gray.astype(np.float32)

    if thr is None:
        loc_mean = ndimage.uniform_filter(gs, size=max(31, int(round(min(sw, sh) * 0.06)) | 1))
        sb = (loc_mean - gs) > 16.0
    else:
        sb = gs < thr
    lab, n = ndimage.label(sb, structure=np.ones((3, 3)))
    if n < 4:
        raise ValueError("Circular anchors not found")

    cands = []
    for i, sl in enumerate(ndimage.find_objects(lab), start=1):
        if sl is None:
            continue
        yy, xx = sl
        bh, bw = yy.stop - yy.start, xx.stop - xx.start
        if bw < 9 or bh < 9 or bw > sw * 0.4 or bh > sh * 0.4:
            continue
        if not (0.60 <= bw / bh <= 1.65):
            continue
        comp = lab[sl] == i
        outer_area = int(comp.sum())
        fill = outer_area / (bw * bh)
        if not (0.28 <= fill <= 0.72):
            continue
        # Restrict inner circle search inside central ring core so corner pixels outside the circle never pollute
        y_in0, y_in1 = int(bh * 0.16), max(int(bh * 0.16) + 1, int(math.ceil(bh * 0.84)))
        x_in0, x_in1 = int(bw * 0.16), max(int(bw * 0.16) + 1, int(math.ceil(bw * 0.84)))
        inner_roi = sb[yy.start + y_in0:yy.start + y_in1, xx.start + x_in0:xx.start + x_in1] & (~comp[y_in0:y_in1, x_in0:x_in1])
        inner_area = int(inner_roi.sum())
        if inner_area < 3:
            continue
        ratio = inner_area / outer_area
        if not (0.05 <= ratio <= 0.55):
            continue
        iy, ix = np.nonzero(inner_roi)
        ibw = int(ix.max() - ix.min() + 1)
        ibh = int(iy.max() - iy.min() + 1)
        if ibw == 0 or ibh == 0 or not (0.55 <= ibw / ibh <= 1.85) or inner_area / (ibw * ibh) < 0.50:
            continue
        icx, icy = float(ix.mean()) + x_in0, float(iy.mean()) + y_in0
        if abs(icx - bw * 0.5) > 0.14 * bw or abs(icy - bh * 0.5) > 0.14 * bh:
            continue
        cands.append(dict(
            x=(xx.start + icx + 0.5) / scale,
            y=(yy.start + icy + 0.5) / scale,
            outer_area=outer_area / (scale * scale),
            inner_area=inner_area / (scale * scale),
            ratio=ratio,
        ))

    if len(cands) < 4:
        raise ValueError(f"Only {len(cands)} circular anchors found (need 4)")

    cands.sort(key=lambda c: -c["outer_area"])
    pts = cands[:4]

    tl = max(pts, key=lambda c: c["inner_area"] * (1.0 + c["ratio"]))
    rest = [p for p in pts if p is not tl]
    br = max(rest, key=lambda p: (p["x"] - tl["x"]) ** 2 + (p["y"] - tl["y"]) ** 2)
    adj = [p for p in rest if p is not br]
    va = np.array([adj[0]["x"] - tl["x"], adj[0]["y"] - tl["y"]])
    vb = np.array([adj[1]["x"] - tl["x"], adj[1]["y"] - tl["y"]])
    tr, bl = (adj[0], adj[1]) if (va[0] * vb[1] - va[1] * vb[0] > 0) else (adj[1], adj[0])

    s_ests = [math.sqrt(tl["outer_area"] / (math.pi * (ANCHOR_TL_R ** 2 - 0.54 ** 2)))]
    for p in (tr, bl, br):
        s_ests.append(math.sqrt(p["outer_area"] / (math.pi * (ANCHOR_OUT_R ** 2 - 0.48 ** 2))))
    S_px = float(np.median(s_ests))

    refined = []
    s_full_ests = []
    anchor_specs = [
        (tl, 0.32, 0.54, ANCHOR_TL_R),
        (tr, 0.22, 0.48, ANCHOR_OUT_R),
        (bl, 0.22, 0.48, ANCHOR_OUT_R),
        (br, 0.22, 0.48, ANCHOR_OUT_R),
    ]
    for p, r_in_u, r_mid_u, r_out_u in anchor_specs:
        rad = max(6, int(round(r_in_u * S_px * 1.45)))
        x0 = max(0, int(round(p["x"])) - rad)
        y0 = max(0, int(round(p["y"])) - rad)
        x1 = min(w, int(round(p["x"])) + rad + 1)
        y1 = min(h, int(round(p["y"])) + rad + 1)
        sub_g = gray[y0:y1, x0:x1]
        l_thr = (float(np.percentile(sub_g, 5)) + float(np.percentile(sub_g, 95))) * 0.5
        win = sub_g < l_thr
        wlab, wn = ndimage.label(win, structure=np.ones((3, 3)))
        best_c = None
        if wn >= 1:
            cx_l, cy_l = (x1 - x0) * 0.5, (y1 - y0) * 0.5
            best_d = 1e9
            for k, wsl in enumerate(ndimage.find_objects(wlab), start=1):
                if wsl is None: continue
                wy, wx = wsl
                if wy.start == 0 or wx.start == 0 or wy.stop == y1 - y0 or wx.stop == x1 - x0:
                    continue
                ys, xs = np.nonzero(wlab == k)
                if len(xs) < 2: continue
                mx, my = float(xs.mean()), float(ys.mean())
                d = (mx - cx_l) ** 2 + (my - cy_l) ** 2
                if d < best_d:
                    best_d = d
                    best_c = (x0 + mx + 0.5, y0 + my + 0.5)
        cx_f, cy_f = best_c if best_c else (p["x"], p["y"])
        refined.append(dict(x=cx_f, y=cy_f))
        f_rad = max(8, int(round((r_out_u + 0.10) * S_px)))
        fx0, fy0 = max(0, int(round(cx_f)) - f_rad), max(0, int(round(cy_f)) - f_rad)
        fx1, fy1 = min(w, int(round(cx_f)) + f_rad + 1), min(h, int(round(cy_f)) + f_rad + 1)
        if fx1 > fx0 + 6 and fy1 > fy0 + 6:
            f_sub = gray[fy0:fy1, fx0:fx1]
            f_thr = (float(np.percentile(f_sub, 5)) + float(np.percentile(f_sub, 95))) * 0.5
            f_area = float((f_sub < f_thr).sum())
            denom = math.pi * (r_out_u ** 2 - r_mid_u ** 2 + r_in_u ** 2)
            if f_area > 8:
                s_full_ests.append(math.sqrt(f_area / denom))

    if len(s_full_ests) >= 2:
        S_px = float(np.median(s_full_ests))

    return refined[0], refined[1], refined[2], refined[3], S_px


def _sample_crest_patches(gray: np.ndarray, H: np.ndarray, uv_centers: np.ndarray) -> np.ndarray:
    h, w = gray.shape
    S = GLYPH_PX
    offs = (np.arange(S, dtype=np.float64) - (S - 1) * 0.5) / S
    oy, ox = np.meshgrid(offs, offs, indexing="ij")
    ox = ox.ravel()[None, :]
    oy = oy.ravel()[None, :]
    n = len(uv_centers)
    out = np.empty((n, S * S), dtype=np.float32)
    batch = 512
    for s in range(0, n, batch):
        e = min(n, s + batch)
        u = uv_centers[s:e, 0:1] + ox
        v = uv_centers[s:e, 1:2] + oy
        den = H[6] * u + H[7] * v + 1.0
        px = np.clip((H[0] * u + H[1] * v + H[2]) / den - 0.5, 0.0, w - 1.001)
        py = np.clip((H[3] * u + H[4] * v + H[5]) / den - 0.5, 0.0, h - 1.001)
        x0 = np.floor(px).astype(np.int32)
        y0 = np.floor(py).astype(np.int32)
        fx = (px - x0).astype(np.float32)
        fy = (py - y0).astype(np.float32)
        out[s:e] = (
            gray[y0, x0] * (1.0 - fx) * (1.0 - fy)
            + gray[y0, x0 + 1] * fx * (1.0 - fy)
            + gray[y0 + 1, x0] * (1.0 - fx) * fy
            + gray[y0 + 1, x0 + 1] * fx * fy
        )
    return out


def _build_orbit_homography(tl, tr, bl, br, Gx: int, Gy: int) -> np.ndarray:
    auv = _anchor_uvs(Gx, Gy)
    return _solve_homography([
        (auv[0][0], auv[0][1], tl["x"], tl["y"]),
        (auv[1][0], auv[1][1], tr["x"], tr["y"]),
        (auv[2][0], auv[2][1], bl["x"], bl["y"]),
        (auv[3][0], auv[3][1], br["x"], br["y"]),
    ])


def _normalize_patches_ink(patches: np.ndarray, global_bg: float, global_fg: float) -> np.ndarray:
    min_span = max((global_bg - global_fg) * 0.20, 22.0)
    l_bg = np.percentile(patches, 92, axis=1, keepdims=True).astype(np.float32)
    l_fg = np.percentile(patches, 3, axis=1, keepdims=True).astype(np.float32)
    scale = np.maximum(l_bg - l_fg, min_span)
    return np.clip((l_bg - patches) / scale, 0.0, 1.0)


def _decode_orbit_header(gray: np.ndarray, bg: float, fg: float, tl, tr, bl, br, Gx_est: int, Gy_est: int):
    tol = max(4, min(14, int(round(max(Gx_est, Gy_est) * 0.12)) + 2))
    offsets = [(dx, dy) for dx in range(-tol, tol + 1) for dy in range(-tol, tol + 1)]
    offsets.sort(key=lambda d: (max(abs(d[0]), abs(d[1])), abs(d[0] - d[1]), abs(d[0]) + abs(d[1])))
    pows32 = (np.uint32(1) << np.arange(32, dtype=np.uint32))[None, :]

    # Prebuild 4+8+16+4 layer-bloom threshold profiles (clean screen -> mild blur -> extreme thermal bloom)
    bloom_profiles = []
    for a_in, a_m, a_o, a_c in [
        (0.44, 0.44, 0.44, 0.44),
        (0.64, 0.68, 0.62, 0.52),
        (0.75, 0.85, 0.78, 0.61),
        (0.82, 0.95, 0.85, 0.65),
        (0.35, 0.35, 0.35, 0.35),
    ]:
        vec = np.empty((1, 32), dtype=np.float32)
        vec[0, 0:4] = a_in; vec[0, 4:12] = a_m; vec[0, 12:28] = a_o; vec[0, 28:32] = a_c
        bloom_profiles.append(vec)

    for dx, dy in offsets:
        Gx_t, Gy_t = Gx_est + dx, Gy_est + dy
        if Gx_t < 10 or Gy_t < 5:
            continue
        H = _build_orbit_homography(tl, tr, bl, br, Gx_t, Gy_t)
        copies_rc, _ = orbit_grid_coords(Gx_t, Gy_t)
        to_chk = copies_rc if (abs(dx) <= 2 and abs(dy) <= 2) else [copies_rc[0], copies_rc[-1]]
        for grp in to_chk:
            uv = rc_to_uv(np.array(grp, dtype=np.int32))
            patches = _sample_crest_patches(gray, H, uv)
            ink = _normalize_patches_ink(patches, bg, fg)
            weights = ink[:, CREST_VALID_PX] @ PINV_32.T
            for h_vec in bloom_profiles:
                bits = (weights > h_vec).astype(np.uint32)
                vals32 = (bits * pows32).sum(axis=1)
                info = unpack_orbit_header(vals32)
                if info is not None and info["Gx"] == Gx_t and info["Gy"] == Gy_t:
                    return info
    raise ValueError("SIGIL-ORBIT header not found or corrupted")


def _decode_crest_page(img: Image.Image):
    img = ImageOps.exif_transpose(img)
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    fg = float(np.percentile(gray, 2))
    bg = float(np.percentile(gray, 98))
    thr_mid = (fg + bg) * 0.5

    last_err = None
    for thr in (thr_mid, _otsu_threshold(gray), None):
        try:
            tl, tr, bl, br, S_px = _find_circular_anchors(gray, thr)
            break
        except Exception as e:
            last_err = e
    else:
        raise last_err

    # Anchors sit at (1.0, 1.0) and (Gx - 1.0, Gy - 1.0) -> distance is (G - 2.0) * S_px
    d_top = math.hypot(tr["x"] - tl["x"], tr["y"] - tl["y"])
    d_left = math.hypot(bl["x"] - tl["x"], bl["y"] - tl["y"])
    Gx_est = max(10, int(round(d_top / S_px + 2.0)))
    Gy_est = max(5, int(round(d_left / S_px + 2.0)))

    info = _decode_orbit_header(gray, bg, fg, tl, tr, bl, br, Gx_est, Gy_est)
    Gx, Gy = info["Gx"], info["Gy"]
    chunk_id = info["chunk_id"]
    red_pct = info["red_pct"]
    page_k = info["page_K"]
    dlen, _, _, g_per_chunk = CHUNK_SPECS[chunk_id]

    H = _build_orbit_homography(tl, tr, bl, br, Gx, Gy)
    _, d_rc = orbit_grid_coords(Gx, Gy, band_h=CHUNK_BAND_H[chunk_id])
    blks = plan_rs_blocks(page_k, red_pct)
    page_r = sum(rb for _, rb in blks)
    n_used = page_k + page_r
    need_glyphs = n_used * g_per_chunk

    uv = rc_to_uv(d_rc[:need_glyphs])
    patches = _sample_crest_patches(gray, H, uv)
    ink = _normalize_patches_ink(patches, bg, fg)
    weights = ink[:, CREST_VALID_PX] @ PINV_32.T

    # Self-calibrating per-layer Otsu thresholds adapt cleanly to both clean & thermal-bleed prints
    layer_thrs = _layer_otsu_thresholds(weights, default_thr=info.get("hdr_thr", 0.44))
    bits = (weights > layer_thrs[None, :]).astype(np.uint32)
    pows32 = (np.uint32(1) << np.arange(32, dtype=np.uint32))[None, :]
    raw_gvals = (bits * pows32).sum(axis=1)
    gvals = raw_gvals ^ _cell_whiten_masks(d_rc[:need_glyphs])

    phys_valid = glyph32_to_valid_chunks(gvals, n_used, chunk_id)

    stride = coprime_stride(n_used)
    inv_map = np.empty(n_used, dtype=np.int32)
    l_arr = np.arange(n_used, dtype=np.int64)
    perm_phys = (l_arr * stride) % n_used
    inv_map[perm_phys] = l_arr
    logical_valid = {int(inv_map[k]): v for k, v in phys_valid.items()}

    src_out = []
    src_off, par_off = 0, page_k
    for kb, rb in blks:
        blk_known = {}
        blk_log_map = []
        for j in range(kb):
            lg = src_off + j
            blk_log_map.append((j, lg))
            if lg in logical_valid:
                blk_known[j] = logical_valid[lg]
        for j in range(rb):
            lg = par_off + j
            blk_log_map.append((kb + j, lg))
            if lg in logical_valid:
                blk_known[kb + j] = logical_valid[lg]
        try:
            src_out.append(rs_decode_block(blk_known, kb, rb, dlen))
        except ValueError:
            miss_phys = [int(perm_phys[lg]) for bj, lg in blk_log_map if bj not in blk_known]
            rescued = _rescue_soft_chunks(gvals, weights, miss_phys, chunk_id, layer_thrs)
            for bj, lg in blk_log_map:
                pidx = int(perm_phys[lg])
                if pidx in rescued:
                    blk_known[bj] = rescued[pidx]
                    phys_valid[pidx] = rescued[pidx]
            src_out.append(rs_decode_block(blk_known, kb, rb, dlen))
        src_off += kb
        par_off += rb

    return info, np.vstack(src_out).tobytes(), len(phys_valid), n_used


def decode_page_image(img: Image.Image):
    """Try SIGIL-GLYPH profiles, then legacy GRID, then legacy crest pages."""
    last = None
    for pname in (_gs.PROFILE_CHOICES[1], _gs.PROFILE_CHOICES[0], _gs.PROFILE_CHOICES[2]):
        try:
            return _decode_glyph_page(img, _gs.PROFILES[pname])
        except Exception as e:
            last = e
    try:
        return _decode_grid_page(img)
    except Exception as e:
        last = e
    return _decode_crest_page(img)


def _collect_input_images(inputs: list) -> list:
    items = []
    for p in inputs:
        p = Path(p)
        suf = p.suffix.lower()
        if suf == ".pdf":
            imgs = extract_pdf_images(p)
            if not imgs:
                raise ValueError(f"No embedded code images found in PDF: {p.name}")
            for im in imgs:
                items.append(("pdf", im))
        elif suf == ".zip":
            with zipfile.ZipFile(p, "r") as zf:
                names = sorted(n for n in zf.namelist() if n.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp")))
                for nm in names:
                    items.append((nm, Image.open(io.BytesIO(zf.read(nm))).convert("RGB")))
        else:
            items.append((p.name, Image.open(p).convert("RGB")))
    return items


def decode_inputs(inputs: list, progress_cb=None, out_file_dir=None):
    """
    Decode PNG/JPG/PDF/ZIP inputs into the original file.

    Accepts multiple pages of the same file_id, verifies every page CRC,
    reconstructs erasures with Reed-Solomon, and refuses to guess damaged data.
    Returns (name, bytes_or_output_path, stats).
    """
    t0 = time.perf_counter()
    images = _collect_input_images(inputs)
    if not images:
        raise ValueError("No images found to decode")

    pages = {}
    fid = None
    total_pages = None
    comp_id = 0
    ok_sum = tot_sum = 0

    for i, (_, im) in enumerate(images):
        info, pbytes, n_ok, n_tot = decode_page_image(im)
        if fid is None:
            fid = info["file_id"]
            total_pages = info["total_pages"]
            comp_id = info["comp"]
        elif info["file_id"] != fid:
            continue
        pages[info["page_index"]] = pbytes
        ok_sum += n_ok
        tot_sum += n_tot
        if progress_cb:
            progress_cb(i + 1, len(images))

    if len(pages) < total_pages:
        missing = sorted(set(range(total_pages)) - set(pages))
        raise ValueError(f"Missing {len(missing)} of {total_pages} page(s): {', '.join(str(m + 1) for m in missing[:10])}")

    stream = b"".join(pages[i] for i in range(total_pages))
    comp_len = struct.unpack_from("<I", stream, 0)[0]
    container = _smart_decompress(stream[4:4 + comp_len], comp_id)

    nlen = struct.unpack_from("<H", container, 0)[0]
    name = container[2:2 + nlen].decode("utf-8", errors="replace")
    raw_len, raw_crc = struct.unpack_from("<QI", container, 2 + nlen)
    off = 2 + nlen + 12
    raw = container[off:off + raw_len]
    if crc32_bytes(raw) != raw_crc:
        raise ValueError("CRC32 mismatch on reconstructed file")

    elapsed = time.perf_counter() - t0
    suf_out = Path(name).suffix.lower()
    is_text = suf_out in TEXT_EXTS
    stats = dict(
        name=name,
        bytes=len(raw),
        pages=total_pages,
        chunks_ok=ok_sum,
        chunks_total=tot_sum,
        elapsed_s=round(elapsed, 3),
        sha256=hashlib.sha256(raw).hexdigest(),
        is_image=suf_out in IMAGE_EXTS,
        is_video=suf_out in VIDEO_EXTS,
        is_text=is_text,
    )
    if is_text and len(raw) <= 2_000_000:
        # Show the ENTIRE recovered text in one box (not truncated at 64 KB)
        stats["text_preview"] = raw.decode("utf-8", errors="replace")
    if out_file_dir is not None:
        out_path = Path(out_file_dir) / name
        out_path.write_bytes(raw)
        return name, out_path, stats
    return name, raw, stats


# ----------------------------------------------------------------------------
# Developer API (stable, documented entry points)
# ----------------------------------------------------------------------------
def decode_image(img: Image.Image) -> dict:
    """
    Decode a single PIL image and return a structured result.

    Result keys: name, data (bytes), sha256, verified, chunks_ok, chunks_total,
    info (header dictionary). A CRC failure raises ValueError; nothing is guessed.
    """
    info, pbytes, n_ok, n_tot = decode_page_image(img)
    comp_len = struct.unpack_from("<I", pbytes, 0)[0]
    container = _smart_decompress(pbytes[4:4 + comp_len], info["comp"])
    nlen = struct.unpack_from("<H", container, 0)[0]
    name = container[2:2 + nlen].decode("utf-8", errors="replace")
    raw_len, raw_crc = struct.unpack_from("<QI", container, 2 + nlen)
    off = 2 + nlen + 12
    data = container[off:off + raw_len]
    verified = crc32_bytes(data) == raw_crc
    if not verified:
        raise ValueError("CRC32 mismatch on reconstructed file")
    return dict(
        name=name,
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        verified=verified,
        chunks_ok=int(n_ok),
        chunks_total=int(n_tot),
        info=dict(info),
    )


def encode_bytes(data: bytes, name: str, out_dir: Path, **kwargs) -> tuple[list[Path], dict]:
    """
    Encode a byte payload with a logical file name. Convenience wrapper around
    encode_file for API users; returns (page_paths, manifest).
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    src = out / (Path(name).name or "payload.bin")
    src.write_bytes(data)
    return encode_file(src, out, **kwargs)


# ----------------------------------------------------------------------------
# Self-Test Suite (Including Thermal Printer Receipt Bleed Simulation!)
# ----------------------------------------------------------------------------
def selftest():
    from PIL import ImageFilter

    d = Path(tempfile.mkdtemp(prefix="sigilorbit_"))
    print("Running SIGIL-ORBIT selftest in", d)

    # 1. 2,000 B random -> flush corner Crest code (zero wasted border space!)
    data1 = os.urandom(2000)
    p1 = d / "crest2k.bin"
    p1.write_bytes(data1)
    paths1, man1 = encode_file(p1, d / "out1", page_size="balanced")
    n1, b1, st1 = decode_inputs(paths1)
    assert b1 == data1 and n1 == "crest2k.bin"
    print(f"  [PASS] 2,000 B GRID: {man1['first_grid']} modules ({man1['first_px']} px, 1-bit B&W), dec {st1['elapsed_s']}s")

    # 2. Photo pre-compression -> AVIF -> single thermal-safe card + PDF decode
    rng = np.random.default_rng(7)
    arr = np.zeros((360, 640, 3), dtype=np.uint8)
    yy, xx = np.mgrid[0:360, 0:640]
    arr[..., 0] = ((xx * 255 // 640) + rng.integers(0, 20, (360, 640))).clip(0, 255).astype(np.uint8)
    arr[..., 1] = ((yy * 255 // 360) + rng.integers(0, 20, (360, 640))).clip(0, 255).astype(np.uint8)
    arr[..., 2] = (128 + 50 * np.sin(xx / 25.0) * np.cos(yy / 25.0)).clip(0, 255).astype(np.uint8)
    p_img = d / "photo.png"
    Image.fromarray(arr).save(p_img)
    _, man2 = encode_file(p_img, d / "out2", compress_images=True, img_target_bytes=2100)
    _, b2, _ = decode_inputs([d / "out2" / "codebook.pdf"])
    dec_im2 = Image.open(io.BytesIO(b2))
    assert man2["img_compressed"] and dec_im2.size[0] > 0  # compressed & decoded ok (dims may change with AVIF)
    assert man2["pages"] == 1, f"Image should fit on 1 page, got {man2['pages']}"
    print(f"  [PASS] Photo compress: {man2['orig_bytes']} B PNG -> {man2['payload_bytes']} B AVIF {dec_im2.size} -> {man2['first_grid']} ({man2['first_px']} px), 1 page")

    # 3. Real 203-DPI Thermal Printer Sim on a SINGLE-PAGE payload (500 B fits 1 page at 72px)
    data3_small = os.urandom(500)
    p3s = d / "small500.bin"
    p3s.write_bytes(data3_small)
    paths3s, man3s = encode_file(p3s, d / "out3s", page_size="balanced")
    assert man3s["pages"] == 1, f"500B should fit in 1 page, got {man3s['pages']}"
    im_th = Image.open(paths3s[0]).convert("L")
    th_w = 640
    im_th = im_th.resize((th_w, int(im_th.height * th_w / im_th.width)), Image.Resampling.BILINEAR)
    im_th = im_th.filter(ImageFilter.MinFilter(3)).point(lambda p: 0 if p < 140 else 255).convert("RGB")
    im_th = im_th.rotate(18.0, expand=True, resample=Image.Resampling.BILINEAR, fillcolor="white").filter(ImageFilter.GaussianBlur(0.5))
    th_fp = d / "thermal_receipt_cam.jpg"
    im_th.save(th_fp, "JPEG", quality=75)
    n3, b3, st3 = decode_inputs([th_fp])
    assert b3 == data3_small
    print(f"  [PASS] 203-DPI Thermal Print Bleed + 18deg Cam Blur: {st3['chunks_ok']}/{st3['chunks_total']} chunks -> 100% recovered!")

    # 4. Even a compact-preset payload grows the grid instead of spilling to page 2
    data4 = os.urandom(14000)
    p4 = d / "single14k.bin"
    p4.write_bytes(data4)
    paths4, man4 = encode_file(p4, d / "out4", page_size="compact")
    assert man4["pages"] == 1, f"All inputs must fit 1 page, got {man4['pages']}"
    n4, b4, st4 = decode_inputs([d / "out4" / "pages.zip"])
    assert b4 == data4
    print(f"  [PASS] Single-page compact growth ({man4['first_grid']}), ZIP dec {st4['elapsed_s']}s")

    print("SELFTEST ALL PASS")
    return True


# ----------------------------------------------------------------------------
# Simple White-Themed Web UI with Phone Camera & LAN/HTTPS Banner
# ----------------------------------------------------------------------------
def _local_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SIGIL-ORBIT — Thermal &amp; Camera Alignment Data Code</title>
<style>
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;color:#0f172a;
 background:#ffffff;min-height:100vh;padding:24px 16px}
.wrap{max-width:960px;margin:0 auto}
header{margin-bottom:20px;text-align:center}
.logo{font-size:28px;font-weight:800;letter-spacing:1.5px;color:#0f172a}
.sub{color:#64748b;font-size:14px;margin-top:4px}
.pill{display:inline-block;margin-top:8px;padding:6px 12px;border-radius:99px;background:#f8fafc;
 border:1px solid #e2e8f0;font-size:12.5px;color:#334155}
.pill code{font-weight:700;color:#0f172a}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}
@media(max-width:780px){.grid{grid-template-columns:1fr}}
.card{background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:22px;
 box-shadow:0 2px 12px rgba(15,23,42,.04)}
.card h2{margin:0 0 6px;font-size:18px;color:#0f172a}
.hint{color:#64748b;font-size:13px;margin:0 0 16px}
.drop{display:block;border:2px dashed #cbd5e1;border-radius:12px;padding:26px 16px;text-align:center;
 color:#475569;background:#f8fafc;cursor:pointer;transition:.15s}
.drop:hover,.drop.over{border-color:#0f172a;background:#f1f5f9;color:#0f172a}
.drop b{display:block;color:#0f172a;font-size:15px;margin-bottom:4px}
.fname{margin-top:8px;font-size:13px;color:#059669;font-weight:600;word-break:break-all}
input[type=file]{display:none}
.chk{display:flex;align-items:center;gap:8px;margin-top:14px;font-size:13.5px;color:#0f172a;cursor:pointer}
.chk input{width:16px;height:16px;accent-color:#0f172a;cursor:pointer}
textarea{width:100%;min-height:82px;padding:10px 12px;border-radius:10px;border:1px solid #cbd5e1;
 background:#ffffff;color:#0f172a;font:inherit;font-size:14px;resize:vertical;margin-bottom:10px}
textarea:focus{outline:2px solid #0f172a;border-color:#0f172a}
.txtbox{margin-top:12px;text-align:left;background:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;
 padding:12px;white-space:pre-wrap;word-break:break-word;font:13.5px/1.5 ui-monospace,Consolas,monospace;
 color:#0f172a;max-height:240px;overflow:auto}
button{margin-top:16px;width:100%;padding:12px 16px;border:0;border-radius:10px;font-weight:700;font-size:15px;
 color:#ffffff;background:#0f172a;cursor:pointer;transition:.15s}
button:hover{background:#1e293b}button:disabled{opacity:.5;cursor:not-allowed}
.pbar{margin-top:12px;height:6px;border-radius:99px;background:#e2e8f0;overflow:hidden;display:none}
.pbar>div{height:100%;width:0%;background:#0f172a;transition:width .2s}
.status{margin-top:12px;font:13px/1.5 ui-monospace,Consolas,monospace;color:#334155;
 background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;min-height:42px;white-space:pre-wrap}
.result{margin-top:14px}
.btn{display:inline-block;padding:10px 15px;border-radius:9px;text-decoration:none;font-weight:600;font-size:13.5px;
 background:#0f172a;color:#ffffff;margin:4px 8px 4px 0}
.btn:hover{background:#334155}
.btn.green{background:#059669}.btn.green:hover{background:#047857}
.btn.outline{background:#ffffff;color:#0f172a;border:1px solid #cbd5e1}.btn.outline:hover{background:#f8fafc}
.preview{margin-top:12px;text-align:center;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:10px}
.preview img,.preview video{max-width:100%;max-height:340px;border:1px solid #e2e8f0}
.thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(92px,1fr));gap:8px;margin-top:10px}
.thumbs a img{width:100%;height:92px;object-fit:contain;border-radius:8px;border:1px solid #cbd5e1;background:#ffffff;padding:3px}
footer{margin-top:22px;color:#94a3b8;font-size:12px;text-align:center}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">SIGIL-ORBIT</div>
    <div class="sub">1-Bit Printable B&amp;W Alignment Code · Zero Empty Margin · 35% Damage Protection · Phone Ready</div>
    <div class="pill">Mobile Wi-Fi URL (same Wi-Fi): <code>http://__LAN_IP__:__PORT__</code></div>
  </header>

  <div class="grid">
    <div class="card">
      <h2>1. Create Thermal / Camera Code</h2>
      <p class="hint">Type text or upload an image, video, or any file. Everything is encoded on exactly one sharp 1-bit black-and-white page.</p>
      <textarea id="txt" placeholder="Type or paste any text, message, link, or JSON here…"></textarea>
      <label class="drop" id="drop1">
        <b>Or Click / Drop Image, Video, or File</b>Images stay on 1 single page automatically
        <div class="fname" id="fn1"></div>
        <input type="file" id="f">
      </label>
      <label class="chk">
        <input type="checkbox" id="imgcomp" checked>
        Compress images &amp; videos first (AVIF / compact MP4)
      </label>
      <button id="b1" onclick="enc()">Create Alignment Code</button>
      <div class="pbar" id="pb1"><div></div></div>
      <div class="status" id="o1">Ready.</div>
      <div class="result" id="r1"></div>
    </div>

    <div class="card">
      <h2>2. Scan or Upload Code</h2>
      <p class="hint">Scan with a phone camera, or upload code PNG image(s), <b>codebook.pdf</b>, or <b>pages.zip</b>.</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px">
        <label class="btn green" style="margin:0;text-align:center;cursor:pointer">
          Take Camera Photo
          <input type="file" id="camcap" accept="image/*" capture="environment">
        </label>
        <button type="button" id="camBtn" class="outline" style="margin:0;padding:10px 12px;font-size:13.5px;border:1px solid #cbd5e1;color:#0f172a;background:#ffffff" onclick="toggleLiveCam()">Live Camera Scan</button>
      </div>
      <div id="camBox" style="display:none;margin-bottom:12px;border:1px solid #cbd5e1;border-radius:12px;padding:10px;background:#f8fafc;text-align:center">
        <video id="camVid" autoplay playsinline muted style="width:100%;max-height:280px;border-radius:8px;background:#000"></video>
        <div style="display:flex;gap:8px;margin-top:8px">
          <button type="button" style="margin:0;padding:10px;font-size:13.5px" onclick="snapScan(false)">Capture &amp; Scan</button>
          <button type="button" class="outline" style="margin:0;padding:10px;font-size:13.5px;border:1px solid #cbd5e1;color:#0f172a;background:#ffffff" onclick="stopLiveCam()">Close</button>
        </div>
        <div class="hint" style="margin:6px 0 0">Hold steady so all four square corner markers stay inside the frame. Print or display the code at 100% size, never "fit to A4".</div>
      </div>
      <label class="drop" id="drop2">
        <b>Click or Drop Code Files Here</b>PNG / JPG pages, PDF, or ZIP
        <div class="fname" id="fn2"></div>
        <input type="file" id="imgs" multiple accept="image/*,.pdf,.zip">
      </label>
      <button id="b2" onclick="dec()">Recover Original File</button>
      <div class="pbar" id="pb2"><div></div></div>
      <div class="status" id="o2">Waiting for code files or camera…</div>
      <div class="result" id="r2"></div>
    </div>
  </div>

  <footer>SIGIL-ORBIT · Thermal-Safe 32-bit Crests · Flush circular bullseyes · Self-calibrating Otsu deconvolution</footer>
</div>
<script>
const $=id=>document.getElementById(id);
function wire(drop,input,fnEl,onPick){
  const d=$(drop),i=$(input);
  const show=()=>{
    const fs=[...i.files];
    $(fnEl).textContent=fs.length?(fs.length===1?fs[0].name+' ('+fmt(fs[0].size)+')':fs.length+' files selected'):'';
    if(onPick&&fs.length)onPick();
  };
  i.onchange=show;
  d.ondragover=e=>{e.preventDefault();d.classList.add('over')};
  d.ondragleave=()=>d.classList.remove('over');
  d.ondrop=e=>{e.preventDefault();d.classList.remove('over');i.files=e.dataTransfer.files;show()};
}
function fmt(b){return b<1024?b+' B':b<1048576?(b/1024).toFixed(1)+' KB':(b/1048576).toFixed(2)+' MB';}
function prog(id,pct){const pb=$(id);pb.style.display='block';pb.firstElementChild.style.width=Math.max(3,Math.min(100,pct))+'%';}
wire('drop1','f','fn1',()=>{$('txt').value='';});
wire('drop2','imgs','fn2');
$('txt').oninput=()=>{if($('txt').value.trim()){$('f').value='';$('fn1').textContent='';}};

async function pollJob(jobId, outEl, pbId){
  while(true){
    await new Promise(r=>setTimeout(r,200));
    const r=await fetch('/job/'+jobId);
    const j=await r.json();
    if(j.status==='running'){
      const pct=j.total?Math.round(100*j.done/j.total):10;
      prog(pbId,pct);
      $(outEl).textContent=j.message||'Working…';
    }else return j;
  }
}

async function enc(){
  const file=$('f').files[0];
  const txt=$('txt').value;
  let body=file, fname=file?file.name:'';
  if(!body){
    if(!txt.trim()){$('o1').textContent='Please enter text or choose a file first.';return;}
    body=new Blob([txt],{type:'text/plain;charset=utf-8'});
    fname='text.txt';
  }
  $('b1').disabled=true;$('r1').innerHTML='';prog('pb1',5);
  $('o1').textContent='Encoding '+fname+' ('+fmt(body.size)+')…';
  try{
    const qs='?name='+encodeURIComponent(fname)+'&page_size=balanced&red=0.35&imgcomp='
      +($('imgcomp').checked?'1':'0')+'&imgtarget=2100&vidtarget=120000';
    const r=await fetch('/encode_stream'+qs,{method:'POST',body});
    const start=await r.json();
    if(start.error){$('o1').textContent='Error: '+start.error;return;}
    const j=await pollJob(start.job_id,'o1','pb1');
    if(j.error){$('o1').textContent='Error: '+j.error;return;}
    prog('pb1',100);
    const m=j.manifest;
    const compInfo=m.img_compressed?`Original ${fmt(m.orig_bytes)} → Compressed ${fmt(m.payload_bytes)}\n`:'';
    $('o1').textContent=`Done in ${m.elapsed_s}s — ${m.pages} page\n${compInfo}GRID: ${m.first_grid} modules (${m.first_px} px), 1-bit B&W`;
    const urls=j.pageUrls||[];
    let h='';
    if(urls.length===1){
      h+=`<div class="preview"><a href="${urls[0]}" target="_blank"><img src="${urls[0]}" alt="SIGIL-ORBIT Code"></a></div>`;
      h+=`<a class="btn green" href="${urls[0]}" download="sigil_orbit.png">Download PNG</a>`;
    }
    h+=`<a class="btn" href="${j.pdf}" download="codebook.pdf">Download PDF</a>`;
    if(urls.length>1){
      h+=`<a class="btn green" href="${j.zip}" download="pages.zip">Download All PNGs (.zip)</a>`;
      h+='<div class="thumbs">'+urls.slice(0,24).map(u=>`<a href="${u}" target="_blank"><img src="${u}"></a>`).join('')+'</div>';
      if(urls.length>24)h+=`<p class="hint" style="margin-top:8px">Showing first 24 of ${urls.length} pages — use PDF or ZIP above.</p>`;
    }
    $('r1').innerHTML=h;
  }catch(e){$('o1').textContent='Error: '+e.message;}
  finally{$('b1').disabled=false;}
}

async function dec(filesOverride){
  const fs=filesOverride||[...$('imgs').files];if(!fs.length){$('o2').textContent='Please choose code PNG, PDF, or ZIP files.';return false;}
  $('b2').disabled=true;$('r2').innerHTML='';prog('pb2',5);
  try{
    const sid=await (await fetch('/decode_start',{method:'POST'})).json();
    for(let i=0;i<fs.length;i++){
      $('o2').textContent=`Uploading ${i+1}/${fs.length}: ${fs[i].name}…`;
      prog('pb2',Math.round(5+45*(i+1)/fs.length));
      const ur=await fetch('/decode_add?sid='+sid.sid+'&name='+encodeURIComponent(fs[i].name),{method:'POST',body:fs[i]});
      const uj=await ur.json();
      if(uj.error)throw new Error(uj.error);
    }
    $('o2').textContent='Scanning Thermal/Camera Crests…';
    const rr=await fetch('/decode_run?sid='+sid.sid,{method:'POST'});
    const start=await rr.json();
    if(start.error)throw new Error(start.error);
    const j=await pollJob(start.job_id,'o2','pb2');
    if(j.error){$('o2').textContent='Error: '+j.error;return false;}
    prog('pb2',100);
    const s=j.stats;
    $('o2').textContent=`Recovered: ${j.name} (${fmt(s.bytes)}) in ${s.elapsed_s}s ✓`;
    let h='';
    if(s.is_text && typeof s.text_preview==='string'){
      const pre=document.createElement('pre');
      pre.className='txtbox';
      pre.textContent=s.text_preview;
      const cp=document.createElement('button');
      cp.type='button';cp.className='btn';cp.style='width:auto;margin:6px 8px 6px 0';
      cp.textContent='Copy Text';
      cp.onclick=()=>{navigator.clipboard.writeText(s.text_preview);cp.textContent='Copied ✓';setTimeout(()=>cp.textContent='Copy Text',1500);};
      $('r2').appendChild(pre);
      $('r2').appendChild(cp);
    }else if(s.is_image){
      h+=`<div class="preview"><img src="${j.file}" alt="${j.name}"></div>`;
    }else if(s.is_video){
      h+=`<div class="preview"><video src="${j.file}" controls playsinline></video></div>`;
    }
    const wrap=document.createElement('span');
    let dl=`<a class="btn green" href="${j.file}" download="${j.name}">Download ${j.name}</a>`;
    if(j.png_file){
      dl+=`<a class="btn outline" href="${j.png_file}" download="${j.png_name}">Download as PNG</a>`;
    }
    wrap.innerHTML=h+dl;
    $('r2').appendChild(wrap);
    return true;
  }catch(e){$('o2').textContent='Error: '+e.message;return false;}
  finally{$('b2').disabled=false;}
}

$('camcap').onchange=async e=>{
  const fs=[...e.target.files];
  if(fs.length){$('fn2').textContent=fs[0].name;await dec(fs);}
  e.target.value='';
};

let camStream=null,camTimer=null,camBusy=false;
function stopLiveCam(){
  if(camTimer){clearInterval(camTimer);camTimer=null;}
  if(camStream){camStream.getTracks().forEach(t=>t.stop());camStream=null;}
  $('camBox').style.display='none';
  $('camBtn').textContent='Live Camera Scan';
}
async function snapScan(silent){
  if(!camStream||camBusy)return;
  const v=$('camVid');if(!v.videoWidth)return;
  camBusy=true;
  try{
    const c=document.createElement('canvas');
    c.width=v.videoWidth;c.height=v.videoHeight;
    c.getContext('2d').drawImage(v,0,0);
    const blob=await new Promise(res=>c.toBlob(res,'image/jpeg',0.92));
    const file=new File([blob],'camera_scan.jpg',{type:'image/jpeg'});
    const ok=await dec([file]);
    if(ok){stopLiveCam();}
    else if(silent){$('o2').textContent='Scanning camera feed — keep all 4 circular corner bullseyes inside view…';}
  }finally{camBusy=false;}
}
async function toggleLiveCam(){
  if(camStream){stopLiveCam();return;}
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){
    $('o2').textContent='Live viewfinder requires HTTPS or localhost. Use the green "Take Camera Photo" button above instead!';
    return;
  }
  try{
    camStream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1920},height:{ideal:1080}}});
    $('camVid').srcObject=camStream;
    $('camBox').style.display='block';
    $('camBtn').textContent='Stop Camera';
    $('o2').textContent='Camera active — auto-scanning frames…';
    camTimer=setInterval(()=>snapScan(true),1600);
  }catch(err){
    $('o2').textContent='Camera access denied or requires HTTPS ('+err.message+'). Use "Take Camera Photo" above!';
  }
}
</script>
</body>
</html>
"""


def serve(port: int = 8010):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    root = Path("sigil_web")
    root.mkdir(exist_ok=True)
    jobs = {}
    jobs_lock = threading.Lock()
    lan_ip = _local_lan_ip()
    html_page = HTML_TEMPLATE.replace("__LAN_IP__", lan_ip).replace("__PORT__", str(port))

    def _stream_to_file(rfile, clen: int, dst: Path):
        rem = clen
        with open(dst, "wb") as f:
            while rem > 0:
                chunk = rfile.read(min(1024 * 1024, rem))
                if not chunk: break
                f.write(chunk)
                rem -= len(chunk)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def _send(self, code: int, body, ctype: str = "application/json"):
            if isinstance(body, dict): body = json.dumps(body).encode("utf-8")
            elif isinstance(body, str): body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            p = u.path
            if p == "/":
                return self._send(200, html_page, "text/html; charset=utf-8")
            if p.startswith("/job/"):
                jid = p.split("/job/", 1)[1]
                with jobs_lock:
                    j = jobs.get(jid, dict(status="error", error="Unknown job"))
                return self._send(200, j)
            rel = p.lstrip("/").replace("..", "")
            fp = (root / rel).resolve()
            if not str(fp).startswith(str(root.resolve())) or not fp.exists() or not fp.is_file():
                return self._send(404, "not found", "text/plain")
            suf = fp.suffix.lower()
            ctype = {
                ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg", ".webp": "image/webp", ".avif": "image/avif",
                ".mp4": "video/mp4", ".webm": "video/webm", ".zip": "application/zip",
                ".json": "application/json",
            }.get(suf, "application/octet-stream")
            sz = fp.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(sz))
            if ctype == "application/octet-stream":
                self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
            self.end_headers()
            with open(fp, "rb") as f:
                while True:
                    buf = f.read(1024 * 1024)
                    if not buf: break
                    self.wfile.write(buf)

        def do_POST(self):
            u = urlparse(self.path); p = u.path; qs = parse_qs(u.query)
            clen = int(self.headers.get("Content-Length", 0))
            try:
                if p == "/encode_stream":
                    fname = Path(unquote(qs.get("name", ["upload.bin"])[0])).name or "upload.bin"
                    psize = qs.get("page_size", ["balanced"])[0]
                    red = float(qs.get("red", ["0.35"])[0])
                    imgcomp = qs.get("imgcomp", ["1"])[0] != "0"
                    imgtarget = int(qs.get("imgtarget", ["2100"])[0])
                    vidtarget = int(qs.get("vidtarget", ["120000"])[0])
                    profname = qs.get("profile", [""])[0] or None
                    d = root / (time.strftime("code_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6])
                    d.mkdir(parents=True, exist_ok=True)
                    src = d / fname
                    _stream_to_file(self.rfile, clen, src)
                    if imgcomp and src.suffix.lower() in VIDEO_EXTS and src.stat().st_size > vidtarget and psize == "balanced":
                        psize = "max"
                    jid = uuid.uuid4().hex[:12]
                    with jobs_lock:
                        jobs[jid] = dict(status="running", done=0, total=1, message="Compressing media & crafting 1-bit GRID modules…")

                    def _run_enc():
                        try:
                            def _prog(done, tot):
                                with jobs_lock:
                                    jobs[jid] = dict(status="running", done=done, total=tot, message=f"Rendering page {done}/{tot}…")
                            pages, man = encode_file(
                                src, d, page_size=psize, redundancy=red,
                                compress_images=imgcomp, img_target_bytes=imgtarget,
                                vid_target_bytes=vidtarget, progress_cb=_prog, profile=profname,
                            )
                            base = "/" + d.relative_to(root).as_posix() + "/"
                            with jobs_lock:
                                jobs[jid] = dict(
                                    status="done", manifest=man,
                                    pdf=base + "codebook.pdf", zip=base + "pages.zip",
                                    pageUrls=[base + pg.name for pg in pages],
                                )
                        except Exception as ex:
                            with jobs_lock:
                                jobs[jid] = dict(status="error", error=str(ex))

                    threading.Thread(target=_run_enc, daemon=True).start()
                    return self._send(200, dict(job_id=jid))

                if p == "/decode_start":
                    sid = time.strftime("dec_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
                    (root / sid).mkdir(parents=True, exist_ok=True)
                    return self._send(200, dict(sid=sid))

                if p == "/decode_add":
                    sid = qs.get("sid", [""])[0].replace("..", "")
                    fname = Path(unquote(qs.get("name", ["page.png"])[0])).name or "page.png"
                    sdir = root / sid
                    if not sdir.exists():
                        return self._send(200, dict(error="Invalid decode session"))
                    _stream_to_file(self.rfile, clen, sdir / fname)
                    return self._send(200, dict(ok=True))

                if p == "/decode_run":
                    sid = qs.get("sid", [""])[0].replace("..", "")
                    sdir = root / sid
                    if not sdir.exists():
                        return self._send(200, dict(error="Invalid decode session"))
                    in_files = sorted(f for f in sdir.iterdir() if f.is_file())
                    jid = uuid.uuid4().hex[:12]
                    with jobs_lock:
                        jobs[jid] = dict(status="running", done=0, total=len(in_files), message="Scanning Thermal/Camera Crests…")

                    def _run_dec():
                        try:
                            def _prog(done, tot):
                                with jobs_lock:
                                    jobs[jid] = dict(status="running", done=done, total=tot, message=f"Decoded page {done}/{tot}…")
                            name, out_fp, st = decode_inputs(in_files, progress_cb=_prog, out_file_dir=sdir)
                            rel = "/" + out_fp.relative_to(root).as_posix()
                            res = dict(status="done", name=name, file=rel, stats=st)
                            if Path(name).suffix.lower() in (".avif", ".webp"):
                                png_name = Path(name).stem + ".png"
                                png_fp = sdir / png_name
                                Image.open(out_fp).save(png_fp)
                                res["png_file"] = "/" + png_fp.relative_to(root).as_posix()
                                res["png_name"] = png_name
                            with jobs_lock:
                                jobs[jid] = res
                        except Exception as ex:
                            with jobs_lock:
                                jobs[jid] = dict(status="error", error=str(ex))

                    threading.Thread(target=_run_dec, daemon=True).start()
                    return self._send(200, dict(job_id=jid))
            except Exception as ex:
                return self._send(200, dict(error=str(ex)))
            return self._send(404, dict(error="unknown endpoint"))

    print(f"SIGIL-ORBIT Studio running at http://127.0.0.1:{port} and http://{lan_ip}:{port}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


# ----------------------------------------------------------------------------
# CLI Entrypoint
# ----------------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd = sys.argv[1]
    if cmd == "selftest":
        sys.exit(0 if selftest() else 1)
    elif cmd == "serve":
        serve(int(sys.argv[2]) if len(sys.argv) > 2 else 8010)
    elif cmd == "encode":
        ap = argparse.ArgumentParser(prog="sigil_code.py encode")
        ap.add_argument("src", help="Input file, image, or video")
        ap.add_argument("out_dir", nargs="?", default="sigil_out")
        ap.add_argument("--page-size", choices=["compact", "balanced", "large", "max"], default="balanced")
        ap.add_argument("--red", type=float, default=0.35)
        ap.add_argument("--no-img-compress", action="store_true")
        ap.add_argument("--img-target", type=int, default=2100)
        ap.add_argument("--vid-target", type=int, default=120000)
        ap.add_argument("--profile", choices=_gs.PROFILE_CHOICES, default=None,
                        help="enable the 16-symbol glyph language (COMPACT/STANDARD/HIGH_RELIABILITY)")
        args = ap.parse_args(sys.argv[2:])
        paths, man = encode_file(
            Path(args.src), Path(args.out_dir),
            page_size=args.page_size, redundancy=args.red,
            compress_images=not args.no_img_compress,
            img_target_bytes=args.img_target, vid_target_bytes=args.vid_target,
            profile=args.profile,
            progress_cb=lambda d, t: print(f"  page {d}/{t}", end="\r", flush=True),
        )
        print()
        print(json.dumps(man, indent=2))
        print(f"Saved {len(paths)} page(s) + codebook.pdf + pages.zip -> {args.out_dir}")
    elif cmd == "decode":
        ap = argparse.ArgumentParser(prog="sigil_code.py decode")
        ap.add_argument("inputs", nargs="+")
        ap.add_argument("-o", "--out", default=None)
        args = ap.parse_args(sys.argv[2:])
        name, raw, st = decode_inputs(args.inputs)
        out_fp = Path(args.out or ("decoded_" + name))
        out_fp.write_bytes(raw)
        print(f"Decoded -> {out_fp} ({len(raw)} bytes, sha256={st['sha256'][:16]}…, {st['elapsed_s']}s)")
    else:
        print(f"Unknown command: {cmd}\n")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
