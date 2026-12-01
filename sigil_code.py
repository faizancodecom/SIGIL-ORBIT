#!/usr/bin/env python3
"""
SIGIL 4.0 (SIGIL-NEXUS) — Compact High-Density Printable & Camera-Scannable Code.

Created by Faizan (FAIZAN DEV).

Architecture:
  * Three optical modes on one unified grid (N x N modules, N >= 20):
      - chroma4 (default): 4-color Sigil tiles, 2 bits/module (2x QR density)
      - chroma8:           8-color Sigil tiles, 3 bits/module (3x QR density)
      - mono:              1-bit B&W connected Sigil lattice (print/photocopy safe)
  * True GF(2^8) Error-and-Erasure Reed-Solomon (Berlekamp-Massey + Forney)
    with soft-confidence erasure flagging and coprime byte interleaving across
    the entire grid — zero inner per-chunk CRC waste.
  * Compact 64-bit (8-byte) binary B&W metadata header with 24-bit CRC (2x or 4x
    copies), carrying mode, compression, data type, N, byte length, ECC tier.
  * Smart container + raw-deflate / raw-LZMA2 + AVIF/WebP image + FFmpeg MP4
    compression so photos, HTML, JSON, and short video+audio fit on ONE crisp code.
  * Adaptive pixel sizing (~260-900 px typical) + A4 100%-scale PDF export.

Usage:
    python sigil_code.py selftest
    python sigil_code.py serve [port]
    python sigil_code.py encode <file> [out_dir] [--mode chroma4|chroma8|mono] [--ecc compact|balanced|strong|armored] [--cell-px N]
    python sigil_code.py decode <files_or_pdf_or_zip...> [-o out_path]
    python sigil_code.py info <image_or_pdf>
    python sigil_code.py --version
"""

from __future__ import annotations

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
from PIL import Image, ImageOps
from scipy import ndimage

import sigil_symbols as ss

Image.MAX_IMAGE_PIXELS = None

__version__ = "4.0.0"
VERSION = ss.VERSION
MAGIC_NIBBLE = 0x4

ECC_TIERS = (15, 20, 35, 45, 60, 80, 100, 130)
ECC_PRESETS = {
    "compact": 20,
    "balanced": 35,
    "strong": 60,
    "armored": 100,
    "max": 130,
}
DEFAULT_ECC = "balanced"
DEFAULT_MODE = "chroma4"

MOBILE_MAX_GRID = 220

