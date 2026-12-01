#!/usr/bin/env python3
"""
SIGIL 4.0 (SIGIL-NEXUS) — High-Density Optical Symbol & Geometry Engine.

Designed by Faizan (FAIZAN DEV).

Physical layer breakthroughs over legacy QR codes and SIGIL v1-v3:
  * Compact multi-mode optical encoding on a unified grid (N x N modules):
      - MODE_MONO    (0): 1 bit/module  — print & photocopy safe B&W connected lattice
      - MODE_CHROMA4 (1): 2 bits/module — 4-color high-contrast Sigil tiles (2x QR density)
      - MODE_CHROMA8 (2): 3 bits/module — 8-color ultra-dense Sigil tiles (3x QR density)
  * Compact 6x6 circular bullseye anchors (4 corners + 4 mid-edge guides when N >= 44)
    plus sparse interior 3x3 alignment targets when N >= 76 and a 1-module perimeter
    alternating timing border.
  * On-code color calibration swatches tucked beside all 4 corners (for CHROMA modes)
    so the decoder adapts automatically to screen tint, camera white balance & lighting.
  * Binary-encoded 64-bit header copies (always B&W so the header decodes prior to
    color calibration): 2 opposite copies for N < 32, 4 edge copies for N >= 32.
  * Vectorized rounded/connected Sigil tile rendering with built-in inter-tile optical
    margins to prevent chroma/ink bleed under camera blur and JPEG compression.
"""

from __future__ import annotations

import math

import numpy as np
from PIL import Image, ImageDraw

VERSION = 4
FORMAT_NAME = "SIGIL-4.0"

MODE_MONO = 0
MODE_CHROMA4 = 1
MODE_CHROMA8 = 2

MODE_NAMES = {
    MODE_MONO: "mono",
    MODE_CHROMA4: "chroma4",
    MODE_CHROMA8: "chroma8",
}
NAME_TO_MODE = {
    "mono": MODE_MONO,
    "bw": MODE_MONO,
    "chroma4": MODE_CHROMA4,
    "color4": MODE_CHROMA4,
    "chroma8": MODE_CHROMA8,
    "color8": MODE_CHROMA8,
}
BITS_PER_MODULE = {
    MODE_MONO: 1,
    MODE_CHROMA4: 2,
    MODE_CHROMA8: 3,
}

# High-contrast optical palettes (RGB uint8).
# Index 0 is always paper white; the last entry in MONO/CHROMA4 (and index 1 in CHROMA8)
# is dark ink used for timing tracks, bullseyes, and binary B&W headers.
PALETTES: dict[int, np.ndarray] = {
    MODE_MONO: np.array([
        [255, 255, 255],  # 0: white
        [0, 0, 0],        # 1: black
    ], dtype=np.uint8),
    MODE_CHROMA4: np.array([
        [255, 255, 255],  # 00: paper white
        [0, 112, 255],    # 01: cobalt cyan-blue
        [225, 29, 72],    # 10: vivid crimson-magenta
        [9, 13, 22],      # 11: obsidian black
    ], dtype=np.uint8),
    MODE_CHROMA8: np.array([
        [255, 255, 255],  # 000: white
        [9, 13, 22],      # 001: black
        [229, 25, 45],    # 010: red
        [18, 184, 74],    # 011: emerald green
        [20, 90, 255],    # 100: royal blue
        [0, 200, 220],    # 101: cyan
        [223, 36, 195],   # 110: magenta
        [245, 207, 10],   # 111: yellow
    ], dtype=np.uint8),
}
INK_INDEX = {
    MODE_MONO: 1,
    MODE_CHROMA4: 3,
    MODE_CHROMA8: 1,
}

# Physical grid constants (in module units)
MIN_N = 20
MAX_N = 400
ANCHOR_SIZE = 6       # 6x6 corner / mid-edge reserved block
GUIDE_MIN_N = 44      # add 4 mid-edge bullseyes when N >= 44
INTERIOR_MIN_N = 76   # add interior alignment targets when N >= 76
BAND_H = 2            # serpentine data band height
PAGE_MARGIN = 3       # quiet zone in modules

