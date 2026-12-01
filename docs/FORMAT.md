# SIGIL 4.0 (SIGIL-NEXUS) Physical & Codec Specification

This document is the normative specification of **SIGIL 4.0** (`SIGIL-4.0`),
implemented in [`sigil_symbols.py`](../sigil_symbols.py) and
[`sigil_code.py`](../sigil_code.py).

---

## 1. Optical Modes & Palettes

| Mode ID | Name | Bits/Module | Palette | Intended Use |
|---|---|---|---|---|
| `0` | `mono` | 1 | `#FFFFFF`, `#000000` | B&W laser, 203-DPI thermal, photocopies |
| `1` | `chroma4` | 2 | `#FFFFFF`, `#0070FF`, `#E11D48`, `#090D16` | Default compact camera & color print (2× QR) |
| `2` | `chroma8` | 3 | White, Black, Red, Green, Blue, Cyan, Magenta, Yellow | Ultra-dense screen & color print (3× QR) |

- Non-white modules in `chroma4` (`86%` fill) and `chroma8` (`78%` fill) render as
  anti-aliased squircle tiles inset within white paper to prevent JPEG `4:2:0`
  and optical bleed across neighbors.
- `mono` modules (`cell_px >= 5`) render as a 16-mask connected rounded lattice
  with `10%` non-connected border inset to resist `MinFilter(3)` ink spread.

---

## 2. Grid Layout (`N × N` Modules, Even `20 ≤ N ≤ 400`)

- **Quiet zone:** `PAGE_MARGIN = 3` modules on all 4 sides.
- **Adaptive module size (`auto_cell_px`):** `12 px` (`N≤28`), `8 px` (`N≤44` or `chroma8` `N≤112`), `6 px` (`N≤160`), `4 px` (`N≤240`), `3 px` (`N>240`).
- **Corner Bullseye Anchors (`6×6` blocks):** Centered at `(3,3)`, `(N-3,3)`, `(3,N-3)`, `(N-3,N-3)` with radii `2.22 / 1.60 / 0.50` (`0.76` inner core for TL orientation).
- **Mid-Edge Guide Bullseyes (`N ≥ 44`):** Four additional `6×6` bullseyes at `(N/2, 3)`, `(N/2, N-3)`, `(3, N/2)`, `(N-3, N/2)`.
- **Interior Alignment Targets (`N ≥ 76`):** Hollow rings (`1.45 / 0.72`, no center dot) inside `5×5` white moats every `~38` modules for local camera-lens refinement.
- **Perimeter Timing Track:** Alternating `1, 0, 1, 0` along `r ∈ {0, N-1}` and `c ∈ {0, N-1}` (skipping anchor blocks). Used for `0.05 ms` phase scoring during grid size `N` detection.
- **On-Code Color Calibration Swatches (`chroma4` / `chroma8`):** Placed along `r = 1` and `r = N-2` beside the 4 corners, enabling spatially interpolated local RGB palette calibration under uneven lighting and color-temperature shifts.

---

## 3. Binary 64-Bit Header (8 Bytes, CRC-24)

Header bits are always rendered in **binary B&W** (`0 = white`, `1 = dark ink`)
XORed with a deterministic position-whitening mask (`_whiten_grid`), placed in
**2 opposite copies** (`N < 32`) or **4 edge copies** (`N ≥ 32`) so the decoder
reads the header before knowing the optical mode or color calibration.

| Bits | Width | Field |
|---|---|---|
| `39..36` | 4 | Magic / Version (`0x4`) |
| `35..34` | 2 | Optical mode (`0=mono`, `1=chroma4`, `2=chroma8`) |
| `33..32` | 2 | Compression (`0=raw`, `1=deflate`, `2=lzma2`) |
| `31..29` | 3 | Data type (`0=binary, 1=text, 2=structured, 3=image, 4=video, 5=audio`) |
| `28..26` | 3 | ECC tier index (`(15, 20, 35, 45, 60, 80, 100, 130)%`) |
| `25..18` | 8 | `N // 2` (`N` from `20..400`) |
| `17..0` | 18 | Compressed stream byte length (up to `262,143` bytes) |
| Trailing 24 | 24 | `zlib.crc32(hdr5) & 0xFFFFFF` |

---

## 4. Container, Compression & Error-and-Erasure Reed–Solomon

1. **Container:** `uleb128(name_len) | name_utf8 | uleb128(raw_len) | uint32_le(CRC32) | raw`.
2. **Compression:** Shortest of `raw`, `raw-deflate (level 9, wbits=-15)`, or `raw-LZMA2`.
3. **ECC Tiers:** `compact` (`20%`), `balanced` (`35%`, default), `strong` (`60%`), `armored` (`100%`), `max` (`130%`). Any slack inside the chosen grid `N` auto-upgrades the ECC tier at zero size cost.
4. **GF(2⁸) Reed–Solomon (`0x11D`):** Systematic blocks (`k + r ≤ 255`), decoded by **Berlekamp–Massey + Chien + Forney** supporting simultaneous unknown errors $t$ and soft-flagged erasures $e$ up to $2t + e \le r$.
5. **Coprime Byte Permutation:** Spreads bytes uniformly across serpentine `BAND_H = 2` scan order so localized scratches, missing corners, or erased halves affect each RS block proportionally.
6. **Dead-Zone Erasure Detector:** A `5×5` local signal standard-deviation filter over the whitened data field (+ 1-module boundary dilation) flags flat erased whiteout or solid ink-spill regions as `conf = 0.0` erasures.
