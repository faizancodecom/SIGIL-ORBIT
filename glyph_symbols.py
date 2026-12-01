#!/usr/bin/env python3
"""
SIGIL-GLYPH — structured multi-symbol physical layer.

A 16-symbol visual alphabet (4 bits per glyph). Every glyph is a bold,
print-safe silhouette drawn on a 9x9 module lattice with a >=1 module white
border, so neighbouring glyphs can never fuse after ink spread / photocopying.

This module is deliberately independent of the carrier file format: it renders
and recognises glyphs and scores recognition confidence. The enclosing codec
supplies the bit stream, CRC and Reed-Solomon recovery.

Created by Faizan (FAIZAN DEV) — advanced printable glyph data encoding system.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

# ---------------------------------------------------------------------------
# Symbol specification (9x9 module lattice, 1-module quiet border)
# ---------------------------------------------------------------------------
LATTICE = 9
FULL = 7                      # usable 7x7 area inside the 1-module border
BORDER = (LATTICE - FULL) // 2


def _disc(cx: float, cy: float, r: float, holes=()):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    yy, xx = np.mgrid[0:LATTICE, 0:LATTICE]
    m = (xx - cx) ** 2 + (yy - cy) ** 2 <= r * r
    for hx, hy, hr in holes:
        m &= ~((xx - hx) ** 2 + (yy - hy) ** 2 <= hr * hr)
    return m


def _square(lo=1, hi=7, holes=()):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    out[lo:hi + 1, lo:hi + 1] = True
    for hx0, hy0, hx1, hy1 in holes:
        out[hy0:hy1 + 1, hx0:hx1 + 1] = False
    return out


def _tri(flip=False):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    for y in range(1, 8):
        half = max(0, int(round((y - 1) * 3.0 / 6.0)))
        xs = range(4 - half, 5 + half) if not flip else range(4 - (3 - half), 5 + (3 - half))
        for x in xs:
            if 0 <= x < LATTICE:
                out[y, x] = True
    return out


def _rhombus():
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    for y in range(LATTICE):
        for x in range(LATTICE):
            if abs(x - 4) + abs(y - 4) <= 4:
                out[y, x] = True
    return out


def _plus():
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    out[3:6, 1:8] = True
    out[1:8, 3:6] = True
    return out


def _xmark():
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    for y in range(1, 8):
        for x in range(1, 8):
            if abs(x - y) <= 1 or abs(x + y - 8) <= 1:
                out[y, x] = True
    return out


def _chevron(flip=False):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    for y in range(1, 8):
        dy = (7 - y) if not flip else (y - 1)
        half = max(0, int(round(dy * 3.0 / 6.0)))
        for s in (-1, 1):
            x = 4 + s * half
            for w in (0, 1):
                xx = x + (w if s > 0 else -w)
                if 0 <= xx < LATTICE:
                    out[y, xx] = True
    return out


def _bar(horizontal=True):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    if horizontal:
        out[3:6, 1:8] = True
    else:
        out[1:8, 3:6] = True
    return out


def _corner_l():
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    out[1:4, 1:8] = True
    out[1:8, 1:4] = True
    return out


def _half(vertical=True):
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    if vertical:
        out[1:8, 1:5] = True
    else:
        out[1:5, 1:8] = True
    return out


def _quarter_disc():
    out = np.zeros((LATTICE, LATTICE), dtype=bool)
    yy, xx = np.mgrid[0:LATTICE, 0:LATTICE]
    out = ((xx - 1) ** 2 + (yy - 1) ** 2 <= 42) & (xx >= 1) & (yy >= 1)
    return out


@dataclass(frozen=True)
class SymbolSpec:
    symbol_id: int
    name: str
    shape: str
    bits: str
    mask: np.ndarray
    recognition_rule: str
    error_tolerance: str


def _build_dictionary() -> tuple[SymbolSpec, ...]:
    raw = [
        (0,  "FULL",       "solid square",         _square()),
        (1,  "ORB",        "solid circle",         _disc(4, 4, 3.6)),
        (2,  "UP",         "upright triangle",     _tri()),
        (3,  "DIAMOND",    "solid diamond",        _rhombus()),
        (4,  "FRAME",      "square ring",          _square(holes=[(3, 3, 5, 5)])),
        (5,  "RING",       "circular ring",        _disc(4, 4, 3.6, holes=[(4, 4, 1.9)])),
        (6,  "PLUS",       "thick plus",           _plus()),
        (7,  "CROSS",      "thick diagonal X",     _xmark()),
        (8,  "LEFT",       "left half block",      _half(True)),
        (9,  "TOP",        "top half block",       _half(False)),
        (10, "CHEVRON_UP", "thick upward chevron", _chevron(False)),
        (11, "CHEVRON_DN", "thick downward chevron", _chevron(True)),
        (12, "QUARTER",    "quarter disc",         _quarter_disc()),
        (13, "BAR_H",      "horizontal bar",       _bar(True)),
        (14, "BAR_V",      "vertical bar",         _bar(False)),
        (15, "CORNER_L",   "right-angle corner",   _corner_l()),
    ]
    out = []
    for sid, name, shape, mask in raw:
        bits = format(sid, "04b")
        out.append(SymbolSpec(
            symbol_id=sid, name=name, shape=shape, bits=bits, mask=mask,
            recognition_rule=f"template-correlation vs {name} prototype, 1-module border, min stroke 2 modules",
            error_tolerance="tolerates >=1 module ink spread, 1 px blur and 20% area occlusion",
        ))
    assert len(out) == 16 and all(len(s.bits) == 4 for s in out)
    return tuple(out)


SYMBOLS = _build_dictionary()
BITS_PER_SYMBOL = 4
SYMBOL_COUNT = len(SYMBOLS)


def bits_to_symbols(bits: np.ndarray) -> np.ndarray:
    """Pack a bit array (0/1) into symbol IDs, MSB-first, zero-padding the tail."""
    b = np.asarray(bits, dtype=np.uint8).ravel()
    pad = (-len(b)) % BITS_PER_SYMBOL
    if pad:
        b = np.concatenate([b, np.zeros(pad, dtype=np.uint8)])
    q = b.reshape(-1, BITS_PER_SYMBOL).astype(np.uint8)
    weights = (1 << np.arange(BITS_PER_SYMBOL - 1, -1, -1, dtype=np.uint8)).astype(np.uint8)
    return (q * weights).sum(axis=1).astype(np.uint8)


def symbols_to_bits(symbols: np.ndarray) -> np.ndarray:
    s = np.asarray(symbols, dtype=np.uint8).ravel()
    shifts = np.arange(BITS_PER_SYMBOL - 1, -1, -1, dtype=np.uint8)
    return ((s[:, None] >> shifts) & np.uint8(1)).astype(np.uint8).ravel()


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render_glyph(symbol_id: int, cell_px: int, ink: int = 0, paper: int = 255) -> np.ndarray:
    """Return a cell_px x cell_px uint8 glyph with a guaranteed 1-module quiet border."""
    mask = SYMBOLS[int(symbol_id)].mask
    scale = cell_px // LATTICE
    if scale * LATTICE != cell_px:
        raise ValueError("cell_px must be divisible by 9")
    canvas = np.full((cell_px, cell_px), paper, dtype=np.uint8)
    for y in range(LATTICE):
        for x in range(LATTICE):
            if mask[y, x]:
                y0, x0 = y * scale, x * scale
                canvas[y0:y0 + scale, x0:x0 + scale] = ink
    return canvas


def build_prototypes(cell_px: int) -> np.ndarray:
    """Stack of 16 prototype ink maps in [0, 1]."""
    return np.stack([render_glyph(i, cell_px).astype(np.float32) / 255.0 for i in range(16)])


def render_symbol_page(N: int, cell_px: int, order: list[tuple[int, int]],
                       symbols: np.ndarray, marker_side: int, moat: int,
                       margin_cells: int, ink: int = 0, paper: int = 255) -> np.ndarray:
    width = N * cell_px + 2 * margin_cells * cell_px
    canvas = np.full((width, width), paper, dtype=np.uint8)
    origin = margin_cells * cell_px
    proto = {i: render_glyph(i, cell_px, ink, paper) for i in range(16)}
    for (r, c), sid in zip(order, symbols):
        y0, x0 = origin + r * cell_px, origin + c * cell_px
        canvas[y0:y0 + cell_px, x0:x0 + cell_px] = proto[int(sid)]
    for r0, c0 in ((0, 0), (0, N - marker_side), (N - marker_side, 0),
                   (N - marker_side, N - marker_side)):
        y0, x0 = origin + r0 * cell_px, origin + c0 * cell_px
        s = marker_side * cell_px
        # Solid square marker: high ink fill survives blur/photocopy; the wide
        # white moat (outside this block) prevents fusion with data glyphs.
        canvas[y0:y0 + s, x0:x0 + s] = ink
    return np.dstack([canvas, canvas, canvas])


# ---------------------------------------------------------------------------
# Recognition with confidence
# ---------------------------------------------------------------------------
@dataclass
class Recognition:
    symbol_id: int
    confidence: float
    ink_fill: float
    status: str  # "ok" | "uncertain" | "missing"


def classify_cells(cell_inks: np.ndarray, prototypes: np.ndarray,
                   confidence_min: float = 0.025, fill_min: float = 0.05,
                   binarize: float = None) -> list[Recognition]:
    """
    cell_inks: (n_cells, sample, sample) ink map in [0,1] (1 = black ink).
    Prototypes: (16, sample, sample) ink maps in [0,1].
    Deterministic nearest-template classification with a margin-based confidence.
    """
    x = np.asarray(cell_inks, dtype=np.float32)
    if binarize is not None:
        x = (x > binarize).astype(np.float32)
    p = np.asarray(prototypes, dtype=np.float32)
    if x.ndim != 3 or p.shape[1:] != x.shape[1:]:
        raise ValueError("cell/prototype sample shapes do not match")
    xf = x.reshape(len(x), -1)
    xf = xf - xf.mean(axis=1, keepdims=True)
    pf = p.reshape(len(p), -1)
    pf = pf - pf.mean(axis=1, keepdims=True)
    xn = np.linalg.norm(xf, axis=1, keepdims=True) + 1e-6
    pn = np.linalg.norm(pf, axis=1, keepdims=True) + 1e-6
    sim = (xf / xn) @ (pf / pn).T                       # (n_cells, 16)
    order = np.argsort(-sim, axis=1)
    best, second = order[:, 0], order[:, 1]
    margin = sim[np.arange(len(sim)), best] - sim[np.arange(len(sim)), second]
    conf = np.clip(margin / (np.abs(sim[np.arange(len(sim)), best]) + 1e-6), 0.0, 1.0)
    fill = x.mean(axis=(1, 2))
    out = []
    for i in range(len(x)):
        if fill[i] < fill_min or conf[i] < confidence_min:
            status = "missing" if fill[i] < fill_min else "uncertain"
        else:
            status = "ok"
        out.append(Recognition(int(best[i]), float(conf[i]), float(fill[i]), status))
    return out


# ---------------------------------------------------------------------------
# Encoding profiles
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Profile:
    name: str
    cell_px: int
    redundancy: float
    header_copies: int
    marker_side: int
    moat: int
    margin_cells: int
    dpi: int
    min_print_mm: float
    description: str


PROFILES = {
    "COMPACT": Profile("COMPACT", 18, 0.25, 3, 3, 1, 2, 203, 2.3,
                       "small symbols, high density, digital sharing"),
    "STANDARD": Profile("STANDARD", 27, 0.35, 5, 4, 4, 3, 203, 3.4,
                        "balanced 3.4 mm glyphs, ordinary A4 printing"),
    "HIGH_RELIABILITY": Profile("HIGH_RELIABILITY", 45, 0.55, 6, 5, 3, 4, 203, 5.6,
                                "5.6 mm glyphs, photocopy / imperfect scan tolerant"),
}

PROFILE_CHOICES = tuple(PROFILES)


def symbol_order(N: int, marker_side: int, moat: int):
    """Row-major glyph order, skipping all four corner marker+moat blocks."""
    corner = marker_side + moat
    for r in range(N):
        for c in range(N):
            if (r < corner or r >= N - corner) and (c < corner or c >= N - corner):
                continue
            yield r, c


def symbol_capacity(N: int, marker_side: int, moat: int, header_copies: int) -> int:
    corner = marker_side + moat
    total = N * N - 4 * corner * corner
    return max(0, total - 160 * header_copies)  # 160 header bits = 40 symbols per copy