# Bullseye circle radii in module units around block center (3.0, 3.0).
# Balanced 0.78-mod outer moat + 1.10-mod inner white ring survives MinFilter(3) thermal bleed.
ANCHOR_OUT_R = 2.22
ANCHOR_MID_R = 1.60
ANCHOR_IN_TL = 0.76   # larger TL core marks canonical orientation
ANCHOR_IN_OTHER = 0.50

HEADER_BITS = 64
HEADER_BYTES = 8
MIN_4COPY_N = 32

MIN_CELL_PX = 3
MAX_CELL_PX = 24


def auto_cell_px(N: int, mode: int | None = None) -> int:
    """Choose a compact, phone-camera-sharp pixel size per module for grid N."""
    if N <= 28:
        return 12
    if N <= 44:
        return 8
    if mode == MODE_CHROMA8 and N <= 112:
        return 8
    if N <= 160:
        return 6
    if N <= 240:
        return 4
    return 3


def normalize_cell_px(cell_px: int | None, N: int = 40, mode: int | None = None) -> int:
    if cell_px is None or int(cell_px) == 0:
        return auto_cell_px(N, mode)
    c = int(cell_px)
    if not (MIN_CELL_PX <= c <= MAX_CELL_PX):
        raise ValueError(f"cell_px must be between {MIN_CELL_PX} and {MAX_CELL_PX}")
    return c


def normalize_mode(mode: int | str | None) -> int:
    if mode is None:
        return MODE_CHROMA4
    if isinstance(mode, int):
        if mode not in BITS_PER_MODULE:
            raise ValueError(f"Unsupported mode id: {mode}")
        return mode
    key = str(mode).strip().lower()
    if key not in NAME_TO_MODE:
        raise ValueError(f"Unsupported mode: {mode!r} (expected mono, chroma4, or chroma8)")
    return NAME_TO_MODE[key]


def whiten_mask(r: int, c: int) -> int:
    """Deterministic 8-bit position mask for optical spectral uniformity."""
    mask64 = 0xFFFFFFFFFFFFFFFF
    z = (int(r) * 0x9E3779B97F4A7C15) ^ (int(c) * 0xBF58476D1CE4E5B9) ^ 0x517CC1B727220A95
    z &= mask64
    z = ((z ^ (z >> 29)) * 0xBF58476D1CE4E5B9) & mask64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & mask64
    return int((z ^ (z >> 31)) & 0xFF)


def _whiten_grid(rc: np.ndarray, bits: int) -> np.ndarray:
    """Vectorized deterministic position whitening mask for an (M, 2) coordinate array."""
    if len(rc) == 0:
        return np.zeros(0, dtype=np.uint8)
    r = rc[:, 0].astype(np.uint64)
    c = rc[:, 1].astype(np.uint64)
    c1 = np.uint64(0x9E3779B97F4A7C15)
    c2 = np.uint64(0xBF58476D1CE4E5B9)
    c3 = np.uint64(0x517CC1B727220A95)
    c4 = np.uint64(0x94D049BB133111EB)
    with np.errstate(over="ignore"):
        z = (r * c1) ^ (c * c2) ^ c3
        z = (z ^ (z >> np.uint64(29))) * c2
        z = (z ^ (z >> np.uint64(27))) * c4
        z = z ^ (z >> np.uint64(31))
    mask = (1 << bits) - 1
    return (z & np.uint64(mask)).astype(np.uint8)


# ---------------------------------------------------------------------------
# Grid geometry (corners, guides, interior alignment, timing, swatches, headers)
# ---------------------------------------------------------------------------
def _block(r0: int, c0: int, h: int, w: int) -> list[tuple[int, int]]:
    return [(r, c) for r in range(r0, r0 + h) for c in range(c0, c0 + w)]


def _anchor_blocks(N: int) -> list[tuple[int, int]]:
    """Top-left (r0, c0) of each 6x6 bullseye block."""
    blocks = [
        (0, 0),
        (0, N - ANCHOR_SIZE),
        (N - ANCHOR_SIZE, 0),
        (N - ANCHOR_SIZE, N - ANCHOR_SIZE),
    ]
    if N >= GUIDE_MIN_N:
        m = N // 2 - ANCHOR_SIZE // 2
        blocks.extend([
            (0, m),
            (N - ANCHOR_SIZE, m),
            (m, 0),
            (m, N - ANCHOR_SIZE),
        ])
    return blocks