DATATYPES = {
    ".txt": 1, ".md": 1, ".log": 1, ".csv": 1, ".json": 2, ".xml": 2,
    ".yaml": 2, ".yml": 2, ".url": 1, ".html": 2, ".htm": 2,
    ".png": 3, ".jpg": 3, ".jpeg": 3, ".webp": 3, ".bmp": 3, ".gif": 3,
    ".avif": 3, ".tif": 3, ".tiff": 3,
    ".mp4": 4, ".mov": 4, ".mkv": 4, ".avi": 4, ".webm": 4, ".m4v": 4, ".3gp": 4,
    ".mp3": 5, ".wav": 5, ".ogg": 5, ".m4a": 5, ".opus": 5, ".aac": 5,
}
DATATYPE_NAMES = {0: "binary", 1: "text", 2: "structured", 3: "image", 4: "video", 5: "audio"}
TEXT_EXTS = {".txt", ".md", ".json", ".csv", ".log", ".url", ".xml", ".yaml", ".yml", ".html", ".htm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".3gp"}


# ---------------------------------------------------------------------------
# Checksums & GF(2^8) Berlekamp-Massey + Forney Error-and-Erasure Reed-Solomon
# ---------------------------------------------------------------------------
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

_GEN_POLY_CACHE: dict[int, np.ndarray] = {}
_LOG_VAND_CACHE: dict[tuple[int, int], np.ndarray] = {}


def _gf_poly_mul(p: list[int], q: list[int]) -> list[int]:
    r = [0] * (len(p) + len(q) - 1)
    for j, qj in enumerate(q):
        if qj:
            row = GF8_MUL[qj]
            for i, pi in enumerate(p):
                r[i + j] ^= int(row[pi])
    return r


def _gf_poly_eval(p: list[int], x: int) -> int:
    y = 0
    row = GF8_MUL[:, x]
    for c in reversed(p):
        y = int(row[y]) ^ c
    return y


def rs_generator_poly(nsym: int) -> np.ndarray:
    """Generator polynomial g(x) = prod_{i=0}^{nsym-1} (x + alpha^i) reversed [g_{nsym-1}..g_0]."""
    g = _GEN_POLY_CACHE.get(nsym)
    if g is None:
        poly = [1]
        for i in range(nsym):
            poly = _gf_poly_mul(poly, [int(GF8_EXP[i]), 1])
        g = np.array(poly[-2::-1], dtype=np.uint8)
        _GEN_POLY_CACHE[nsym] = g
    return g


def rs_encode_block(msg: bytes, nsym: int) -> bytes:
    """Systematic RS codeword: msg[0..k-1] followed by nsym parity bytes."""
    g_rev = rs_generator_poly(nsym)
    k = len(msg)
    rem = np.zeros(k + nsym, dtype=np.uint8)
    rem[:k] = np.frombuffer(msg, dtype=np.uint8)
    for i in range(k):
        coef = int(rem[i])
        if coef:
            rem[i + 1:i + 1 + nsym] ^= GF8_MUL[coef, g_rev]
    return msg + rem[k:].tobytes()


def _vand_logs(n: int, nsym: int) -> np.ndarray:
    key = (n, nsym)
    v = _LOG_VAND_CACHE.get(key)
    if v is None:
        j = np.arange(nsym, dtype=np.int32)[:, None]
        p = np.arange(n - 1, -1, -1, dtype=np.int32)[None, :]
        v = (j * p) % 255
        _LOG_VAND_CACHE[key] = v
    return v


def _rs_syndromes(cw_arr: np.ndarray | list[int], nsym: int) -> list[int]:
    cw = np.asarray(cw_arr, dtype=np.uint8)
    nz = np.nonzero(cw)[0]
    if len(nz) == 0:
        return [0] * nsym
    v_log = _vand_logs(len(cw), nsym)[:, nz]
    c_log = GF8_LOG[cw[nz]].astype(np.int32)[None, :]
    terms = GF8_EXP[v_log + c_log]
    return np.bitwise_xor.reduce(terms, axis=1).tolist()


def _rs_decode_core(cw_in: list[int], nsym: int, erase_pos: list[int]) -> bytes:
    """Error-and-erasure Berlekamp-Massey + vectorized Chien + Forney over GF(2^8)."""
    cw = np.array(cw_in, dtype=np.uint8)
    n = len(cw)
    syn = _rs_syndromes(cw, nsym)
    if max(syn) == 0:
        return cw.tobytes()
    if len(erase_pos) > nsym:
        raise ValueError("Too many erasures")

    gamma = [1]
    for i in erase_pos:
        p = n - 1 - i
        gamma = _gf_poly_mul(gamma, [1, int(GF8_EXP[p])])

    err_loc = list(gamma)
    old_loc = list(gamma)
    synd_shift = len(erase_pos)

    for i in range(nsym - synd_shift):
        k = i + synd_shift
        delta = syn[k]
        for j in range(1, len(err_loc)):
            delta ^= int(GF8_MUL[err_loc[j], syn[k - j]])
        old_loc = [0] + old_loc
        if delta != 0:
            if len(old_loc) > len(err_loc):
                mul_d = GF8_MUL[delta]
                inv_d = GF8_MUL[int(GF8_INV[delta])]
                new_loc = [int(mul_d[c]) for c in old_loc]
                old_loc = [int(inv_d[c]) for c in err_loc]
                err_loc = new_loc
            if len(old_loc) > len(err_loc):
                err_loc.extend([0] * (len(old_loc) - len(err_loc)))
            mul_d = GF8_MUL[delta]
            for j, c in enumerate(old_loc):
                err_loc[j] ^= int(mul_d[c])

    while len(err_loc) > 1 and err_loc[-1] == 0:
        err_loc.pop()

    deg = len(err_loc) - 1
    if (deg - synd_shift) * 2 + synd_shift > nsym:
        raise ValueError("Too many errors to locate")

    # Vectorized Chien search across all n positions
    inv_xs = GF8_EXP[(255 - np.arange(n - 1, -1, -1, dtype=np.int32)) % 255]
    y = np.zeros(n, dtype=np.uint8)
    for c in reversed(err_loc):
        y = GF8_MUL[y, inv_xs] ^ np.uint8(c)
    err_indices = np.nonzero(y == 0)[0]
    if len(err_indices) != deg:
        raise ValueError("Chien root count mismatch")

    omega = _gf_poly_mul(syn, err_loc)[:nsym]
    err_deriv = [err_loc[j] if j % 2 == 1 else 0 for j in range(1, len(err_loc))] or [0]

    for i in err_indices:
        ii = int(i)
        p = n - 1 - ii
        X = int(GF8_EXP[p])
        inv_x = int(inv_xs[ii])
        num = _gf_poly_eval(omega, inv_x)
        den = _gf_poly_eval(err_deriv, inv_x)
        if den == 0:
            raise ValueError("Forney zero denominator")
        mag = int(GF8_MUL[X, int(GF8_MUL[num, int(GF8_INV[den])])])
        cw[ii] ^= np.uint8(mag)

    if max(_rs_syndromes(cw, nsym)) != 0:
        raise ValueError("RS syndrome verification failed")
    return cw.tobytes()


def rs_decode_block_soft(cw_bytes: bytes, conf: np.ndarray, kb: int, rb: int) -> bytes:
    """
    Decode one RS(kb+rb, kb) codeword using soft module confidences.
    Tries clean syndrome fast path first, then soft-erasure flagging, then
    error-only BM and progressive erasure budgets until syndrome == 0.
    """
    cw = list(cw_bytes)
    syn = _rs_syndromes(cw, rb)
    if max(syn) == 0:
        return cw_bytes[:kb]

    order = np.argsort(conf, kind="mergesort")
    low_conf = [int(i) for i in order if conf[i] < 0.30]
    if len(low_conf) > rb:
        low_conf = low_conf[:rb]

    # Candidate erasure strategies ordered from sharpest to safest fallback
    # Only flag genuinely low-confidence bytes (never overwrite crystal-clear bytes)
    candidates: list[list[int]] = []
    if low_conf:
        candidates.append(low_conf)
    candidates.append([])  # pure error-only BM (fixes up to rb//2 unknown errors)
    for frac in (0.90, 0.75, 0.55, 0.35):
        cap = max(1, int(rb * frac))
        cand = [int(i) for i in order[:cap] if conf[i] < 0.48]
        if cand and cand not in candidates:
            candidates.append(cand)
    max_unc = [int(i) for i in order[:rb] if conf[i] < 0.52]
    if max_unc and max_unc not in candidates:
        candidates.append(max_unc)

    for er in candidates:
        try:
            dec = _rs_decode_core(cw, rb, er)
            return dec[:kb]
        except ValueError:
            continue
    raise ValueError(f"Block repair failed (needs <= {rb} erasures or <= {rb // 2} errors)")


def plan_rs_blocks(stream_bytes: int, red_pct: int) -> list[tuple[int, int]]:
    """Partition stream_bytes into balanced RS(k+r, k) blocks with k+r <= 255."""
    if stream_bytes <= 0:
        return [(1, max(4, int(math.ceil(red_pct / 100.0))))]
    max_k = min(180, max(16, int(round(240.0 / (1.0 + red_pct / 100.0)))))
    n_blk = max(1, (stream_bytes + max_k - 1) // max_k)
    base, rem = divmod(stream_bytes, n_blk)
    blocks = []
    for b in range(n_blk):
        kb = base + (1 if b < rem else 0)
        rb = max(4, int(math.ceil(kb * red_pct / 100.0)))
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


def normalize_ecc(ecc: str | int | None) -> int:
    if ecc is None:
        return ECC_PRESETS[DEFAULT_ECC]
    if isinstance(ecc, int):
        pct = int(ecc)
    else:
        key = str(ecc).strip().lower()
        if key in ECC_PRESETS:
            pct = ECC_PRESETS[key]
        else:
            pct = int(key.rstrip("%"))
    # Snap to closest supported tier >= pct (or highest)
    for t in ECC_TIERS:
        if t >= pct:
            return t
    return ECC_TIERS[-1]


# ---------------------------------------------------------------------------
# Smart Media & Container Compression
# ---------------------------------------------------------------------------
def _find_ffmpeg() -> str | None:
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
    for cap in (None, 1280, 960, 720, 512, 384, 288, 224):
        if cap is not None and max(w, h) <= cap:
            continue
        cur = im if cap is None else im.resize(
            (max(1, int(round(w * cap / max(w, h)))), max(1, int(round(h * cap / max(w, h))))),
            Image.Resampling.LANCZOS,
        )
        for q in (58, 45, 36, 28, 22, 16, 10):
            buf = io.BytesIO()
            try:
                cur.save(buf, "AVIF", quality=q, speed=6)
                cand, cname = buf.getvalue(), f"{stem}.avif"
            except Exception:
                buf = io.BytesIO()
                cur.save(buf, "WEBP", quality=q, method=6)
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
    tmp = Path(tempfile.mkdtemp(prefix="sigil_vid_"))
    try:
        inp, outp = tmp / Path(orig_name).name, tmp / f"{stem}_compact.mp4"
        inp.write_bytes(raw)
        dur = max(1.0, _probe_video_duration(ff, inp))
        kbps = max(22, min(320, int((target_bytes * 8) / dur / 1000.0 * 0.90)))
        vcodecs = [
            ["-c:v", "h264_mf", "-pix_fmt", "yuv420p"],
            ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p"],
            ["-c:v", "mpeg4"],
        ]
        a24 = ["-c:a", "aac", "-b:a", "24k", "-ac", "1"]
        a16 = ["-c:a", "aac", "-b:a", "16k", "-ar", "16000", "-ac", "1"]
        a8 = ["-c:a", "aac", "-b:a", "8k", "-ar", "8000", "-ac", "1"]
        tiers = [
            (320 if target_bytes <= 220000 else 480, 12 if dur >= 6.0 else 15, a24, kbps),
            (240, 8, a16, max(10, int(kbps * 0.6))),
            (160, 6, a16, max(7, int(kbps * 0.35))),
            (96, 4, a8, 6),
            (64, 3, a8, 4),
        ]
        best = None
        for width_cap, fps_cap, audio, br in tiers:
            for vc in vcodecs:
                cmd = [ff, "-y", "-i", str(inp), "-map", "0:v:0", "-map", "0:a?",
                       "-vf", f"scale='min({width_cap},iw)':-2,fps={fps_cap}",
                       *vc, "-b:v", f"{br}k", *audio, "-movflags", "+faststart", str(outp)]
                try:
                    subprocess.run(cmd, capture_output=True, timeout=180)
                except Exception:
                    continue
                if not outp.exists():
                    continue
                sz = outp.stat().st_size
                if not (1000 < sz < len(raw)):
                    continue
                if sz <= target_bytes:
                    return outp.read_bytes(), f"{stem}.mp4", True
                if best is None or sz < len(best):
                    best = outp.read_bytes()
        if best is not None:
            return best, f"{stem}.mp4", True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return raw, orig_name, False


def _uleb_enc(n: int) -> bytes:
    out = bytearray()
    v = int(n)
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)
    return bytes(out)


def _uleb_dec(buf: bytes, pos: int) -> tuple[int, int]:
    val, shift = 0, 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _pack_container(data: bytes, name: str) -> bytes:
    nb = name.encode("utf-8")[:240]
    return _uleb_enc(len(nb)) + nb + _uleb_enc(len(data)) + struct.pack("<I", crc32_bytes(data)) + data


def _unpack_container(container: bytes) -> tuple[str, bytes]:
    nlen, pos = _uleb_dec(container, 0)
    name = container[pos:pos + nlen].decode("utf-8", errors="replace")
    pos += nlen
    raw_len, pos = _uleb_dec(container, pos)
    raw_crc = struct.unpack_from("<I", container, pos)[0]
    pos += 4
    raw = container[pos:pos + raw_len]
    if len(raw) != raw_len or crc32_bytes(raw) != raw_crc:
        raise ValueError("CRC32 mismatch on reconstructed file")
    return name, raw


def _smart_compress(payload: bytes) -> tuple[bytes, int]:
    n = len(payload)
    if n < 24:
        return payload, 0
    best, cid = payload, 0
    if n <= 25 * 1024 * 1024:
        co = zlib.compressobj(level=9, wbits=-15)
        z = co.compress(payload) + co.flush()
        if len(z) < len(best):
            best, cid = z, 1
        if n <= 2 * 1024 * 1024:
            lz = lzma.compress(payload, format=lzma.FORMAT_RAW,
                               filters=[{"id": lzma.FILTER_LZMA2, "preset": 5}])
            if len(lz) < len(best):
                best, cid = lz, 2
    return best, cid


def _smart_decompress(stream: bytes, comp_id: int) -> bytes:
    if comp_id == 0:
        return stream
    if comp_id == 1:
        return zlib.decompress(stream, wbits=-15)
    if comp_id == 2:
        return lzma.decompress(stream, format=lzma.FORMAT_RAW,
                               filters=[{"id": lzma.FILTER_LZMA2}])
    raise ValueError(f"Unsupported compression id {comp_id}")


# ---------------------------------------------------------------------------
# Compact 64-bit Header (8 bytes, 24-bit CRC)
# ---------------------------------------------------------------------------
def pack_header(mode: int, comp: int, dtype: int, ecc_pct: int, N: int, stream_bytes: int) -> np.ndarray:
    ecc_idx = ECC_TIERS.index(normalize_ecc(ecc_pct))
    n_half = N // 2
    if not (0 <= stream_bytes < (1 << 18)):
        raise ValueError(f"Stream size {stream_bytes} exceeds 18-bit single-page limit")
    val40 = (
        ((MAGIC_NIBBLE & 0xF) << 36)
        | ((mode & 0x3) << 34)
        | ((comp & 0x3) << 32)
        | ((dtype & 0x7) << 29)
        | ((ecc_idx & 0x7) << 26)
        | ((n_half & 0xFF) << 18)
        | (stream_bytes & 0x3FFFF)
    )
    hdr5 = val40.to_bytes(5, "big")
    crc24 = (zlib.crc32(hdr5) & 0xFFFFFF).to_bytes(3, "big")
    body = hdr5 + crc24
    return np.unpackbits(np.frombuffer(body, dtype=np.uint8), bitorder="big")


def unpack_header(bits64: np.ndarray) -> dict | None:
    if len(bits64) < ss.HEADER_BITS:
        return None
    body = np.packbits(np.asarray(bits64[:ss.HEADER_BITS], dtype=np.uint8), bitorder="big").tobytes()
    hdr5, crc_got = body[:5], int.from_bytes(body[5:8], "big")
    if (zlib.crc32(hdr5) & 0xFFFFFF) != crc_got:
        return None
    val40 = int.from_bytes(hdr5, "big")
    magic = (val40 >> 36) & 0xF
    if magic != MAGIC_NIBBLE:
        return None
    mode = (val40 >> 34) & 0x3
    if mode not in ss.BITS_PER_MODULE:
        return None
    comp = (val40 >> 32) & 0x3
    if comp > 2:
        return None
    dtype = (val40 >> 29) & 0x7
    ecc_idx = (val40 >> 26) & 0x7
    N = ((val40 >> 18) & 0xFF) * 2
    if not (ss.MIN_N <= N <= ss.MAX_N):
        return None
    stream_bytes = val40 & 0x3FFFF
    return dict(
        mode=mode, comp=comp, dtype=dtype, ecc_pct=ECC_TIERS[ecc_idx],
        N=N, stream_bytes=stream_bytes,
    )


# ---------------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------------
def _fit_page(stream_len: int, mode: int, target_red: int):
    """Find smallest even grid N and strongest ECC tier that fits cleanly."""
    for red in (target_red, *(t for t in reversed(ECC_TIERS) if t < target_red)):
        blks = plan_rs_blocks(stream_len, red)
        total_bytes = sum(kb + rb for kb, rb in blks)
        N = ss.MIN_N
        while N <= ss.MAX_N and ss.page_capacity_bytes(N, mode) < total_bytes:
            N += 2
        if N <= ss.MAX_N:
            # Free ECC upgrade inside the ALREADY-allocated grid N (zero size penalty!)
            best_red, best_blks, best_total = red, blks, total_bytes
            cap_bytes = ss.page_capacity_bytes(N, mode)
            max_auto = 100 if target_red <= 100 else 130
            for up_red in ECC_TIERS:
                if up_red <= red or up_red > max_auto:
                    continue
                up_blks = plan_rs_blocks(stream_len, up_red)
                up_tot = sum(kb + rb for kb, rb in up_blks)
                if up_tot <= cap_bytes:
                    best_red, best_blks, best_total = up_red, up_blks, up_tot
            return best_red, best_blks, best_total, N
    raise ValueError("Payload too large for one SIGIL 4.0 page")


def encode_file(
    src_path: Path,
    out_dir: Path,
    compress_images: bool = True,
    img_target_bytes: int = 2100,
    vid_target_bytes: int = 120000,
    progress_cb=None,
    make_pdf: bool = True,
    make_zip: bool = True,
    cell_px: int | None = None,
    mode: str | int = DEFAULT_MODE,
    ecc: str | int = DEFAULT_ECC,
):
    """Encode any file onto one compact, high-density SIGIL 4.0 page."""
    t0 = time.perf_counter()
    src_path, out_dir = Path(src_path), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mode_id = ss.normalize_mode(mode)
    target_red = normalize_ecc(ecc)

    raw_orig = src_path.read_bytes()
    raw, stored_name, media_compressed = raw_orig, src_path.name, False
    suf = src_path.suffix.lower()

    if compress_images and suf in IMAGE_EXTS and len(raw) > 900:
        raw, stored_name, media_compressed = compress_image_smart(raw, src_path.name, img_target_bytes)

    container = _pack_container(raw, stored_name)
    stream, comp_id = _smart_compress(container)

    if compress_images and suf in VIDEO_EXTS and len(raw_orig) > vid_target_bytes:
        cand, cname, changed = compress_video_smart(raw_orig, src_path.name, vid_target_bytes)
        if changed:
            raw, stored_name, media_compressed = cand, cname, True
            container = _pack_container(raw, stored_name)
            stream, comp_id = _smart_compress(container)

    stream_len = len(stream)
    red_pct, blks, total_bytes, N = _fit_page(stream_len, mode_id, target_red)
    eff_cell = ss.normalize_cell_px(cell_px, N, mode_id)

    # Encode RS blocks
    pos = 0
    codewords = []
    for kb, rb in blks:
        block_msg = stream[pos:pos + kb]
        if len(block_msg) < kb:
            block_msg = block_msg + b"\x00" * (kb - len(block_msg))
        codewords.append(rs_encode_block(block_msg, rb))
        pos += kb
    logical = np.frombuffer(b"".join(codewords), dtype=np.uint8)
    assert len(logical) == total_bytes

    # Coprime byte permutation across the entire grid
    idx = np.arange(total_bytes, dtype=np.int64)
    perm = (idx * coprime_stride(total_bytes)) % total_bytes
    phys_bytes = logical[perm].tobytes()

    dtype_id = DATATYPES.get(suf, 0)
    hdr_bits = pack_header(mode_id, comp_id, dtype_id, red_pct, N, stream_len)
    data_mods = ss.bytes_to_modules(phys_bytes, mode_id)
    rgb = ss.render_page(N, mode_id, hdr_bits, data_mods, cell_px=eff_cell)

    fp = out_dir / "page_0000.png"
    if mode_id == ss.MODE_MONO:
        Image.fromarray(rgb[:, :, 0], mode="L").convert("1", dither=Image.Dither.NONE).save(fp, optimize=True)
    else:
        Image.fromarray(rgb, mode="RGB").save(fp, optimize=True)

    pdf = StreamingPDFWriter(out_dir / "codebook.pdf") if make_pdf else None
    if pdf is not None:
        pdf.add_image(rgb[:, :, 0] if mode_id == ss.MODE_MONO else rgb)
        pdf.close()
    if make_zip:
        with zipfile.ZipFile(out_dir / "pages.zip", "w", compression=zipfile.ZIP_STORED) as zf:
            zf.write(fp, arcname=fp.name)
    if progress_cb:
        progress_cb(1, 1)

    parity_bytes = total_bytes - stream_len
    recovery_pct = round(100.0 * parity_bytes / max(total_bytes, 1), 1)
    manifest = dict(
        format=ss.FORMAT_NAME,
        pattern=f"{ss.MODE_NAMES[mode_id].upper()}-{ss.BITS_PER_MODULE[mode_id]}BIT",
        mode=ss.MODE_NAMES[mode_id],
        bits_per_module=ss.BITS_PER_MODULE[mode_id],
        version=VERSION,
        name=stored_name,
        orig_name=src_path.name,
        orig_bytes=len(raw_orig),
        payload_bytes=len(raw),
        stream_bytes=stream_len,
        total_encoded_bytes=total_bytes,
        img_compressed=media_compressed,
        compression=["raw", "deflate", "lzma2"][comp_id],
        data_type=DATATYPE_NAMES[dtype_id],
        total_bits=len(raw) * 8,
        read_direction="serpentine-row-major",
        redundancy_pct=red_pct,
        parity_pct=round(100.0 * parity_bytes / max(stream_len, 1), 1),
        damage_recovery_pct=recovery_pct,
        header_copies=ss.header_copy_count(N),
        anchor_count=len(ss.anchor_uvs(N)),
        pages=1,
        first_grid=f"{N}x{N}",
        first_px=f"{rgb.shape[1]}x{rgb.shape[0]}",
        cell_px=eff_cell,
        mobile_ready=N <= MOBILE_MAX_GRID,
        rs_blocks=len(blks),
        source_bytes=stream_len,
        parity_bytes=parity_bytes,
        file_id=crc16_ccitt(stream),
        sha256=hashlib.sha256(raw).hexdigest(),
        elapsed_s=round(time.perf_counter() - t0, 3),
    )
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return [fp], manifest


# ---------------------------------------------------------------------------
# Decoder — Bullseyes, Local Illumination, Color Calibration, Soft RS Repair
# ---------------------------------------------------------------------------
def _solve_otsu(gray: np.ndarray) -> float:
    g8 = np.clip(gray, 0, 255).astype(np.uint8)
    hist = np.bincount(g8.ravel(), minlength=256).astype(np.float64)
    total = hist.sum()
    if total == 0:
        return 128.0
    s = np.dot(np.arange(256), hist)
    wB = sumB = 0.0
    best, thr = -1.0, 128.0
    for i in range(256):
        wB += hist[i]
        if not wB:
            continue
        wF = total - wB
        if not wF:
            break
        sumB += i * hist[i]
        v = wB * wF * (sumB / wB - (s - sumB) / wF) ** 2
        if v > best:
            best, thr = v, float(i)
    return thr


def _otsu_float(vals: np.ndarray, lo_clip: float = 0.20, hi_clip: float = 0.80) -> float:
    v = np.clip(vals, 0.0, 1.0)
    if len(v) < 8:
        return 0.5
    bins = 64
    hist, edges = np.histogram(v, bins=bins, range=(0.0, 1.0))
    hist = hist.astype(np.float64)
    total = hist.sum()
    if total <= 0:
        return 0.5
    centers = 0.5 * (edges[:-1] + edges[1:])
    s = float(np.dot(centers, hist))
    wB = sumB = 0.0
    vars_b = np.full(bins, -1.0, dtype=np.float64)
    for i in range(bins):
        wB += hist[i]
        if not wB:
            continue
        wF = total - wB
        if not wF:
            break
        sumB += centers[i] * hist[i]
        vars_b[i] = wB * wF * (sumB / wB - (s - sumB) / wF) ** 2
    best = float(vars_b.max())
    if best <= 0.0:
        return 0.5
    # When crisp black/white leaves a flat valley, take the midpoint of tied max-variance bins
    tied = np.nonzero(vars_b >= best * (1.0 - 1e-7))[0]
    thr = float(centers[tied].mean())
    return float(np.clip(thr, lo_clip, hi_clip))


def _norm_points(pts: np.ndarray):
    c = pts.mean(axis=0)
    d = np.sqrt(((pts - c) ** 2).sum(axis=1)).mean()
    s = math.sqrt(2.0) / max(d, 1e-9)
    T = np.array([[s, 0.0, -s * c[0]], [0.0, s, -s * c[1]], [0.0, 0.0, 1.0]])
    ph = np.column_stack([pts, np.ones(len(pts))])
    q = (T @ ph.T).T
    return q[:, :2], T


def _fit_homography(src_dst: list):
    pts = np.asarray(src_dst, dtype=np.float64)
    if len(pts) < 4:
        return None
    sn, Ts = _norm_points(pts[:, :2])
    dn, Td = _norm_points(pts[:, 2:])
    A = []
    for (u, v), (x, y) in zip(sn, dn):
        A.append([u, v, 1.0, 0.0, 0.0, 0.0, -u * x, -v * x, -x])
        A.append([0.0, 0.0, 0.0, u, v, 1.0, -u * y, -v * y, -y])
    try:
        _, _, vt = np.linalg.svd(np.asarray(A, dtype=np.float64))
        h = vt[-1].reshape(3, 3)
        H = np.linalg.inv(Td) @ h @ Ts
    except np.linalg.LinAlgError:
        return None
    if abs(H[2, 2]) < 1e-12:
        return None
    H = H / H[2, 2]
    return np.asarray(H[0].tolist() + H[1].tolist() + H[2].tolist(), dtype=np.float64)


def _apply_h(H: np.ndarray, u: float, v: float) -> tuple[float, float]:
    den = H[6] * u + H[7] * v + 1.0
    if abs(den) < 1e-12:
        return float("nan"), float("nan")
    return ((H[0] * u + H[1] * v + H[2]) / den,
            (H[3] * u + H[4] * v + H[5]) / den)


def _local_illumination(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Smooth local background (paper) and local foreground (ink) maps across the
    image so shadows, flash glare, and uneven lighting normalize to [0, 1].
    """
    h, w = gray.shape
    ds = max(1, int(round(max(h, w) / 220.0)))
    sh, sw = max(16, h // ds), max(16, w // ds)
    small = np.asarray(
        Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8)).resize((sw, sh), Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    k = max(11, int(round(min(sw, sh) * 0.14)) | 1)
    bg_s = ndimage.gaussian_filter(ndimage.grey_dilation(small, size=(k, k)), sigma=k * 0.25)
    fg_s = ndimage.gaussian_filter(ndimage.grey_erosion(small, size=(k, k)), sigma=k * 0.25)
    bg = np.asarray(Image.fromarray(np.clip(bg_s, 0, 255).astype(np.uint8)).resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)
    fg = np.asarray(Image.fromarray(np.clip(fg_s, 0, 255).astype(np.uint8)).resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)
    return fg, bg


def _find_circular_anchors(gray: np.ndarray, thr=None, win_frac: float = 0.08):
    """Detect concentric bullseye anchors and estimate module pixel scale s_px."""
    h, w = gray.shape
    # Upsample compact images for crisp connected-component hole geometry
    if max(h, w) < 1100:
        scale = min(2.2, 1600.0 / max(h, w))
    else:
        scale = min(1.0, 4096.0 / max(h, w))
    sw, sh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    if abs(scale - 1.0) > 1e-3:
        gs = np.asarray(
            Image.fromarray(np.clip(gray, 0, 255).astype(np.uint8)).resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
    else:
        gs = gray.astype(np.float32)

    if thr is None:
        win = max(25, int(round(min(sw, sh) * win_frac)) | 1)
        loc = ndimage.uniform_filter(gs, size=win)
        sb = (loc - gs) > 15.0
    else:
        sb = gs < thr

    lab, n = ndimage.label(sb, structure=np.ones((3, 3), dtype=bool))
    if n < 3:
        raise ValueError("Bullseye anchors not found")

    ring_area_factor = math.pi * (ss.ANCHOR_OUT_R ** 2 - ss.ANCHOR_MID_R ** 2)
    cands = []
    for i, sl in enumerate(ndimage.find_objects(lab), start=1):
        if sl is None:
            continue
        yy, xx = sl
        bh, bw = yy.stop - yy.start, xx.stop - xx.start
        if bw < 8 or bh < 8 or bw > sw * 0.45 or bh > sh * 0.45:
            continue
        if not (0.55 <= bw / bh <= 1.80):
            continue
        comp = lab[sl] == i
        outer = int(comp.sum())
        fill = outer / float(bw * bh)
        if not (0.20 <= fill <= 0.78):
            continue
        # Circular outer ring should not occupy all four extreme bbox corners
        if comp[0, 0] and comp[0, -1] and comp[-1, 0] and comp[-1, -1]:
            continue
        y0, y1 = int(bh * 0.14), max(int(bh * 0.14) + 1, int(math.ceil(bh * 0.86)))
        x0, x1 = int(bw * 0.14), max(int(bw * 0.14) + 1, int(math.ceil(bw * 0.86)))
        roi = sb[yy.start + y0:yy.start + y1, xx.start + x0:xx.start + x1] & (~comp[y0:y1, x0:x1])
        inner = int(roi.sum())
        if inner < 2:
            continue
        ratio = inner / float(outer)
        if not (0.04 <= ratio <= 0.65):
            continue
        iy, ix = np.nonzero(roi)
        ibw, ibh = int(ix.max() - ix.min() + 1), int(iy.max() - iy.min() + 1)
        if ibw == 0 or ibh == 0 or not (0.50 <= ibw / ibh <= 2.00) or inner / float(ibw * ibh) < 0.42:
            continue
        icx, icy = float(ix.mean()) + x0, float(iy.mean()) + y0
        if abs(icx - bw * 0.5) > 0.18 * bw or abs(icy - bh * 0.5) > 0.18 * bh:
            continue
        cands.append(dict(
            x=(xx.start + icx + 0.5) / scale,
            y=(yy.start + icy + 0.5) / scale,
            outer_area=outer / (scale * scale),
            inner_area=inner / (scale * scale),
            diam_px=0.5 * (bw + bh) / scale,
            ratio=ratio,
        ))

    if len(cands) < 3:
        raise ValueError(f"Only {len(cands)} bullseye candidates found (need >= 3)")

    # Filter out smaller interior targets if present
    if len(cands) > 4:
        areas = sorted((c["outer_area"] for c in cands), reverse=True)
        ref_area = float(np.median(areas[:min(4, len(areas))]))
        filtered = [c for c in cands if c["outer_area"] >= 0.52 * ref_area]
        if len(filtered) >= 3:
            cands = filtered

    cands.sort(key=lambda c: -c["outer_area"])
    cands = cands[:16]
    # Outer diameter (2 * ANCHOR_OUT_R) is far less sensitive to threshold thickness bias than ring area
    s_vals = [c["diam_px"] / (2.0 * ss.ANCHOR_OUT_R) for c in cands]
    return cands, max(2.0, float(np.median(s_vals)))


def _dist(a, b) -> float:
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def _cross2(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * by - ay * bx


def _pick_corner_quad(cands: list):
    """Find best enclosing quadrilateral (4 corners) from bullseye candidates."""
    if len(cands) < 4:
        return None
    # The true diagonal between opposite corners is near the max pairwise distance
    pairs = []
    for i in range(len(cands)):
        for j in range(i + 1, len(cands)):
            pairs.append((_dist(cands[i], cands[j]), i, j))
    pairs.sort(reverse=True)
    best = None
    for diag, i0, j0 in pairs[:6]:
        p0, p1 = cands[i0], cands[j0]
        others = [cands[k] for k in range(len(cands)) if k not in (i0, j0)]
        for ai in range(len(others)):
            for bi in range(ai + 1, len(others)):
                p, q = others[ai], others[bi]
                dp, dq = _dist(p0, p), _dist(p0, q)
                bp, bq = _dist(p1, p), _dist(p1, q)
                if min(dp, dq, bp, bq) <= 0:
                    continue
                sides = (dp, dq, bp, bq)
                ratio = max(sides) / min(sides)
                if ratio > 1.38:
                    continue
                cp = _cross2(p["x"] - p0["x"], p["y"] - p0["y"], p1["x"] - p0["x"], p1["y"] - p0["y"])
                cq = _cross2(q["x"] - p0["x"], q["y"] - p0["y"], p1["x"] - p0["x"], p1["y"] - p0["y"])
                if cp * cq >= 0:
                    continue
                cos1 = abs((p["x"] - p0["x"]) * (q["x"] - p0["x"]) + (p["y"] - p0["y"]) * (q["y"] - p0["y"])) / (dp * dq)
                cos2 = abs((p["x"] - p1["x"]) * (q["x"] - p1["x"]) + (p["y"] - p1["y"]) * (q["y"] - p1["y"])) / (bp * bq)
                if cos1 > 0.40 or cos2 > 0.40:
                    continue
                # Prefer largest enclosing square-like quad
                score = (ratio - 1.0) + cos1 + cos2 - 0.15 * (diag / max(pairs[0][0], 1.0))
                if best is None or score < best[0]:
                    best = (score, p0, p1, p, q)
    if best is None:
        return None
    _, p0, p1, p, q = best
    if _cross2(p["x"] - p0["x"], p["y"] - p0["y"], q["x"] - p0["x"], q["y"] - p0["y"]) > 0:
        c_cw = [p0, p, p1, q]  # TL -> TR -> BR -> BL cycle
    else:
        c_cw = [p0, q, p1, p]
    # Rotate so largest inner core is tested first, plus the other 3 rotations as fallback
    tl_rank = max(range(4), key=lambda k: c_cw[k]["inner_area"] * (1.0 + c_cw[k]["ratio"]))
    out = []
    for shift in (tl_rank, (tl_rank + 1) % 4, (tl_rank + 2) % 4, (tl_rank + 3) % 4):
        tl, tr, br, bl = c_cw[shift], c_cw[(shift + 1) % 4], c_cw[(shift + 2) % 4], c_cw[(shift + 3) % 4]
        out.append([(0, tl), (1, tr), (2, bl), (3, br)])
    return out


_DIHEDRAL_8 = (
    (0, 1, 2, 3, 4, 5, 6, 7),
    (3, 2, 1, 0, 5, 4, 7, 6),
    (1, 3, 0, 2, 7, 6, 4, 5),
    (2, 0, 3, 1, 6, 7, 5, 4),
    (2, 3, 0, 1, 5, 4, 6, 7),
    (1, 0, 3, 2, 4, 5, 7, 6),
)

_ANCHOR_TMPL_8 = np.array([
    (0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0),
    (0.5, 0.0), (0.5, 1.0), (0.0, 0.5), (1.0, 0.5),
], dtype=np.float64)


def _match_candidates(projected: np.ndarray, cands: list, tol: float, tl, tl_idx: int):
    used = {tl_idx}
    matches = [(0, tl)]
    errs = []
    for ti in range(1, len(projected)):
        px, py = projected[ti]
        if not (math.isfinite(px) and math.isfinite(py)):
            continue
        best = None
        for j, c in enumerate(cands):
            if j in used:
                continue
            d = math.hypot(c["x"] - px, c["y"] - py)
            if d <= tol and (best is None or d < best[0]):
                best = (d, j)
        if best is not None:
            matches.append((ti, cands[best[1]]))
            used.add(best[1])
            errs.append(best[0])
    return matches, (float(np.mean(errs)) if errs else 0.0)


def _layout_hypotheses(cands: list, s_px: float):
    """Generate ordered (anchor_matches, s_px, n_est, err) hypotheses."""
    out = []
    quads = _pick_corner_quad(cands)
    if quads is not None:
        q0 = quads[0]
        tl, tr, bl, _ = [c for _, c in q0]
        d_top = _dist(tl, tr)
        d_left = _dist(tl, bl)
        n_est = int(round(0.5 * (d_top + d_left) / max(s_px, 2.0) + ss.ANCHOR_SIZE))
        for q in quads:
            out.append((q, s_px, n_est, 0.0))

    n = len(cands)
    if n == 3:
        # 3-corner parallelogram fallback when 1 corner is destroyed on small grids (N < 44)
        for ai in range(3):
            a = cands[ai]
            b, c = cands[(ai + 1) % 3], cands[(ai + 2) % 3]
            db, dc = _dist(a, b), _dist(a, c)
            if min(db, dc) <= 0:
                continue
            if not (0.72 <= db / dc <= 1.38):
                continue
            cos_a = abs((b["x"] - a["x"]) * (c["x"] - a["x"]) + (b["y"] - a["y"]) * (c["y"] - a["y"])) / (db * dc)
            if cos_a > 0.38:
                continue
            d = {"x": b["x"] + c["x"] - a["x"], "y": b["y"] + c["y"] - a["y"]}
            if _cross2(b["x"] - a["x"], b["y"] - a["y"], c["x"] - a["x"], c["y"] - a["y"]) < 0:
                b, c = c, b
            n_est = int(round(0.5 * (db + dc) / max(s_px, 2.0) + ss.ANCHOR_SIZE))
            c_cw = [a, b, d, c]
            for shift in range(4):
                out.append((
                    [(0, c_cw[shift]), (1, c_cw[(shift + 1) % 4]), (2, c_cw[(shift + 3) % 4]), (3, c_cw[(shift + 2) % 4])],
                    s_px, n_est, 0.5,
                ))
        return out

    if n < 4:
        return out

    max_dist = max(_dist(a, b) for i, a in enumerate(cands) for b in cands[i + 1:])
    tol = max(3.5 * s_px, 0.035 * max_dist)
    modes = (
        ((1.0, 0.0), (0.0, 1.0)),
        ((0.0, 1.0), (1.0, 0.0)),
        ((0.5, 0.0), (0.0, 0.5)),
        ((0.0, 0.5), (0.5, 0.0)),
    )
    seen = set()
    dmg_out = []
    for tl_idx, tl in enumerate(cands):
        others = [j for j in range(n) if j != tl_idx]
        for ai in range(len(others)):
            for bi in range(ai + 1, len(others)):
                a, b = cands[others[ai]], cands[others[bi]]
                for ta, tb in modes:
                    B = np.array([[a["x"] - tl["x"], b["x"] - tl["x"]],
                                  [a["y"] - tl["y"], b["y"] - tl["y"]]], dtype=np.float64)
                    A = np.array([[ta[0], tb[0]], [ta[1], tb[1]]], dtype=np.float64)
                    if abs(np.linalg.det(A)) < 1e-6:
                        continue
                    M = B @ np.linalg.inv(A)
                    sv = np.linalg.svd(M, compute_uv=False)
                    if sv[1] <= 1e-6 or sv[0] / sv[1] > 1.85:
                        continue
                    proj = np.array([(tl["x"] + M[0, 0] * t[0] + M[0, 1] * t[1],
                                      tl["y"] + M[1, 0] * t[0] + M[1, 1] * t[1])
                                     for t in _ANCHOR_TMPL_8])
                    matches, mean_err = _match_candidates(proj, cands, tol, tl, tl_idx)
                    if len(matches) < 4:
                        continue
                    n_ests = []
                    for ti, c in matches:
                        t = _ANCHOR_TMPL_8[ti]
                        norm = math.hypot(t[0], t[1])
                        if norm > 0.10:
                            n_ests.append(ss.ANCHOR_SIZE + _dist(tl, c) / (norm * max(s_px, 2.0)))
                    n_est = int(round(float(np.median(n_ests)))) if n_ests else 0
                    if not (ss.MIN_N - 6 <= n_est <= ss.MAX_N + 6):
                        continue
                    key = (tuple(sorted((ti, id(c)) for ti, c in matches)), n_est // 2)
                    if key in seen:
                        continue
                    seen.add(key)
                    for perm in _DIHEDRAL_8:
                        permuted = [(perm[ti], c) for ti, c in matches]
                        tl_cand = next((c for ti, c in permuted if ti == 0), None)
                        tl_score = (tl_cand["inner_area"] * (1.0 + tl_cand["ratio"])) if tl_cand is not None else 0.0
                        dmg_out.append((permuted, s_px, n_est, mean_err, tl_score))
    dmg_out.sort(key=lambda h: (-len(h[0]), -h[4], h[3]))
    out.extend([(m, sp, ne, er) for m, sp, ne, er, _ in dmg_out[:96]])
    return out


def _sample_bilinear(arr: np.ndarray, px: np.ndarray, py: np.ndarray) -> np.ndarray:
    h, w = arr.shape[:2]
    pxc = np.clip(px, 0.0, w - 1.001)
    pyc = np.clip(py, 0.0, h - 1.001)
    x0 = np.floor(pxc).astype(np.int32)
    y0 = np.floor(pyc).astype(np.int32)
    fx = (pxc - x0).astype(np.float32)
    fy = (pyc - y0).astype(np.float32)
    if arr.ndim == 2:
        return (
            arr[y0, x0] * (1 - fx) * (1 - fy)
            + arr[y0, x0 + 1] * fx * (1 - fy)
            + arr[y0 + 1, x0] * (1 - fx) * fy
            + arr[y0 + 1, x0 + 1] * fx * fy
        )
    fx = fx[:, None] if px.ndim == 1 else fx[..., None]
    fy = fy[:, None] if py.ndim == 1 else fy[..., None]
    return (
        arr[y0, x0] * (1 - fx) * (1 - fy)
        + arr[y0, x0 + 1] * fx * (1 - fy)
        + arr[y0 + 1, x0] * (1 - fx) * fy
        + arr[y0 + 1, x0 + 1] * fx * fy
    )


def _sample_module_centers(arr: np.ndarray, H: np.ndarray, rcs: np.ndarray, spread: float = 0.14) -> np.ndarray:
    """Sample module centers (tight 5-point cross when spread > 0, or exact center when small)."""
    u0 = np.asarray(rcs)[:, 1].astype(np.float64) + 0.5
    v0 = np.asarray(rcs)[:, 0].astype(np.float64) + 0.5
    if spread <= 0.0:
        den = H[6] * u0 + H[7] * v0 + 1.0
        px = (H[0] * u0 + H[1] * v0 + H[2]) / den
        py = (H[3] * u0 + H[4] * v0 + H[5]) / den
        return _sample_bilinear(arr, px, py)
    offs = ((0.0, 0.0), (-spread, 0.0), (spread, 0.0), (0.0, -spread), (0.0, spread))
    acc = None
    for du, dv in offs:
        u = u0 + du
        v = v0 + dv
        den = H[6] * u + H[7] * v + 1.0
        px = (H[0] * u + H[1] * v + H[2]) / den
        py = (H[3] * u + H[4] * v + H[5]) / den
        s = _sample_bilinear(arr, px, py)
        acc = s if acc is None else (acc + s)
    return acc / float(len(offs))


def _sample_ink_norm(gray: np.ndarray, fg_map: np.ndarray, bg_map: np.ndarray,
                     H: np.ndarray, rcs: np.ndarray) -> np.ndarray:
    """Sample locally normalized ink intensity in [0, 1] for module centers."""
    u0 = np.asarray(rcs)[:, 1].astype(np.float64) + 0.5
    v0 = np.asarray(rcs)[:, 0].astype(np.float64) + 0.5
    offs = ((0.0, 0.0), (-0.12, 0.0), (0.12, 0.0), (0.0, -0.12), (0.0, 0.12))
    acc = None
    for du, dv in offs:
        u = u0 + du
        v = v0 + dv
        den = H[6] * u + H[7] * v + 1.0
        px = (H[0] * u + H[1] * v + H[2]) / den
        py = (H[3] * u + H[4] * v + H[5]) / den
        val = _sample_bilinear(gray, px, py)
        fg = _sample_bilinear(fg_map, px, py)
        bg = _sample_bilinear(bg_map, px, py)
        ink = np.clip((bg - val) / np.maximum(bg - fg, 24.0), 0.0, 1.0)
        acc = ink if acc is None else (acc + ink)
    return (acc / float(len(offs))).astype(np.float32)


def _read_header_at(gray: np.ndarray, fg_map: np.ndarray, bg_map: np.ndarray,
                    H: np.ndarray, N: int):
    """Read binary B&W header copies and validate independently via 24-bit CRC."""
    hrc, _ = ss.page_order(N, ss.MODE_MONO)
    ink = _sample_ink_norm(gray, fg_map, bg_map, H, hrc)
    h_mask = ss._whiten_grid(hrc, 1)

    n_copies = ss.header_copy_count(N)
    # Try adaptive Otsu threshold first, then fixed 0.5 fallback
    for thr in (_otsu_float(ink, 0.18, 0.85), 0.50):
        bits = (ink > thr).astype(np.uint8) ^ h_mask
        conf = np.clip(np.abs(ink - thr) / max(thr, 1.0 - thr, 0.15), 0.0, 1.0)
        copies = bits.reshape(n_copies, ss.HEADER_BITS)
        cconf = conf.reshape(n_copies, ss.HEADER_BITS)

        valid: dict[tuple, int] = {}
        for i in range(n_copies):
            cand = unpack_header(copies[i])
            if cand is not None and cand["N"] == N:
                key = tuple(sorted(cand.items()))
                valid[key] = valid.get(key, 0) + 1
        if valid:
            return dict(max(valid.items(), key=lambda kv: kv[1])[0])

        # Soft-confidence majority vote across copies
        voted = np.zeros(ss.HEADER_BITS, dtype=np.uint8)
        for b in range(ss.HEADER_BITS):
            score = 0.0
            for k in range(n_copies):
                w = float(cconf[k, b])
                score += w if copies[k, b] else -w
            voted[b] = 1 if score >= 0.0 else 0
        cand = unpack_header(voted)
        if cand is not None and cand["N"] == N:
            return cand
    return None


def _refine_homography_with_interior(gray: np.ndarray, fg_map: np.ndarray, bg_map: np.ndarray,
                                     H: np.ndarray, N: int, matches: list) -> np.ndarray:
    """Use interior 3x3 targets (when N >= 76) to remove lens distortion residuals."""
    targets = ss.interior_targets(N)
    if not targets:
        return H
    uvs = ss.anchor_uvs(N)
    pts = [(uvs[ti][0], uvs[ti][1], c["x"], c["y"]) for ti, c in matches if ti < len(uvs)]
    # Estimate module size in px
    x0, y0 = _apply_h(H, 0.0, 0.0)
    x1, y1 = _apply_h(H, 1.0, 0.0)
    mod_px = max(2.0, math.hypot(x1 - x0, y1 - y0))
    rad = max(3, int(round(1.6 * mod_px)))
    h, w = gray.shape

    for cr, cc in targets:
        px, py = _apply_h(H, cc + 0.5, cr + 0.5)
        if not (rad + 2 <= px < w - rad - 2 and rad + 2 <= py < h - rad - 2):
            continue
        ix0, iy0 = int(round(px)) - rad, int(round(py)) - rad
        ix1, iy1 = ix0 + 2 * rad + 1, iy0 + 2 * rad + 1
        patch_g = gray[iy0:iy1, ix0:ix1]
        patch_bg = bg_map[iy0:iy1, ix0:ix1]
        patch_fg = fg_map[iy0:iy1, ix0:ix1]
        ink = np.clip((patch_bg - patch_g) / np.maximum(patch_bg - patch_fg, 24.0), 0.0, 1.0)
        # Skip erased/damaged target regions
        if ink.mean() < 0.08 or ink.max() < 0.45:
            continue
        yy, xx = np.mgrid[iy0:iy1, ix0:ix1]
        wsum = float(ink.sum())
        if wsum > 1.0:
            cx = float((xx * ink).sum() / wsum) + 0.5
            cy = float((yy * ink).sum() / wsum) + 0.5
            if math.hypot(cx - px, cy - py) <= 1.2 * mod_px:
                pts.append((cc + 0.5, cr + 0.5, cx, cy))

    if len(pts) > len(matches):
        H2 = _fit_homography(pts)
        if H2 is not None:
            return H2
    return H


def _timing_phase_score(gray: np.ndarray, fg_map: np.ndarray, bg_map: np.ndarray,
                        H: np.ndarray, N: int) -> float:
    """Fast phase correlation against balanced even/odd perimeter timing border."""
    tpos = ss.timing_positions(N)
    if not tpos:
        return 0.0
    evens = [p for p in tpos if (p[0] + p[1]) % 2 == 0]
    odds = [p for p in tpos if (p[0] + p[1]) % 2 == 1]
    if not evens or not odds:
        return 0.0
    se = max(1, len(evens) // 24)
    so = max(1, len(odds) // 24)
    e_arr = np.array(evens[::se], dtype=np.int32)
    o_arr = np.array(odds[::so], dtype=np.int32)
    both = np.vstack([e_arr, o_arr])
    ink = _sample_ink_norm(gray, fg_map, bg_map, H, both)
    ne = len(e_arr)
    return float(ink[:ne].mean() - ink[ne:].mean())


def _read_code_page(gray: np.ndarray, fg_map: np.ndarray, bg_map: np.ndarray):
    """Locate bullseyes across adaptive/global thresholds, fit homography, read header."""
    fg_glob = float(np.percentile(gray, 2))
    bg_glob = float(np.percentile(gray, 98))
    attempts = [
        (None, 0.08),
        (None, 0.14),
        ((fg_glob + bg_glob) * 0.5, 0.08),
        (_solve_otsu(gray), 0.08),
        (None, 0.04),
    ]
    last_err = None
    for thr, wf in attempts:
        try:
            cands, s_px = _find_circular_anchors(gray, thr=thr, win_frac=wf)
        except Exception as e:
            last_err = e
            continue
        tried = set()
        fallback_hdrs = []
        for matches, _s, n_est, _err in _layout_hypotheses(cands, s_px):
            margin_n = max(12, int(round(n_est * 0.24)))
            n_lo = max(ss.MIN_N, (n_est - margin_n) & ~1)
            n_hi = min(ss.MAX_N, (n_est + margin_n) & ~1)
            scored_n = []
            for N in range(n_lo, n_hi + 1, 2):
                uvs = ss.anchor_uvs(N)
                usable = [(ti, c) for ti, c in matches if ti < len(uvs)]
                if len(usable) < 4:
                    continue
                key = (tuple(sorted((ti, round(c["x"], 1), round(c["y"], 1)) for ti, c in usable)), N)
                if key in tried:
                    continue
                tried.add(key)
                H = _fit_homography([(uvs[ti][0], uvs[ti][1], c["x"], c["y"]) for ti, c in usable])
                if H is None:
                    continue
                t_score = _timing_phase_score(gray, fg_map, bg_map, H, N)
                scored_n.append((t_score, -abs(N - n_est), N, H, usable))
            scored_n.sort(reverse=True)
            for t_score, _, N, H, usable in scored_n[:4]:
                if t_score >= 0.12:
                    info = _read_header_at(gray, fg_map, bg_map, H, N)
                    if info is not None:
                        H = _refine_homography_with_interior(gray, fg_map, bg_map, H, N, usable)
                        return info, H
                elif len(fallback_hdrs) < 16:
                    fallback_hdrs.append((N, H, usable))
        for N, H, usable in fallback_hdrs:
            info = _read_header_at(gray, fg_map, bg_map, H, N)
            if info is not None:
                H = _refine_homography_with_interior(gray, fg_map, bg_map, H, N, usable)
                return info, H
    raise ValueError(f"SIGIL header not found or corrupted ({last_err})" if last_err else "SIGIL header not found or corrupted")


def _classify_chroma_modules(
    rgb: np.ndarray, H: np.ndarray, N: int, mode: int, drc: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """
    Calibrate palette centroids from the on-code corner color swatches and
    demodulate every data module using spatially interpolated centroids +
    soft-margin confidence scores.
    """
    pal = ss.PALETTES[mode].astype(np.float32)
    P = len(pal)
    swatch_groups = ss.swatch_positions(N, mode)
    x0, y0 = _apply_h(H, 0.0, 0.0)
    x1, y1 = _apply_h(H, 1.0, 0.0)
    mod_px = math.hypot(x1 - x0, y1 - y0)
    sp = 0.0 if mod_px < 5.0 else 0.10

    # Sample each corner's reference swatch RGB values
    corner_cals: list[tuple[float, float, np.ndarray]] = []
    all_palette_samples = [[] for _ in range(P)]
    for grp in swatch_groups:
        rcs = np.array([(r, c) for r, c, _ in grp], dtype=np.int32)
        sampled = _sample_module_centers(rgb, H, rcs, spread=sp)
        # Filter out erased / completely uniform damaged corner swatch groups
        if len(sampled) >= 2 and float(sampled.std(axis=0).max()) < 18.0:
            continue
        if len(grp) == P:
            # Verify rough white-vs-dark consistency before accepting corner
            c_pts = np.zeros((P, 3), dtype=np.float32)
            for (_, _, col_idx), col_rgb in zip(grp, sampled):
                c_pts[col_idx] = col_rgb
                all_palette_samples[col_idx].append(col_rgb)
            luma_w = float(c_pts[0].mean())
            ink_i = ss.INK_INDEX[mode]
            luma_k = float(c_pts[ink_i].mean())
            if luma_w - luma_k > 35.0:
                cu = float(np.mean([c + 0.5 for _, c, _ in grp]))
                cv = float(np.mean([r + 0.5 for r, _, _ in grp]))
                corner_cals.append((cu, cv, c_pts))
        else:
            for (_, _, col_idx), col_rgb in zip(grp, sampled):
                all_palette_samples[col_idx].append(col_rgb)

    # Global robust median fallback centroids
    glob_pal = pal.copy()
    for ci in range(P):
        if all_palette_samples[ci]:
            glob_pal[ci] = np.median(np.stack(all_palette_samples[ci], axis=0), axis=0)

    # Also drop any corner calibration that strongly disagrees with global median
    healthy_cals = []
    for cu, cv, c_pts in corner_cals:
        if float(np.sqrt(((c_pts - glob_pal) ** 2).sum(axis=1)).max()) < 95.0:
            healthy_cals.append((cu, cv, c_pts))

    mod_rgb = _sample_module_centers(rgb, H, drc, spread=sp)  # (M, 3)

    if len(healthy_cals) >= 2:
        # Inverse-distance spatially interpolated palette per data module
        du = drc[:, 1].astype(np.float32) + 0.5
        dv = drc[:, 0].astype(np.float32) + 0.5
        weights = []
        cals = []
        for cu, cv, c_pts in healthy_cals:
            d2 = (du - cu) ** 2 + (dv - cv) ** 2 + (0.15 * N) ** 2
            weights.append(1.0 / d2)
            cals.append(c_pts)
        w_arr = np.stack(weights, axis=1)  # (M, C)
        w_arr /= w_arr.sum(axis=1, keepdims=True)
        cal_arr = np.stack(cals, axis=0)  # (C, P, 3)
        # local_pal[m, p, 3]
        local_pal = np.einsum("mc,cpd->mpd", w_arr, cal_arr)
        diff = mod_rgb[:, None, :] - local_pal  # (M, P, 3)
    elif len(healthy_cals) == 1:
        local_pal = healthy_cals[0][2]
        diff = mod_rgb[:, None, :] - local_pal[None, :, :]
    else:
        diff = mod_rgb[:, None, :] - glob_pal[None, :, :]

    dists = np.sqrt((diff ** 2).sum(axis=2))  # (M, P)
    order = np.argsort(dists, axis=1)
    vals = order[:, 0].astype(np.uint8)
    d1 = np.take_along_axis(dists, order[:, 0:1], axis=1)[:, 0]
    d2 = np.take_along_axis(dists, order[:, 1:2], axis=1)[:, 0]
    conf = np.clip((d2 - d1) / (d2 + d1 + 1e-6) * 2.2, 0.0, 1.0).astype(np.float32)
    return vals, conf


def decode_page_image(img: Image.Image):
    img = ImageOps.exif_transpose(img)
    rgb_u8 = np.asarray(img.convert("RGB"), dtype=np.uint8)
    rgb = rgb_u8.astype(np.float32)
    gray = (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).astype(np.float32)
    fg_map, bg_map = _local_illumination(gray)

    info, H = _read_code_page(gray, fg_map, bg_map)
    N = info["N"]
    mode = info["mode"]
    red_pct = info["ecc_pct"]
    stream_len = info["stream_bytes"]
    bps = ss.BITS_PER_MODULE[mode]

    blks = plan_rs_blocks(stream_len, red_pct)
    total_bytes = sum(kb + rb for kb, rb in blks)
    need_mods = (total_bytes * 8 + bps - 1) // bps

    _, drc = ss.page_order(N, mode)
    if need_mods > len(drc):
        raise ValueError("Header geometry exceeds page capacity")
    target_rc = drc[:need_mods]

    if mode == ss.MODE_MONO:
        ink = _sample_ink_norm(gray, fg_map, bg_map, H, target_rc)
        thr = _otsu_float(ink, 0.18, 0.85)
        vals = (ink > thr).astype(np.uint8)
        conf = np.where(
            ink >= thr,
            (ink - thr) / max(1.0 - thr, 0.15),
            (thr - ink) / max(thr, 0.15),
        )
        conf = np.clip(conf, 0.0, 1.0).astype(np.float32)
        signal_grid = ink
    else:
        vals, conf = _classify_chroma_modules(rgb, H, N, mode, target_rc)
        signal_grid = vals.astype(np.float32)

    # Spatial dead-zone erasure detector: intact whitened regions always vary locally,
    # whereas erased/occluded patches (whiteout, ink spill, tape) are flat over 5x5 modules.
    if len(target_rc) >= 48:
        g_sig = np.zeros((N, N), dtype=np.float32)
        g_msk = np.zeros((N, N), dtype=np.float32)
        rr, cc = target_rc[:, 0], target_rc[:, 1]
        g_sig[rr, cc] = signal_grid
        g_msk[rr, cc] = 1.0
        cnt = ndimage.uniform_filter(g_msk, size=5, mode="constant", cval=0.0) * 25.0
        mean_s = ndimage.uniform_filter(g_sig, size=5, mode="constant", cval=0.0) * 25.0 / np.maximum(cnt, 1e-6)
        mean_s2 = ndimage.uniform_filter(g_sig * g_sig, size=5, mode="constant", cval=0.0) * 25.0 / np.maximum(cnt, 1e-6)
        loc_std = np.sqrt(np.maximum(mean_s2 - mean_s * mean_s, 0.0))
        dead = (cnt >= 9.0) & (loc_std < 0.06)
        if dead.any():
            dead = ndimage.binary_dilation(dead, structure=np.ones((3, 3), dtype=bool))
        conf[dead[rr, cc]] = 0.0

    un = vals ^ ss._whiten_grid(target_rc, bps)
    phys_bytes, phys_conf = ss.modules_to_bytes_and_conf(un, conf, mode, total_bytes)
    phys_arr = np.frombuffer(phys_bytes, dtype=np.uint8)

    stride = coprime_stride(total_bytes)
    perm = (np.arange(total_bytes, dtype=np.int64) * stride) % total_bytes
    logical_bytes = np.empty(total_bytes, dtype=np.uint8)
    logical_conf = np.empty(total_bytes, dtype=np.float32)
    logical_bytes[perm] = phys_arr
    logical_conf[perm] = phys_conf

    # Soft-erasure Reed-Solomon block decoding
    src_parts = []
    pos = 0
    erased_blocks = 0
    clean_blocks = 0
    for kb, rb in blks:
        nb = kb + rb
        cw = logical_bytes[pos:pos + nb].tobytes()
        cw_conf = logical_conf[pos:pos + nb]
        if max(_rs_syndromes(list(cw), rb)) == 0:
            clean_blocks += 1
            src_parts.append(cw[:kb])
        else:
            src_parts.append(rs_decode_block_soft(cw, cw_conf, kb, rb))
            erased_blocks += 1
        pos += nb

    stream = b"".join(src_parts)[:stream_len]
    return info, stream, clean_blocks, len(blks), float(phys_conf.mean())


# ---------------------------------------------------------------------------
# PDF Streaming Writer & Extractor (A4 100% scale)
# ---------------------------------------------------------------------------
class StreamingPDFWriter:
    """Minimal PDF writer that fits each code page onto A4 without distortion."""

    A4_W, A4_H = 595.276, 841.890
    MARGIN = 28.0

    def __init__(self, pdf_path: Path):
        self.fp = open(pdf_path, "wb")
        self.fp.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        self.offsets, self.page_ids, self.next_id = {}, [], 3

    def _write_obj(self, oid: int, body: bytes):
        self.offsets[oid] = self.fp.tell()
        self.fp.write(f"{oid} 0 obj\n".encode("ascii"))
        self.fp.write(body)
        self.fp.write(b"\nendobj\n")

    def add_image(self, img: np.ndarray):
        if img.ndim == 2:
            h, w, nc = img.shape[0], img.shape[1], 1
            rows = np.empty((h, 1 + w), dtype=np.uint8)
            rows[:, 0] = 0
            rows[:, 1:] = img.reshape(h, w)
            colorspace = "/DeviceGray"
        else:
            h, w, nc = img.shape
            rows = np.empty((h, 1 + w * nc), dtype=np.uint8)
            rows[:, 0] = 0
            rows[:, 1:] = img.reshape(h, w * nc)
            colorspace = "/DeviceRGB"
        z = zlib.compress(rows.tobytes(), level=6)
        im_id, ct_id, pg_id = self.next_id, self.next_id + 1, self.next_id + 2
        self.next_id += 3
        im = (f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
              f"/ColorSpace {colorspace} /BitsPerComponent 8 /Filter /FlateDecode "
              f"/DecodeParms << /Predictor 10 /Colors {nc} /BitsPerComponent 8 /Columns {w} >> "
              f"/Length {len(z)} >>\nstream\n").encode("ascii") + z + b"\nendstream"
        self._write_obj(im_id, im)

        avail_w = self.A4_W - 2 * self.MARGIN
        avail_h = self.A4_H - 2 * self.MARGIN
        scale = min(avail_w / w, avail_h / h)
        draw_w, draw_h = w * scale, h * scale
        x = (self.A4_W - draw_w) * 0.5
        y = (self.A4_H - draw_h) * 0.5
        ct = f"q {draw_w:.4f} 0 0 {draw_h:.4f} {x:.4f} {y:.4f} cm /Im0 Do Q".encode("ascii")
        self._write_obj(ct_id, b"<< /Length " + str(len(ct)).encode() + b" >>\nstream\n" + ct + b"\nendstream")

        pg = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.A4_W:.3f} {self.A4_H:.3f}] "
              f"/Resources << /XObject << /Im0 {im_id} 0 R >> >> /Contents {ct_id} 0 R >>").encode("ascii")
        self._write_obj(pg_id, pg)
        self.page_ids.append(pg_id)

    def close(self):
        kids = " ".join(f"{p} 0 R" for p in self.page_ids)
        self._write_obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        self._write_obj(2, f"<< /Type /Pages /Count {len(self.page_ids)} /Kids [{kids}] >>".encode("ascii"))
        xref = self.fp.tell()
        mx = self.next_id - 1
        self.fp.write(f"xref\n0 {mx + 1}\n0000000000 65535 f \n".encode("ascii"))
        for oid in range(1, mx + 1):
            self.fp.write(f"{self.offsets[oid]:010d} 00000 n \n".encode("ascii"))
        self.fp.write(f"trailer\n<< /Size {mx + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
        self.fp.close()


def extract_pdf_images(pdf_path: Path) -> list:
    data = Path(pdf_path).read_bytes()
    imgs, pos = [], 0
    while True:
        st = data.find(b"stream", pos)
        if st < 0:
            break
        obj = data.rfind(b"obj", max(0, st - 800), st)
        hdr_start = obj if obj >= 0 else data.rfind(b"<<", max(0, st - 800), st)
        if hdr_start < 0:
            pos = st + 6
            continue
        hb = data[hdr_start:st]
        if b"/Subtype /Image" not in hb:
            pos = st + 6
            continue
        ss0 = st + 6
        if data[ss0:ss0 + 2] == b"\r\n":
            ss0 += 2
        elif data[ss0:ss0 + 1] in (b"\r", b"\n"):
            ss0 += 1
        hdr = hb.decode("latin1", errors="ignore")
        wm, hm, lm = (re.search(r"/Width\s+(\d+)", hdr), re.search(r"/Height\s+(\d+)", hdr),
                      re.search(r"/Length\s+(\d+)", hdr))
        if not (wm and hm and lm):
            pos = ss0
            continue
        w, h, slen = int(wm.group(1)), int(hm.group(1)), int(lm.group(1))
        raw = data[ss0:ss0 + slen]
        pos = ss0 + slen
        if b"/DCTDecode" in hb:
            imgs.append(Image.open(io.BytesIO(raw)).convert("RGB"))
            continue
        if b"/FlateDecode" not in hb:
            continue
        dec = zlib.decompress(raw)
        cs = re.search(r"/ColorSpace\s+/(\w+)", hdr)
        nc = 1 if (cs and cs.group(1) == "DeviceGray") else 3
        pm = re.search(r"/Predictor\s+(\d+)", hdr)
        pred = int(pm.group(1)) if pm else 1
        rb = w * nc
        if pred >= 10:
            arr = np.frombuffer(dec, dtype=np.uint8, count=h * (1 + rb)).reshape(h, 1 + rb)
            ft, pix = arr[:, 0], arr[:, 1:].copy()
            if np.any(ft != 0):
                rec = pix.astype(np.int32)
                for r in range(h):
                    if ft[r] == 1:
                        for c in range(nc, rb):
                            rec[r, c] = (rec[r, c] + rec[r, c - nc]) & 0xFF
                    elif ft[r] == 2 and r > 0:
                        rec[r] = (rec[r] + rec[r - 1]) & 0xFF
                pix = rec.astype(np.uint8)
        else:
            pix = np.frombuffer(dec, dtype=np.uint8, count=h * rb).reshape(h, rb)
        imgs.append(Image.fromarray(pix.reshape(h, w) if nc == 1 else pix.reshape(h, w, 3),
                                    mode="L" if nc == 1 else "RGB").convert("RGB"))
    return imgs


# ---------------------------------------------------------------------------
# Developer API
# ---------------------------------------------------------------------------
def _collect_inputs(inputs: list) -> list:
    items = []
    for p in inputs:
        p = Path(p)
        suf = p.suffix.lower()
        if suf == ".pdf":
            for im in extract_pdf_images(p):
                items.append(("pdf", im))
        elif suf == ".zip":
            with zipfile.ZipFile(p) as zf:
                for nm in sorted(n for n in zf.namelist() if n.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp"))):
                    items.append((nm, Image.open(io.BytesIO(zf.read(nm))).convert("RGB")))
        else:
            items.append((p.name, Image.open(p).convert("RGB")))
    return items


def decode_inputs(inputs: list, progress_cb=None, out_file_dir=None):
    t0 = time.perf_counter()
    images = _collect_inputs(inputs)
    if not images:
        raise ValueError("No images found to decode")
    info, stream, clean_blks, total_blks, mean_conf = decode_page_image(images[0][1])
    container = _smart_decompress(stream, info["comp"])
    name, raw = _unpack_container(container)
    suf = Path(name).suffix.lower()
    blks = plan_rs_blocks(info["stream_bytes"], info["ecc_pct"])
    total_bytes = sum(kb + rb for kb, rb in blks)
    parity = total_bytes - info["stream_bytes"]
    stats = dict(
        name=name,
        bytes=len(raw),
        pages=1,
        mode=ss.MODE_NAMES[info["mode"]],
        bits_per_module=ss.BITS_PER_MODULE[info["mode"]],
        blocks_clean=clean_blks,
        blocks_total=total_blks,
        mean_confidence=round(mean_conf, 4),
        elapsed_s=round(time.perf_counter() - t0, 3),
        sha256=hashlib.sha256(raw).hexdigest(),
        is_image=suf in IMAGE_EXTS,
        is_video=suf in VIDEO_EXTS,
        is_text=suf in TEXT_EXTS,
        data_type=DATATYPE_NAMES.get(info["dtype"], "binary"),
        total_bits=len(raw) * 8,
        read_direction="serpentine-row-major",
        redundancy_pct=info["ecc_pct"],
        damage_recovery_pct=round(100.0 * parity / max(total_bytes, 1), 1),
        header_copies=ss.header_copy_count(info["N"]),
        anchor_count=len(ss.anchor_uvs(info["N"])),
    )
    if stats["is_text"] and len(raw) <= 2_000_000:
        stats["text_preview"] = raw.decode("utf-8", errors="replace")
    if out_file_dir is not None:
        out = Path(out_file_dir) / name
        out.write_bytes(raw)
        return name, out, stats
    return name, raw, stats


def decode_image(img: Image.Image) -> dict:
    info, stream, clean_blks, total_blks, mean_conf = decode_page_image(img)
    container = _smart_decompress(stream, info["comp"])
    name, data = _unpack_container(container)
    return dict(
        name=name,
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        verified=True,
        blocks_clean=int(clean_blks),
        blocks_total=int(total_blks),
        mean_confidence=round(mean_conf, 4),
        info=dict(info),
    )


def inspect_page(img: Image.Image) -> dict:
    """Read only the B&W binary header copies without decoding payload."""
    img = ImageOps.exif_transpose(img)
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    gray = (0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]).astype(np.float32)
    fg_map, bg_map = _local_illumination(gray)
    info, H = _read_code_page(gray, fg_map, bg_map)
    N = info["N"]
    x0, y0 = _apply_h(H, 0.0, 0.0)
    x1, y1 = _apply_h(H, 1.0, 0.0)
    x2, y2 = _apply_h(H, 0.0, 1.0)
    cell = int(round(0.5 * (math.hypot(x1 - x0, y1 - y0) + math.hypot(x2 - x0, y2 - y0))))
    blks = plan_rs_blocks(info["stream_bytes"], info["ecc_pct"])
    tot = sum(kb + rb for kb, rb in blks)
    parity = tot - info["stream_bytes"]
    return dict(
        version=__version__,
        format=ss.FORMAT_NAME,
        header_version=VERSION,
        mode=ss.MODE_NAMES[info["mode"]],
        bits_per_module=ss.BITS_PER_MODULE[info["mode"]],
        data_type=DATATYPE_NAMES.get(info["dtype"], "binary"),
        stream_bytes=info["stream_bytes"],
        grid=f"{N}x{N}",
        modules=N * N,
        page_px=f"{gray.shape[1]}x{gray.shape[0]}",
        cell_px=cell,
        anchor_count=len(ss.anchor_uvs(N)),
        header_copies=ss.header_copy_count(N),
        read_direction="serpentine-row-major",
        redundancy_pct=info["ecc_pct"],
        parity_pct=round(100.0 * parity / max(info["stream_bytes"], 1), 1),
        damage_recovery_pct=round(100.0 * parity / max(tot, 1), 1),
        rs_blocks=len(blks),
        source_bytes=info["stream_bytes"],
        parity_bytes=parity,
        mobile_ready=N <= MOBILE_MAX_GRID,
        compression=["raw", "deflate", "lzma2"][info["comp"] & 3],
    )


def encode_bytes(data: bytes, name: str, out_dir: Path, **kwargs):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    src = out / (Path(name).name or "payload.bin")
    src.write_bytes(data)
    return encode_file(src, out, **kwargs)


# ---------------------------------------------------------------------------
# Self test
# ---------------------------------------------------------------------------
def selftest():
    from PIL import ImageFilter
    d = Path(tempfile.mkdtemp(prefix="sigil4_"))
    print("Running SIGIL 4.0 selftest in", d)

    # 1. Tiny text check (must be compact!)
    t_path = d / "hello.txt"
    t_path.write_text("https://sigil.dev/hello-world", encoding="utf-8")
    p_tiny, m_tiny = encode_file(t_path, d / "tiny", mode="chroma4", ecc="balanced")
    _, b_tiny, st_tiny = decode_inputs(p_tiny)
    assert b_tiny == t_path.read_bytes()
    print(f"  [PASS] Short URL (29 B) -> {m_tiny['mode']} {m_tiny['first_grid']} ({m_tiny['first_px']} px, {m_tiny['redundancy_pct']}% ECC)")

    # 2. 2KB binary in all 3 modes
    data2 = os.urandom(2000)
    b_path = d / "blob.bin"
    b_path.write_bytes(data2)
    for m_name in ("chroma4", "chroma8", "mono"):
        ps, man = encode_file(b_path, d / f"out_{m_name}", mode=m_name, ecc="balanced")
        _, out_b, _ = decode_inputs(ps)
        assert out_b == data2
        print(f"  [PASS] 2000 B [{m_name}] -> {man['first_grid']} ({man['first_px']} px, {man['damage_recovery_pct']}% erasure cap)")

    # 3. Camera blur + 18-deg rotation + JPEG + downscale on CHROMA-4
    ps_c4, _ = encode_file(b_path, d / "cam_src", mode="chroma4", ecc="balanced")
    im = Image.open(ps_c4[0]).convert("RGB")
    tw = int(im.width * 0.72)
    im = im.resize((tw, int(im.height * tw / im.width)), Image.Resampling.BILINEAR)
    im = im.rotate(18.0, expand=True, resample=Image.Resampling.BILINEAR,
                   fillcolor="white").filter(ImageFilter.GaussianBlur(0.45))
    cam_fp = d / "camera.jpg"
    im.save(cam_fp, "JPEG", quality=82)
    _, out_c, _ = decode_inputs([cam_fp])
    assert out_c == data2
    print("  [PASS] Camera capture (0.72x + 18 deg + blur + JPEG 82)")

    # 4. Destroyed top-right corner + 40% page erased (armored ECC)
    ps_arm, man_arm = encode_file(b_path, d / "armored", mode="mono", ecc="armored")
    arr = np.asarray(Image.open(ps_arm[0]).convert("RGB")).copy()
    arr[:, int(arr.shape[1] * 0.58):] = 255
    dmg_fp = d / "erased42.png"
    Image.fromarray(arr).save(dmg_fp)
    _, out_dmg, st_dmg = decode_inputs([dmg_fp])
    assert out_dmg == data2
    print(f"  [PASS] 42% right-side destroyed (2 anchors + 1 header gone) -> {st_dmg['blocks_clean']}/{st_dmg['blocks_total']} clean blocks, full RS recovery")

    print("SELFTEST ALL PASS")
    return True


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------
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
<title>SIGIL 4.0 — Compact High-Density Optical Code</title>
<style>
*{box-sizing:border-box}
body{margin:0;font:15px/1.5 system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;color:#0f172a;
 background:#f8fafc;min-height:100vh;padding:22px 16px}
.wrap{max-width:980px;margin:0 auto}
header{margin-bottom:20px;text-align:center}
.logo{font-size:28px;font-weight:800;letter-spacing:1.4px;color:#0f172a}
.badge{display:inline-block;vertical-align:middle;font-size:11px;font-weight:700;padding:3px 8px;
 border-radius:99px;background:#0066ff;color:#fff;margin-left:6px;letter-spacing:.5px}
.sub{color:#475569;font-size:13.5px;margin-top:5px}
.pill{display:inline-block;margin-top:8px;padding:6px 12px;border-radius:99px;background:#ffffff;
 border:1px solid #cbd5e1;font-size:12.5px;color:#334155}
.pill code{font-weight:700;color:#0f172a}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}
@media(max-width:780px){.grid{grid-template-columns:1fr}}
.card{background:#ffffff;border:1px solid #e2e8f0;border-radius:14px;padding:22px;
 box-shadow:0 2px 14px rgba(15,23,42,.05)}
.card h2{margin:0 0 6px;font-size:18px;color:#0f172a}
.hint{color:#64748b;font-size:13px;margin:0 0 14px}
.drop{display:block;border:2px dashed #cbd5e1;border-radius:12px;padding:22px 16px;text-align:center;
 color:#475569;background:#f8fafc;cursor:pointer;transition:.15s}
.drop:hover,.drop.over{border-color:#0066ff;background:#eff6ff;color:#0f172a}
.drop b{display:block;color:#0f172a;font-size:14.5px;margin-bottom:3px}
.fname{margin-top:8px;font-size:13px;color:#059669;font-weight:600;word-break:break-all}
input[type=file]{display:none}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
.field label{display:block;font-size:12px;font-weight:700;color:#475569;margin-bottom:4px}
select{width:100%;padding:8px 10px;border-radius:9px;border:1px solid #cbd5e1;background:#fff;
 color:#0f172a;font:inherit;font-size:13px;font-weight:600}
.chk{display:flex;align-items:center;gap:8px;margin-top:12px;font-size:13px;color:#0f172a;cursor:pointer}
.chk input{width:16px;height:16px;accent-color:#0066ff;cursor:pointer}
textarea{width:100%;min-height:80px;padding:10px 12px;border-radius:10px;border:1px solid #cbd5e1;
 background:#ffffff;color:#0f172a;font:inherit;font-size:14px;resize:vertical;margin-bottom:10px}
textarea:focus{outline:2px solid #0066ff;border-color:#0066ff}
.txtbox{margin-top:12px;text-align:left;background:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;
 padding:12px;white-space:pre-wrap;word-break:break-word;font:13.5px/1.5 ui-monospace,Consolas,monospace;
 color:#0f172a;max-height:240px;overflow:auto}
button{margin-top:14px;width:100%;padding:11px 16px;border:0;border-radius:10px;font-weight:700;font-size:14.5px;
 color:#ffffff;background:#0f172a;cursor:pointer;transition:.15s}
button:hover{background:#1e293b}button:disabled{opacity:.5;cursor:not-allowed}
.pbar{margin-top:10px;height:6px;border-radius:99px;background:#e2e8f0;overflow:hidden;display:none}
.pbar>div{height:100%;width:0%;background:#0066ff;transition:width .2s}
.status{margin-top:10px;font:12.5px/1.5 ui-monospace,Consolas,monospace;color:#334155;
 background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 12px;min-height:42px;white-space:pre-wrap}
.result{margin-top:12px}
.btn{display:inline-block;padding:9px 14px;border-radius:9px;text-decoration:none;font-weight:600;font-size:13px;
 background:#0f172a;color:#ffffff;margin:4px 8px 4px 0}
.btn:hover{background:#334155}
.btn.green{background:#059669}
.btn.outline{background:#ffffff;color:#0f172a;border:1px solid #cbd5e1}
.preview{margin-top:10px;text-align:center;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:12px}
.preview img,.preview video{max-width:100%;max-height:320px;image-rendering:auto;border:1px solid #e2e8f0;border-radius:6px}
footer{margin-top:20px;color:#64748b;font-size:12px;text-align:center}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">SIGIL <span class="badge">v4.0 NEXUS</span></div>
    <div class="sub">Compact High-Density Optical Code · Up to 3× QR Density · Smart Compression · Soft-Erasure Reed–Solomon</div>
    <div class="pill">Mobile Wi-Fi URL: <code>http://__LAN_IP__:__PORT__</code></div>
  </header>
  <div class="grid">
    <div class="card">
      <h2>1. Create SIGIL Code</h2>
      <p class="hint">Text, image, HTML, video or any file — compressed and packed into one compact, scannable SIGIL code.</p>
      <textarea id="txt" placeholder="Type or paste any text, URL, JSON, or message…"></textarea>
      <label class="drop" id="drop1">
        <b>Or Click / Drop Image, Video, or File</b>Compact single-code output
        <div class="fname" id="fn1"></div>
        <input type="file" id="f">
      </label>
      <div class="row2">
        <div class="field">
          <label for="mode">Optical Format</label>
          <select id="mode">
            <option value="chroma4" selected>Color-4 (2× QR Density)</option>
            <option value="chroma8">Color-8 (3× QR Ultra)</option>
            <option value="mono">B&amp;W Mono (Print / Thermal)</option>
          </select>
        </div>
        <div class="field">
          <label for="ecc">Damage Protection (ECC)</label>
          <select id="ecc">
            <option value="compact">Compact (20%)</option>
            <option value="balanced" selected>Balanced (35% · Default)</option>
            <option value="strong">Strong (60%)</option>
            <option value="armored">Armored (100% · Half-Page)</option>
          </select>
        </div>
      </div>
      <label class="chk">
        <input type="checkbox" id="imgcomp" checked>
        Smart compress images &amp; videos (AVIF / compact MP4)
      </label>
      <button id="b1" onclick="enc()">Generate Compact SIGIL</button>
      <div class="pbar" id="pb1"><div></div></div>
      <div class="status" id="o1">Ready.</div>
      <div class="result" id="r1"></div>
    </div>
    <div class="card">
      <h2>2. Scan or Decode SIGIL</h2>
      <p class="hint">Auto-detects Color-4, Color-8, or B&amp;W Mono from camera photos, PNG, PDF, or ZIP.</p>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px">
        <label class="btn green" style="margin:0;text-align:center;cursor:pointer">
          Take Camera Photo
          <input type="file" id="camcap" accept="image/*" capture="environment">
        </label>
        <button type="button" id="camBtn" class="outline" style="margin:0;padding:9px 12px;font-size:13px;color:#0f172a;background:#ffffff" onclick="toggleLiveCam()">Live Camera Scan</button>
      </div>
      <div id="camModal" style="display:none;position:fixed;inset:0;background:rgba(2,6,23,.92);z-index:60;align-items:center;justify-content:center;flex-direction:column">
        <div style="background:#0f172a;border-radius:18px;padding:16px;width:min(94vw,360px);text-align:center;box-shadow:0 24px 60px rgba(0,0,0,.5)">
          <div style="color:#f8fafc;font-weight:700;font-size:14px;margin-bottom:10px">Live Camera · Align Corner Bullseyes</div>
          <div style="position:relative;width:100%;aspect-ratio:1;background:#000;border-radius:12px;overflow:hidden;border:2px solid #334155">
            <video id="camVid" autoplay playsinline muted style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:#000"></video>
            <div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none">
              <div style="width:60%;aspect-ratio:1;border:2px dashed #60a5fa;border-radius:10px"></div>
            </div>
          </div>
          <div id="camStatus" class="hint" style="color:#94a3b8;margin:10px 0">Keep all corner bullseyes inside the square.</div>
          <div style="display:flex;gap:8px;justify-content:center">
            <button type="button" id="camCapture" class="btn green" style="margin:0" onclick="snapScan(true)">Capture &amp; Scan</button>
            <button type="button" id="camClose" class="btn outline" style="margin:0" onclick="stopLiveCam()">Close</button>
          </div>
        </div>
      </div>
      <label class="drop" id="drop2">
        <b>Click or Drop Code Files Here</b>PNG / JPG / PDF / ZIP
        <div class="fname" id="fn2"></div>
        <input type="file" id="imgs" multiple accept="image/*,.pdf,.zip">
      </label>
      <button id="b2" onclick="dec()">Recover Original File</button>
      <div class="pbar" id="pb2"><div></div></div>
      <div class="status" id="o2">Waiting for code files or camera…</div>
      <div class="result" id="r2"></div>
    </div>
  </div>
  <footer>SIGIL 4.0 · Compact Multi-Bit Optical Lattice · On-Code Color Calibration · Soft-Erasure Reed–Solomon</footer>
</div>
<script>
const $=id=>document.getElementById(id);
function wire(drop,input,fnEl,onPick){
  const d=$(drop),i=$(input);
  const show=()=>{const fs=[...i.files];$(fnEl).textContent=fs.length?(fs.length===1?fs[0].name+' ('+fmt(fs[0].size)+')':fs.length+' files selected'):'';if(onPick&&fs.length)onPick();};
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
async function pollJob(jobId,outEl,pbId){
  while(true){
    await new Promise(r=>setTimeout(r,150));
    const r=await fetch('/job/'+jobId);const j=await r.json();
    if(j.status==='running'){const pct=j.total?Math.round(100*j.done/j.total):10;prog(pbId,pct);$(outEl).textContent=j.message||'Working…';}
    else return j;
  }
}
async function enc(){
  const file=$('f').files[0],txt=$('txt').value;
  let body=file,fname=file?file.name:'';
  if(!body){if(!txt.trim()){$('o1').textContent='Please enter text or choose a file first.';return;}
    body=new Blob([txt],{type:'text/plain;charset=utf-8'});fname='text.txt';}
  $('b1').disabled=true;$('r1').innerHTML='';prog('pb1',5);
  $('o1').textContent='Encoding '+fname+' ('+fmt(body.size)+')…';
  try{
    const qs='?name='+encodeURIComponent(fname)
      +'&mode='+encodeURIComponent($('mode').value)
      +'&ecc='+encodeURIComponent($('ecc').value)
      +'&imgcomp='+($('imgcomp').checked?'1':'0')
      +'&imgtarget=2100&vidtarget=120000';
    const r=await fetch('/encode_stream'+qs,{method:'POST',body});
    const start=await r.json();
    if(start.error){$('o1').textContent='Error: '+start.error;return;}
    const j=await pollJob(start.job_id,'o1','pb1');
    if(j.error){$('o1').textContent='Error: '+j.error;return;}
    prog('pb1',100);const m=j.manifest;
    const compInfo=m.img_compressed?`Original ${fmt(m.orig_bytes)} → ${fmt(m.payload_bytes)} (${m.compression})\n`:'';
    $('o1').textContent=`Done in ${m.elapsed_s}s · ${m.format} (${m.pattern})\n${compInfo}Grid: ${m.first_grid} modules (${m.first_px} px, ${m.cell_px} px/mod)\n${m.data_type} · ${fmt(m.payload_bytes)} (${m.total_bits} bits) · ${m.redundancy_pct}% ECC (${m.damage_recovery_pct}% erasure recovery)`;
    const u=j.pageUrls||[];let h='';
    if(u.length===1){h+=`<div class="preview"><a href="${u[0]}" target="_blank"><img src="${u[0]}" alt="SIGIL 4.0"></a></div>`;
      h+=`<a class="btn green" href="${u[0]}" download="sigil_v4.png">Download PNG</a>`;}
    h+=`<a class="btn" href="${j.pdf}" download="codebook.pdf">Download A4 PDF</a>`;
    $('r1').innerHTML=h;
  }catch(e){$('o1').textContent='Error: '+e.message;}
  finally{$('b1').disabled=false;}
}
async function dec(filesOverride){
  const fs=filesOverride||[...$('imgs').files];if(!fs.length){$('o2').textContent='Please choose code PNG, JPG, PDF, or ZIP.';return false;}
  $('b2').disabled=true;$('r2').innerHTML='';prog('pb2',5);
  try{
    const sid=await (await fetch('/decode_start',{method:'POST'})).json();
    for(let i=0;i<fs.length;i++){
      $('o2').textContent=`Uploading ${i+1}/${fs.length}: ${fs[i].name}…`;
      prog('pb2',Math.round(5+45*(i+1)/fs.length));
      const uj=await (await fetch('/decode_add?sid='+sid.sid+'&name='+encodeURIComponent(fs[i].name),{method:'POST',body:fs[i]})).json();
      if(uj.error)throw new Error(uj.error);
    }
    $('o2').textContent='Detecting anchors & running soft-erasure RS…';
    const start=await (await fetch('/decode_run?sid='+sid.sid,{method:'POST'})).json();
    if(start.error)throw new Error(start.error);
    const j=await pollJob(start.job_id,'o2','pb2');
    if(j.error){$('o2').textContent='Error: '+j.error;return false;}
    prog('pb2',100);const s=j.stats;
    $('o2').textContent=`Recovered: ${j.name} (${fmt(s.bytes)}) in ${s.elapsed_s}s ✓\nMode: ${s.mode} (${s.bits_per_module} b/mod) · ${s.blocks_clean}/${s.blocks_total} clean RS blocks · ${s.redundancy_pct}% ECC · conf ${s.mean_confidence}`;
    let h='';
    if(s.is_text&&typeof s.text_preview==='string'){
      const pre=document.createElement('pre');pre.className='txtbox';pre.textContent=s.text_preview;
      const cp=document.createElement('button');cp.type='button';cp.className='btn';cp.style='width:auto;margin:6px 8px 6px 0';
      cp.textContent='Copy Text';cp.onclick=()=>{navigator.clipboard.writeText(s.text_preview);cp.textContent='Copied ✓';setTimeout(()=>cp.textContent='Copy Text',1500);};
      $('r2').appendChild(pre);$('r2').appendChild(cp);
    }else if(s.is_image){h+=`<div class="preview"><img src="${j.file}" alt="${j.name}"></div>`;}
    else if(s.is_video){h+=`<div class="preview"><video src="${j.file}" controls playsinline></video></div>`;}
    const wrap=document.createElement('span');
    let dl=`<a class="btn green" href="${j.file}" download="${j.name}">Download ${j.name}</a>`;
    if(j.png_file)dl+=`<a class="btn outline" href="${j.png_file}" download="${j.png_name}">Download as PNG</a>`;
    wrap.innerHTML=h+dl;$('r2').appendChild(wrap);return true;
  }catch(e){$('o2').textContent='Error: '+e.message;return false;}
  finally{$('b2').disabled=false;}
}
$('camcap').onchange=async e=>{const fs=[...e.target.files];if(fs.length){$('fn2').textContent=fs[0].name;await dec(fs);}e.target.value='';};
let camStream=null,camTimer=null,camBusy=false;
function stopLiveCam(){
  if(camTimer){clearInterval(camTimer);camTimer=null;}
  if(camStream){camStream.getTracks().forEach(t=>t.stop());camStream=null;}
  $('camModal').style.display='none';$('camBtn').textContent='Live Camera Scan';
}
async function snapScan(silent){
  if(!camStream||camBusy)return;const v=$('camVid');if(!v.videoWidth)return;camBusy=true;
  try{
    const c=document.createElement('canvas');c.width=v.videoWidth;c.height=v.videoHeight;
    c.getContext('2d').drawImage(v,0,0);
    const blob=await new Promise(res=>c.toBlob(res,'image/jpeg',0.92));
    const ok=await dec([new File([blob],'camera_scan.jpg',{type:'image/jpeg'})]);
    if(ok)stopLiveCam();else if(silent)$('o2').textContent='Scanning camera feed — keep corner bullseyes inside view…';
  }finally{camBusy=false;}
}
async function toggleLiveCam(){
  if(camStream){stopLiveCam();return;}
  if(!navigator.mediaDevices||!navigator.mediaDevices.getUserMedia){
    $('o2').textContent='Live viewfinder needs HTTPS or localhost. Use "Take Camera Photo" instead!';return;}
  try{
    camStream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1920},height:{ideal:1080}}});
    $('camVid').srcObject=camStream;$('camModal').style.display='flex';$('camBtn').textContent='Stop Camera';
    $('o2').textContent='Camera active — align corner bullseyes…';camTimer=setInterval(()=>snapScan(true),1500);
  }catch(err){$('o2').textContent='Camera access denied ('+err.message+'). Use "Take Camera Photo" above!';$('camModal').style.display='none';}
}
</script>
</body>
</html>
"""


def serve(port: int = 8010, root: Path | str | None = None):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    root = Path(root) if root is not None else Path("sigil_web")
    root.mkdir(parents=True, exist_ok=True)
    jobs, jobs_lock = {}, threading.Lock()
    lan_ip = _local_lan_ip()
    html = HTML_TEMPLATE.replace("__LAN_IP__", lan_ip).replace("__PORT__", str(port))

    def send(handler, code, obj, ctype="application/json; charset=utf-8"):
        data = json.dumps(obj).encode("utf-8") if not isinstance(obj, bytes) else obj
        handler.send_response(code)
        handler.send_header("Content-Type", ctype)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def stream_to_file(rfile, clen, fp):
        with open(fp, "wb") as f:
            left = clen
            while left > 0:
                buf = rfile.read(min(1024 * 1024, left))
                if not buf:
                    break
                f.write(buf)
                left -= len(buf)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            u = urlparse(self.path)
            p = u.path
            if p == "/":
                return send(self, 200, html.encode("utf-8"), "text/html; charset=utf-8")
            if p.startswith("/job/"):
                jid = p[5:]
                with jobs_lock:
                    job = dict(jobs.get(jid, {"status": "error", "error": "unknown job"}))
                return send(self, 200, job)
            fp = root / unquote(p).lstrip("/").replace("..", "")
            if fp.is_file() and root.resolve() in fp.resolve().parents:
                data = fp.read_bytes()
                ctype = {".png": "image/png", ".jpg": "image/jpeg", ".pdf": "application/pdf",
                         ".zip": "application/zip"}.get(fp.suffix.lower(), "application/octet-stream")
                return send(self, 200, data, ctype)
            return send(self, 404, {"error": "not found"})

        def do_POST(self):
            u = urlparse(self.path)
            p, qs = u.path, parse_qs(u.query)
            clen = int(self.headers.get("Content-Length", 0))
            try:
                if p == "/encode_stream":
                    fname = Path(unquote(qs.get("name", ["upload.bin"])[0])).name or "upload.bin"
                    mode = qs.get("mode", [DEFAULT_MODE])[0]
                    ecc = qs.get("ecc", [DEFAULT_ECC])[0]
                    imgcomp = qs.get("imgcomp", ["1"])[0] != "0"
                    imgtarget = int(qs.get("imgtarget", ["2100"])[0])
                    vidtarget = int(qs.get("vidtarget", ["120000"])[0])
                    d = root / (time.strftime("code_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6])
                    d.mkdir(parents=True, exist_ok=True)
                    stream_to_file(self.rfile, clen, d / fname)
                    jid = uuid.uuid4().hex[:12]
                    with jobs_lock:
                        jobs[jid] = dict(status="running", done=0, total=1, message="Encoding compact SIGIL 4.0…")
                    def run():
                        try:
                            pages, man = encode_file(
                                d / fname, d,
                                compress_images=imgcomp,
                                img_target_bytes=imgtarget,
                                vid_target_bytes=vidtarget,
                                mode=mode,
                                ecc=ecc,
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
                    threading.Thread(target=run, daemon=True).start()
                    return send(self, 200, dict(job_id=jid))

                if p == "/decode_start":
                    sid = time.strftime("dec_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
                    (root / sid).mkdir(parents=True, exist_ok=True)
                    return send(self, 200, dict(sid=sid))

                if p == "/decode_add":
                    sid = qs.get("sid", [""])[0].replace("..", "")
                    name = Path(unquote(qs.get("name", ["upload"])[0])).name or "upload"
                    stream_to_file(self.rfile, clen, root / sid / name)
                    return send(self, 200, dict(ok=True))

                if p == "/decode_run":
                    sid = qs.get("sid", [""])[0].replace("..", "")
                    inputs = sorted((root / sid).glob("*"))
                    jid = uuid.uuid4().hex[:12]
                    with jobs_lock:
                        jobs[jid] = dict(status="running", done=0, total=len(inputs),
                                         message="Reading bullseyes and calibrating…")
                    def run_dec():
                        try:
                            name, data, stats = decode_inputs(inputs)
                            outdir = root / sid / "recovered"
                            outdir.mkdir(exist_ok=True)
                            fp = outdir / name
                            fp.write_bytes(data if isinstance(data, bytes) else data.read_bytes())
                            base = "/" + (outdir.relative_to(root)).as_posix() + "/"
                            png_name, png_file = None, None
                            if stats["is_image"]:
                                try:
                                    im = Image.open(io.BytesIO(data)).convert("RGB")
                                    png_name = Path(name).stem + ".png"
                                    im.save(outdir / png_name)
                                    png_file = base + png_name
                                except Exception:
                                    pass
                            with jobs_lock:
                                jobs[jid] = dict(
                                    status="done", name=name, stats=stats,
                                    file=base + name, png_file=png_file, png_name=png_name,
                                )
                        except Exception as ex:
                            with jobs_lock:
                                jobs[jid] = dict(status="error", error=str(ex))
                    threading.Thread(target=run_dec, daemon=True).start()
                    return send(self, 200, dict(job_id=jid))
                return send(self, 404, {"error": "unknown endpoint"})
            except Exception as ex:
                return send(self, 400, {"error": str(ex)})

    print(f"SIGIL 4.0 running at http://127.0.0.1:{port}  (LAN: http://{lan_ip}:{port})")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return
    if sys.argv[1] in ("-v", "--version"):
        print(f"SIGIL {__version__} — compact high-density optical code")
        return
    cmd = sys.argv[1]
    if cmd == "info":
        ap = argparse.ArgumentParser(prog="sigil_code.py info")
        ap.add_argument("image", help="code PNG/JPG/PDF/ZIP")
        args = ap.parse_args(sys.argv[2:])
        imgs = _collect_inputs([args.image])
        if not imgs:
            raise SystemExit("No image found in input")
        print(json.dumps(inspect_page(imgs[0][1]), indent=2))
        return
    if cmd == "selftest":
        sys.exit(0 if selftest() else 1)
    elif cmd == "serve":
        serve(int(sys.argv[2]) if len(sys.argv) > 2 else 8010)
    elif cmd == "encode":
        ap = argparse.ArgumentParser(prog="sigil_code.py encode")
        ap.add_argument("src")
        ap.add_argument("out_dir", nargs="?", default="sigil_out")
        ap.add_argument("--mode", default=DEFAULT_MODE, choices=("chroma4", "chroma8", "mono"))
        ap.add_argument("--ecc", default=DEFAULT_ECC, help="compact (20%), balanced (35%), strong (60%), armored (100%) or %")
        ap.add_argument("--no-img-compress", action="store_true")
        ap.add_argument("--img-target", type=int, default=2100)
        ap.add_argument("--vid-target", type=int, default=120000)
        ap.add_argument("--cell-px", type=int, default=None, help="override auto pixels per module (3..24)")
        args = ap.parse_args(sys.argv[2:])
        paths, man = encode_file(
            Path(args.src), Path(args.out_dir),
            compress_images=not args.no_img_compress,
            img_target_bytes=args.img_target,
            vid_target_bytes=args.vid_target,
            cell_px=args.cell_px,
            mode=args.mode,
            ecc=args.ecc,
            progress_cb=lambda a, b: print(f"  page {a}/{b}", end="\r", flush=True),
        )
        print()
        print(json.dumps(man, indent=2))
        print(f"Saved {len(paths)} page(s) + codebook.pdf + pages.zip -> {args.out_dir}")
    elif cmd == "decode":
        ap = argparse.ArgumentParser(prog="sigil_code.py decode")
        ap.add_argument("inputs", nargs="+")
        ap.add_argument("-o", "--out", default=None)
        args = ap.parse_args(sys.argv[2:])
        name, data, st = decode_inputs(args.inputs)
        out = Path(args.out or ("decoded_" + name))
        out.write_bytes(data if isinstance(data, bytes) else data.read_bytes())
        print(f"Decoded -> {out} ({len(data)} bytes, sha256={st['sha256'][:16]}…, {st['elapsed_s']}s)")
    else:
        print(f"Unknown command: {cmd}\n")
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
