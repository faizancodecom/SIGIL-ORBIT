# SIGIL-GLYPH — Visual Symbol Language Specification

**Created by Faizan (FAIZAN DEV).**

**Implementation:** [`glyph_symbols.py`](glyph_symbols.py) · **Codec integration:** [`sigil_code.py`](sigil_code.py)
**Measured benchmark:** [`benchmark_results.json`](benchmark_results.json) · **Runner:** [`benchmark_glyph.py`](benchmark_glyph.py)

This is an addition to the existing SIGIL codec — not a QR-code conversion. The
legacy 1-bit module GRID and 32-bit crest pages remain fully decodable as
fallbacks; the new layer is an opt-in `--profile` symbol language with a 16-glyph
alphabet (4 bits per glyph).

## 1. Symbol architecture

Every glyph occupies one square cell on a 9×9 module lattice with a **1-module
white border** (guaranteed quiet zone). The usable drawing area is 7×7 modules;
every stroke is at least 2 modules thick. Glyphs are pure `#000000` on
`#FFFFFF` with no anti-aliasing in the printed output.

| ID | Name | Shape | Bits | Recognition rule | Error tolerance |
|----|------|-------|------|------------------|-----------------|
| 0 | FULL | solid square | 0000 | template correlation, high fill, square bbox | ≥1 module ink spread |
| 1 | ORB | solid circle | 0001 | template correlation, radial symmetry | 1 px blur |
| 2 | UP | upright triangle | 0010 | template correlation, triangular silhouette | 20% area occlusion |
| 3 | DIAMOND | solid diamond | 0011 | template correlation, diagonal edges | 1 px blur |
| 4 | FRAME | square ring | 0100 | template correlation, central hole | ≥1 module stroke loss |
| 5 | RING | circular ring | 0101 | template correlation, annular hole | 1 px blur |
| 6 | PLUS | thick plus | 0110 | template correlation, 4-fold symmetry | ≥1 module ink spread |
| 7 | CROSS | thick diagonal X | 0111 | template correlation, diagonal symmetry | 20% occlusion |
| 8 | LEFT | left half block | 1000 | template correlation, half fill | 1 px blur |
| 9 | TOP | top half block | 1001 | template correlation, half fill | 1 px blur |
| 10 | CHEVRON_UP | upward chevron | 1010 | template correlation, V silhouette | 1 px blur |
| 11 | CHEVRON_DN | downward chevron | 1011 | template correlation, inverted V | 1 px blur |
| 12 | QUARTER | quarter disc | 1100 | template correlation, quadrant fill | 20% occlusion |
| 13 | BAR_H | horizontal bar | 1101 | template correlation, horizontal fill | ≥1 module ink spread |
| 14 | BAR_V | vertical bar | 1110 | template correlation, vertical fill | ≥1 module ink spread |
| 15 | CORNER_L | right-angle corner | 1111 | template correlation, L silhouette | 1 px blur |

**Design rules enforced:** identical lattice and dimensions for all glyphs;
≥1 module inter-glyph quiet zone; no sub-pixel detail; high fill contrast;
distinct silhouette families (solid / ring / half / bar / chevron / corner).

## 2. Print-safe encoding profiles

| Profile | Cell | Glyph @203 DPI | Redundancy | Header copies | Marker side | Moat | Intended use |
|---------|------|----------------|------------|---------------|-------------|------|--------------|
| COMPACT | 18 px | 2.3 mm | 25% | 3 | 3 cells | 1 cell | digital sharing, dense pages |
| STANDARD | 27 px | 3.4 mm | 35% | 5 | 4 cells | 4 cells | ordinary A4 B&W printing |
| HIGH_RELIABILITY | 45 px | 5.6 mm | 55% | 6 | 5 cells | 3 cells | photocopy / imperfect scan |

Each page has a `margin_cells` white quiet zone, four solid square calibration
markers, and a wide moat so camera blur or ink spread never fuses a marker with
data glyphs. Encoding is always **one page**; the grid grows until the whole
payload fits. Nothing is silently truncated.

```bash
python sigil_code.py encode photo.png --profile STANDARD
python sigil_code.py encode video.mp4 --profile HIGH_RELIABILITY
python sigil_code.py decode page_0000.png
```

## 3. Recognition and calibration engine

1. **Calibration:** four solid square markers are found by 8-connected component
   analysis (aspect, area, fill and corner-proximity filters). A missing corner
   is inferred from the other three (parallelogram rule).
2. **Perspective correction:** a homography is fitted from the four marker
   centroids and the marker index guessed from their pitch. Header CRC acts as
   the final geometry verifier.
3. **Symbol sampling:** each cell is bilinearly sampled to a 12×12 ink map and
   locally contrast-normalized against the page background/foreground.
4. **Classification:** deterministic cosine-template matching against all 16
   prototypes; confidence = normalized gap between best and second-best match.
   Status is `ok`, `uncertain` (low margin) or `missing` (no ink).
5. **Header repair:** majority vote across repeated header copies plus
   single-symbol substitution from disagreeing copies, verified by CRC-32.

## 4. Recovery architecture

Unchanged, proven codec core is reused: Cauchy GF(2^8) Reed–Solomon blocks
(25–55% by profile), CRC-16/CRC-32 per chunk, coprime interleaving, and Chase-1
soft rescue. Uncertain glyphs are treated as **erasures**, never guessed: a
chunk with a failed CRC is passed to the RS solver as an erasure and only
accepted if the block checksum validates. Every recovered file is SHA-256
verified against the embedded manifest.

## 5. Measured benchmark (not estimated)

Run `python benchmark_glyph.py` to regenerate `benchmark_results.json`. Latest
measured run (2,000-byte payload, this machine):

- Symbol recognition: 16/16 clean, 16/16 at blur σ=0.8, 13/16 at blur σ=1.4 +
  contrast loss, 15/16 photocopy simulation.
- Round-trip: COMPACT 1512 px / 0.087 s encode / 0.48 s decode; STANDARD 2322 px
  / 0.14 s / 0.46 s; HIGH_RELIABILITY 4320 px / 0.37 s / 2.24 s — all exact.
- Distortion suite (full-file decode success is recorded in the JSON): JPEG q70,
  1200 px downscale, blur+JPEG, 10% corner occlusion and a scratch line pass on
  all three profiles; a raw `MinFilter(3)` ink-bloom pass passes on
  HIGH_RELIABILITY; **8° rotation currently fails on the glyph layer** and is
  reported honestly rather than claimed as supported. The legacy GRID decoder
  remains available for rotated crest/grid pages.
