# SIGIL 4.0 (SIGIL-NEXUS) — Compact High-Density Optical Code

**Created by Faizan (FAIZAN DEV).** · **Version 4.0.0** · **MIT License**

> A next-generation 2D optical code format engineered to outperform standard QR
> codes on **spatial density (up to 3× bits/module)**, **single-code capacity**,
> **smart media compression**, and **soft-erasure Reed–Solomon damage recovery**,
> while staying crisp and compact (~288–840 px typical).

---

## Why SIGIL 4.0 beats QR codes (and replaces bloated legacy v1–v3)

Earlier SIGIL v3 used `15×15` (`30×30 px`) dials holding 12 bits (`0.053 bits/module²`)
and forced `MIN_N = 36` (`1,260×1,260 px` minimum) plus `130%` parity — producing
huge `2,100–3,720 px` matrices even for small files.

**SIGIL 4.0** fixes the size problem completely and achieves **10×–28× smaller pixel area**
than v3 while beating standard QR codes across every core metric:

| Property | Standard QR (ISO 18004) | Legacy SIGIL v3 | **SIGIL 4.0 (SIGIL-NEXUS)** |
|---|---|---|---|
| **Density** | 1 bit/module (B&W only) | 0.053 bits/module | **1 / 2 / 3 bits/module** (`mono`, `chroma4`, `chroma8`) |
| **Short URL (29 B)** | 25×25 modules | 36×36 dials (1,260×1,260 px) | **24×24 modules (`360×360 px` in `chroma4`)** |
| **2 KB Binary Payload** | 173×173 (ECC-L 7% only; impossible at ECC-H) | 64×64 dials (2,100×2,100 px) | **`chroma8`: 92×92 (`784 px`) · `chroma4`: 110×110 (`696 px`) · `mono`: 152×152 (`948 px`)** |
| **Max 1-Page Capacity** | Hard ceiling **2,953 bytes** | ~30 KB (giant poster) | **Up to ~150+ KB** (smart AVIF / LZMA2 / raw-deflate / MP4) |
| **Error Correction** | Hard-decision RS (7–30% erasure, ≤15% random errors) | Erasure-only Cauchy + chunk CRCs (2.53× bloat) | **Berlekamp–Massey + Forney Error & Soft-Erasure RS** (zero inner CRC waste; up to **50%** erasure in `armored`) |
| **Geometry & Perspective** | 3 square corners (fails if 1 corner torn) | 8 giant 4×4 blocks (128 cells) | **Compact 6×6 circular bullseyes + perimeter clock track + interior targets + 3-corner parallelogram fallback** |
| **Color Calibration** | None | None | **On-code 4-corner palette swatches** (auto-calibrates screen tint, white balance & shadow) |
| **Metadata & Integrity** | Raw payload only | 21 B × 8 copies (112 cells) | **64-bit CRC-24 B&W header (2× or 4×) + varint container CRC-32** |

---

## Three Optical Modes (Auto-Detected by Decoder)

- **`chroma4` (Default — 2 bits/module):** Four maximally separated jewel-tone squircle tiles (`White`, `Cobalt Blue`, `Crimson Red`, `Obsidian Black`) with built-in white inter-tile gaps and on-code 4-corner swatches. **2× denser than QR** while resisting shadows, blur, JPEG compression, and camera white-balance shifts.
- **`chroma8` (Ultra — 3 bits/module):** Eight RGB-cube colors calibrated via 4-corner 8-color swatches. **3× denser than QR** — compresses a 24.9 KB HTML page into a compact `168×168` (`696×696 px`) code.
- **`mono` (Print & Photocopy Safe — 1 bit/module):** Sleek connected rounded B&W lattice engineered to survive thermal/laser ink bleed (`MinFilter(3)`), strict 1-bit photocopying, and up to 45% page destruction (`armored` ECC).

---

## Quick Start

```bash
pip install -r requirements.txt      # numpy, Pillow, scipy (optional: ffmpeg for video)
python sigil_code.py selftest
python sigil_code.py encode photo.jpg out_dir --mode chroma4 --ecc balanced
python sigil_code.py encode note.txt out_mono --mode mono --ecc strong
python sigil_code.py decode out_dir/codebook.pdf -o recovered.jpg
python sigil_code.py info out_dir/page_0000.png
python sigil_code.py serve 8010      # Web UI + Phone Camera Scanner at http://127.0.0.1:8010
python -m unittest discover -s tests -v
python benchmarks/benchmark_glyph.py
```

---

## Architecture Overview

```mermaid
flowchart LR
  A[Any File / Text] --> B[Smart Media Compress: AVIF / MP4]
  B --> C[Varint Container + CRC-32]
  C --> D[Raw / Deflate / Raw-LZMA2]
  D --> E["GF(2^8) Systematic RS (20-100%)"]
  E --> F[Coprime Page Interleave]
  F --> G[1/2/3 b/mod + Position Whiten]
  H[64-bit B&W CRC-24 Header] --> G
  G --> I[SIGIL 4.0 PNG + A4 PDF]
  I --> J[Camera / Print / Scan]
  J --> K[Bullseye + Local Illum + Homography]
  K --> L[Swatches Calibrate + Dead-Zone Erasure]
  L --> M[BM+Forney Soft RS -> Exact File]
```

Full normative spec: [`docs/FORMAT.md`](docs/FORMAT.md).  
End-user guide: [`docs/GUIDE.md`](docs/GUIDE.md).  
Measured numbers: [`benchmarks/benchmark_results.json`](benchmarks/benchmark_results.json).

---

## License

Released under the [MIT License](LICENSE). Created by Faizan (FAIZAN DEV).