def anchor_uvs(N: int) -> list[tuple[float, float]]:
    """Exact continuous bullseye centers in (col_u, row_v) module coordinates."""
    half = ANCHOR_SIZE * 0.5
    pts = [
        (half, half),
        (N - half, half),
        (half, N - half),
        (N - half, N - half),
    ]
    if N >= GUIDE_MIN_N:
        mid = float(N // 2)
        pts.extend([
            (mid, half),
            (mid, N - half),
            (half, mid),
            (N - half, mid),
        ])
    return pts


def anchor_template(N: int) -> np.ndarray:
    """Normalised [0..1] template coordinates matching anchor_uvs(N)."""
    half = ANCHOR_SIZE * 0.5
    span = max(1.0, float(N) - 2.0 * half)
    return np.array([((u - half) / span, (v - half) / span) for u, v in anchor_uvs(N)], dtype=np.float64)


def interior_targets(N: int) -> list[tuple[int, int]]:
    """Centers (r, c) of sparse 3x3 interior alignment targets (5x5 reserved) for N >= 76."""
    if N < INTERIOR_MIN_N:
        return []
    span = N - 24
    steps = max(1, int(round(span / 38.0)))
    coords = [int(round(12 + span * i / (steps + 1))) for i in range(1, steps + 1)]
    mid = N // 2
    out = []
    for r in coords:
        for c in coords:
            # Keep clear of mid-edge guide bands if somehow close
            if abs(r - mid) < 4 and (c < 10 or c > N - 11):
                continue
            out.append((r, c))
    return out


def timing_positions(N: int) -> list[tuple[int, int]]:
    """Perimeter 1-module alternating clock track along outer frame edges."""
    anchor_set = set()
    for r0, c0 in _anchor_blocks(N):
        anchor_set.update(_block(r0, c0, ANCHOR_SIZE, ANCHOR_SIZE))
    out: list[tuple[int, int]] = []
    for c in range(ANCHOR_SIZE, N - ANCHOR_SIZE):
        if (0, c) not in anchor_set:
            out.append((0, c))
        if (N - 1, c) not in anchor_set:
            out.append((N - 1, c))
    for r in range(ANCHOR_SIZE, N - ANCHOR_SIZE):
        if (r, 0) not in anchor_set:
            out.append((r, 0))
        if (r, N - 1) not in anchor_set:
            out.append((r, N - 1))
    return out


def _base_blocked(N: int) -> set[tuple[int, int]]:
    """Cells reserved purely by geometry (anchors, interior targets, timing border)."""
    blocked: set[tuple[int, int]] = set()
    for r0, c0 in _anchor_blocks(N):
        blocked.update(_block(r0, c0, ANCHOR_SIZE, ANCHOR_SIZE))
    for cr, cc in interior_targets(N):
        blocked.update(_block(cr - 2, cc - 2, 5, 5))
    blocked.update(timing_positions(N))
    return blocked


def header_copy_count(N: int) -> int:
    return 4 if N >= MIN_4COPY_N else 2


def header_positions(N: int) -> list[list[tuple[int, int]]]:
    """
    Deterministic mode-independent coordinates for the binary B&W header copies.

    Copies start on row/col 2 (leaving row 1 and N-2 near corners clean for
    optional color swatches) and wrap inward without touching anchors, timing
    border, or previous copies.
    """
    if N < MIN_N or N % 2 != 0:
        raise ValueError(f"Grid size N must be even and >= {MIN_N}, got {N}")
    blocked = _base_blocked(N)
    # Reserve swatch bands (r=1 and r=N-2 near corners) from header placement so
    # headers NEVER depend on mode and swatches NEVER collide with headers.
    for c in range(ANCHOR_SIZE, min(N - ANCHOR_SIZE, ANCHOR_SIZE + 8)):
        blocked.add((1, c))
        blocked.add((N - 2, c))
    for c in range(max(ANCHOR_SIZE, N - ANCHOR_SIZE - 8), N - ANCHOR_SIZE):
        blocked.add((1, c))
        blocked.add((N - 2, c))

    used = set(blocked)
    copies: list[list[tuple[int, int]]] = []

    def _take_top():
        pts = []
        for r in range(2, N - 2):
            cols = range(1, N - 1)
            for c in cols:
                if (r, c) not in used:
                    pts.append((r, c))
                    used.add((r, c))
                    if len(pts) == HEADER_BITS:
                        return pts
        raise ValueError(f"Grid {N} too small for top header copy")

    def _take_bottom():
        pts = []
        for r in range(N - 3, 1, -1):
            for c in range(N - 2, 0, -1):
                if (r, c) not in used:
                    pts.append((r, c))
                    used.add((r, c))
                    if len(pts) == HEADER_BITS:
                        return pts
        raise ValueError(f"Grid {N} too small for bottom header copy")

    def _take_left():
        pts = []
        for c in range(2, N - 2):
            for r in range(1, N - 1):
                if (r, c) not in used:
                    pts.append((r, c))
                    used.add((r, c))
                    if len(pts) == HEADER_BITS:
                        return pts
        raise ValueError(f"Grid {N} too small for left header copy")

    def _take_right():
        pts = []
        for c in range(N - 3, 1, -1):
            for r in range(N - 2, 0, -1):
                if (r, c) not in used:
                    pts.append((r, c))
                    used.add((r, c))
                    if len(pts) == HEADER_BITS:
                        return pts
        raise ValueError(f"Grid {N} too small for right header copy")

    copies.append(_take_top())
    copies.append(_take_bottom())
    if N >= MIN_4COPY_N:
        copies.append(_take_left())
        copies.append(_take_right())
    return copies


def swatch_positions(N: int, mode: int) -> list[list[tuple[int, int, int]]]:
    """
    On-code color calibration swatches placed beside the corners on r=1 and r=N-2.
    Returns 4 corner groups (or fewer on ultra-tiny N<28 for CHROMA-8), each holding
    [(r, c, color_idx), ...]. Empty for MODE_MONO.
    """
    mode = normalize_mode(mode)
    if mode == MODE_MONO:
        return []
    p = len(PALETTES[mode])
    blocked = _base_blocked(N)
    groups: list[list[tuple[int, int, int]]] = [[], [], [], []]  # TL, TR, BL, BR

    # On tiny grids (N < 28) with 8 colors, span across top (TL+TR) and bottom (BL+BR)
    if p == 8 and N < 28:
        avail_top = [c for c in range(ANCHOR_SIZE, N - ANCHOR_SIZE) if (1, c) not in blocked]
        avail_bot = [c for c in range(ANCHOR_SIZE, N - ANCHOR_SIZE) if (N - 2, c) not in blocked]
        for idx in range(min(p, len(avail_top))):
            groups[0].append((1, avail_top[idx], idx))
        for idx in range(min(p, len(avail_bot))):
            groups[2].append((N - 2, avail_bot[idx], idx))
        return [g for g in groups if g]

    # Standard: each of the 4 corners gets its own full palette strip on r=1 / r=N-2
    tl_c = [c for c in range(ANCHOR_SIZE, N // 2) if (1, c) not in blocked][:p]
    tr_c = [c for c in range(N - ANCHOR_SIZE - 1, N // 2 - 1, -1) if (1, c) not in blocked][:p]
    bl_c = [c for c in range(ANCHOR_SIZE, N // 2) if (N - 2, c) not in blocked][:p]
    br_c = [c for c in range(N - ANCHOR_SIZE - 1, N // 2 - 1, -1) if (N - 2, c) not in blocked][:p]

    for idx, c in enumerate(tl_c):
        groups[0].append((1, c, idx))
    for idx, c in enumerate(tr_c):
        groups[1].append((1, c, idx))
    for idx, c in enumerate(bl_c):
        groups[2].append((N - 2, c, idx))
    for idx, c in enumerate(br_c):
        groups[3].append((N - 2, c, idx))
    return [g for g in groups if g]


def page_order(N: int, mode: int = MODE_CHROMA4) -> tuple[np.ndarray, np.ndarray]:
    """Return (header_cells (H, 2), data_cells (D, 2)) in serpentine band order."""
    mode = normalize_mode(mode)
    hgroups = header_positions(N)
    blocked = _base_blocked(N)
    for grp in hgroups:
        blocked.update(grp)
    for grp in swatch_positions(N, mode):
        for r, c, _ in grp:
            blocked.add((r, c))

    data = []
    for rb in range(0, N, BAND_H):
        cols = range(N) if (rb // BAND_H) % 2 == 0 else range(N - 1, -1, -1)
        for c in cols:
            for r in range(rb, min(N, rb + BAND_H)):
                if (r, c) not in blocked:
                    data.append((r, c))
    hrc = np.array([rc for grp in hgroups for rc in grp], dtype=np.int32)
    drc = np.array(data, dtype=np.int32)
    return hrc, drc


def page_capacity_modules(N: int, mode: int = MODE_CHROMA4) -> int:
    _, drc = page_order(N, mode)
    return len(drc)


def page_capacity_bytes(N: int, mode: int = MODE_CHROMA4) -> int:
    mods = page_capacity_modules(N, mode)
    return (mods * BITS_PER_MODULE[normalize_mode(mode)]) // 8


def page_pixels(N: int, cell_px: int | None = None, margin: int = PAGE_MARGIN) -> int:
    return (N + 2 * margin) * normalize_cell_px(cell_px, N)


# ---------------------------------------------------------------------------
# Bit / Byte <-> Multi-bit Module Conversion
# ---------------------------------------------------------------------------
def bytes_to_modules(data: bytes, mode: int, total_modules: int | None = None) -> np.ndarray:
    """Pack bytes MSB-first into module state indices [0 .. 2^bps - 1]."""
    mode = normalize_mode(mode)
    bps = BITS_PER_MODULE[mode]
    bits = np.unpackbits(np.frombuffer(data, dtype=np.uint8), bitorder="big")
    need_bits = total_modules * bps if total_modules is not None else len(bits)
    if len(bits) < need_bits:
        bits = np.concatenate([bits, np.zeros(need_bits - len(bits), dtype=np.uint8)])
    rem = len(bits) % bps
    if rem:
        bits = np.concatenate([bits, np.zeros(bps - rem, dtype=np.uint8)])
    if bps == 1:
        return bits[:total_modules] if total_modules is not None else bits
    q = bits.reshape(-1, bps)
    pows = (1 << np.arange(bps - 1, -1, -1, dtype=np.uint8))
    vals = (q * pows).sum(axis=1).astype(np.uint8)
    return vals[:total_modules] if total_modules is not None else vals


def modules_to_bytes_and_conf(
    vals: np.ndarray, conf: np.ndarray, mode: int, n_bytes: int
) -> tuple[bytes, np.ndarray]:
    """
    Unpack module values + per-module confidence [0..1] into (raw_bytes, byte_conf).
    Each byte's confidence is the minimum confidence across all modules contributing
    bits to that byte, enabling soft-erasure Reed-Solomon recovery.
    """
    mode = normalize_mode(mode)
    bps = BITS_PER_MODULE[mode]
    v = np.asarray(vals, dtype=np.uint8).ravel()
    c = np.asarray(conf, dtype=np.float32).ravel()
    if bps == 1:
        need = n_bytes * 8
        bits = v[:need]
        b = np.packbits(bits, bitorder="big").tobytes()
        bconf = c[:need].reshape(n_bytes, 8).min(axis=1)
        return b, bconf

    shifts = np.arange(bps - 1, -1, -1, dtype=np.uint8)
    bits = ((v[:, None] >> shifts) & 1).astype(np.uint8).ravel()
    bit_conf = np.repeat(c, bps)
    need = n_bytes * 8
    if len(bits) < need:
        raise ValueError(f"Insufficient modules: got {len(bits)} bits, need {need}")
    b = np.packbits(bits[:need], bitorder="big").tobytes()
    bconf = bit_conf[:need].reshape(n_bytes, 8).min(axis=1)
    return b, bconf


# ---------------------------------------------------------------------------
# Fast Vectorized Sigil Page Renderer
# ---------------------------------------------------------------------------
def _make_squircle_tile(cell: int, color: np.ndarray, fill_ratio: float = 0.86) -> np.ndarray:
    """Supersampled anti-aliased rounded squircle tile on white paper."""
    if cell <= 4:
        tile = np.full((cell, cell, 3), 255, dtype=np.uint8)
        if np.all(color == 255):
            return tile
        tile[:, :] = color
        return tile
    ss_f = 4
    sz = cell * ss_f
    pad = max(1, int(round(sz * (1.0 - fill_ratio) * 0.5)))
    rad = max(2, int(round((sz - 2 * pad) * 0.24)))
    im = Image.new("RGB", (sz, sz), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    dr.rounded_rectangle([pad, pad, sz - 1 - pad, sz - 1 - pad], radius=rad,
                         fill=(int(color[0]), int(color[1]), int(color[2])))
    small = im.resize((cell, cell), Image.Resampling.BOX)
    return np.asarray(small, dtype=np.uint8)


def _mono_connected_sprites(cell: int) -> np.ndarray:
    """
    Build 16 sprites (index bitmask: N=1, E=2, S=4, W=8) for sleek connected-rounded
    B&W modules. At cell <= 4, uses crisp full-cell blocks for maximum camera contrast.
    """
    sprites = np.full((16, cell, cell, 3), 255, dtype=np.uint8)
    if cell <= 4:
        sprites[:, :, :] = 0
        return sprites
    ss_f = 4
    sz = cell * ss_f
    m = max(1, int(round(sz * 0.10)))  # clean optical inset where no neighbor connects
    rad = max(2, int(round(sz * 0.24)))
    for mask in range(16):
        has_n = bool(mask & 1)
        has_e = bool(mask & 2)
        has_s = bool(mask & 4)
        has_w = bool(mask & 8)
        x0 = 0 if has_w else m
        y0 = 0 if has_n else m
        x1 = sz - 1 if has_e else sz - 1 - m
        y1 = sz - 1 if has_s else sz - 1 - m
        im = Image.new("RGB", (sz, sz), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle([x0, y0, x1, y1], radius=rad, fill=(0, 0, 0))
        # Square off connected corners so neighboring modules fuse seamlessly
        if has_n or has_w:
            dr.rectangle([x0, y0, min(x1, x0 + rad), min(y1, y0 + rad)], fill=(0, 0, 0))
        if has_n or has_e:
            dr.rectangle([max(x0, x1 - rad), y0, x1, min(y1, y0 + rad)], fill=(0, 0, 0))
        if has_s or has_w:
            dr.rectangle([x0, max(y0, y1 - rad), min(x1, x0 + rad), y1], fill=(0, 0, 0))
        if has_s or has_e:
            dr.rectangle([max(x0, x1 - rad), max(y0, y1 - rad), x1, y1], fill=(0, 0, 0))
        sprites[mask] = np.asarray(im.resize((cell, cell), Image.Resampling.BOX), dtype=np.uint8)
    return sprites


def render_page(
    N: int,
    mode: int,
    header_bits: np.ndarray,
    data_mods: np.ndarray,
    cell_px: int | None = None,
    margin: int = PAGE_MARGIN,
) -> np.ndarray:
    """
    Render one complete SIGIL 4.0 code page as a 3-channel uint8 RGB image
    (pure grayscale values in MONO mode; rich calibrated tiles in CHROMA modes).
    """
    mode = normalize_mode(mode)
    cell = normalize_cell_px(cell_px, N, mode)
    pal = PALETTES[mode]
    ink_idx = INK_INDEX[mode]
    bps = BITS_PER_MODULE[mode]

    # Logical N x N grid of palette indices (0 = white)
    grid = np.zeros((N, N), dtype=np.uint8)

    # 1. Perimeter alternating timing track
    for r, c in timing_positions(N):
        grid[r, c] = ink_idx if ((r + c) % 2 == 0) else 0

    # 2. Binary B&W header copies (0 -> white, 1 -> dark ink)
    hrc, drc = page_order(N, mode)
    h_mask = _whiten_grid(hrc, 1)
    h_vals = np.asarray([int(header_bits[k % HEADER_BITS]) for k in range(len(hrc))], dtype=np.uint8) ^ h_mask
    grid[hrc[:, 0], hrc[:, 1]] = np.where(h_vals > 0, ink_idx, 0).astype(np.uint8)

    # 3. Color calibration swatches (CHROMA modes only)
    for grp in swatch_positions(N, mode):
        for r, c, col_idx in grp:
            grid[r, c] = col_idx

    # 4. Whitened data modules (unused tail cells hold deterministic whitened zeros)
    d_mask = _whiten_grid(drc, bps)
    d_raw = np.zeros(len(drc), dtype=np.uint8)
    take = min(len(data_mods), len(drc))
    d_raw[:take] = np.asarray(data_mods[:take], dtype=np.uint8)
    d_vals = d_raw ^ d_mask
    grid[drc[:, 0], drc[:, 1]] = d_vals

    # 5. Blit module grid onto full canvas via vectorized sprite indexing
    side = (N + 2 * margin) * cell
    canvas = np.full((side, side, 3), 255, dtype=np.uint8)
    origin = margin * cell

    if mode == MODE_MONO:
        sprites = _mono_connected_sprites(cell)
        on = (grid > 0).astype(np.uint8)
        nb_mask = np.zeros((N, N), dtype=np.uint8)
        nb_mask[1:, :] |= on[:-1, :] * 1
        nb_mask[:, :-1] |= on[:, 1:] * 2
        nb_mask[:-1, :] |= on[1:, :] * 4
        nb_mask[:, 1:] |= on[:, :-1] * 8
        # Render white cells as white (255), black cells using connected neighbor mask
        patches = sprites[nb_mask]  # (N, N, cell, cell, 3)
        patches[on == 0] = 255
    else:
        fill_r = 0.78 if mode == MODE_CHROMA8 else 0.86
        tiles = np.stack([_make_squircle_tile(cell, pal[i], fill_ratio=fill_r) for i in range(len(pal))])
        patches = tiles[grid]  # (N, N, cell, cell, 3)

    # Ensure pure solid squares for timing track and swatches so calibration stays 100% pure
    for r, c in timing_positions(N):
        patches[r, c] = pal[grid[r, c]]
    for grp in swatch_positions(N, mode):
        for r, c, col_idx in grp:
            patches[r, c] = pal[col_idx]

    rendered = patches.transpose(0, 2, 1, 3, 4).reshape(N * cell, N * cell, 3)
    canvas[origin:origin + N * cell, origin:origin + N * cell] = rendered

    # 6. Draw crisp circular bullseye anchors & interior 3x3 alignment targets (supersampled)
    ink_rgb = (int(pal[ink_idx, 0]), int(pal[ink_idx, 1]), int(pal[ink_idx, 2]))
    paper_rgb = (255, 255, 255)
    im = Image.fromarray(canvas, mode="RGB")
    dr = ImageDraw.Draw(im)

    for idx, (au, av) in enumerate(anchor_uvs(N)):
        cx, cy = origin + au * cell, origin + av * cell
        ri = ANCHOR_IN_TL if idx == 0 else ANCHOR_IN_OTHER
        for rad, col in ((ANCHOR_OUT_R, ink_rgb), (ANCHOR_MID_R, paper_rgb), (ri, ink_rgb)):
            rpx = rad * cell
            dr.ellipse([cx - rpx, cy - rpx, cx + rpx, cy + rpx], fill=col)

    for cr, cc in interior_targets(N):
        cx, cy = origin + (cc + 0.5) * cell, origin + (cr + 0.5) * cell
        # Hollow alignment ring (no center dot) so outer bullseye detection ignores it
        for rad, col in ((1.45, ink_rgb), (0.72, paper_rgb)):
            rpx = rad * cell
            dr.ellipse([cx - rpx, cy - rpx, cx + rpx, cy + rpx], fill=col)

    return np.asarray(im, dtype=np.uint8)
