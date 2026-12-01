# SIGIL-ORBIT — Research, Thermal Symbology & Verified Results

**Created by Faizan (FAIZAN DEV).**

**Code:** [`sigil_code.py`](sigil_code.py) · **Stack:** Python (`numpy`, `Pillow`, `scipy`, optional `ffmpeg`)

## 1. Design Evolution: From Dense Micro-Runes to 203-DPI Thermal Crests

1. **QR v40 / SIGIL-1 / SIGIL-3**: Tiny pixel modules look like standard QR grids.
2. **SIGIL-HEX (24-bit `26×26 px` Hex-Runes)** & **Early 64-bit Orbit Dials (`52×52 px`, outer anchors)**:
   - Outer anchors created large empty white border corridors (`21%` wasted space around the perimeter).
   - Tightly packed 5-ring strokes (`2 px` radial gap) welded together when shrunk to narrow `576–640 px` 203-DPI thermal receipt width with ink spread (`MinFilter(3)`).

## 2. Thermal-Grade Breakthrough (`4 + 8 + 16 + 4` Decoupled `32-Bit` Crests)

Testing simulated 203-DPI thermal printer output (`640 px` downscale + `MinFilter(3)` black ink dilation + strict 1-bit `0`/`255` quantization + `18°` rotation + `GaussianBlur(0.5)` + JPEG q=75) showed:
- Removing the center hub collision and spacing four strictly decoupled radial rings leaves `>= 3 px` inner valleys and `~7 px` (`0.15 S`) whitespace between adjacent cells:
  - `0..3`: 4 inner quadrant orbs (`90°`, `r = 0.13 S`)
  - `4..11`: 8 floating octagon chords (`r = 0.255 S`)
  - `12..27`: 16 outer dial rays (`22.5°`, `r = 0.320..0.425 S`)
  - `28..31`: 4 corner orbs (`±0.37 S`)
- Replacing fixed global weights with **local per-patch normalization** (`_normalize_patches_ink`), **adaptive uniform-filter corner anchor search**, **pure 1-bit `#000000`/`#FFFFFF` PNG output** (zero thermal halftone dithering), and a **bimodal minimum-density valley detector (`_otsu_1d_float`)** dropped thermal bleed bit error on `27×27 -> 640 px` to **`0.000%` across all 4 radial layers**.
- Moving all 4 Circular Bullseyes flush into `2×2` corner cutouts (`ANCHOR_TL_R = 0.88`, `ANCHOR_OUT_R = 0.80`, `QUIET_U = 0.50`) removed all empty perimeter corridors while retaining `~8–9 px` white anchor moats.

## 3. Verified Results (All Observed After Final Code Edits to `sigil_code.py`)

| Check | Observed Result |
|---|---|
| `selftest`: `2,000 B` random (`balanced`, `25%` RS) | `27×27` 1-bit B&W Crests (`1288×1288 px`), decoded in `0.278s` |
| `selftest`: Photo compress (`398,220 B` PNG) | Compressed → `1,529 B` AVIF → `24×24` (`1150×1150 px`), PDF decoded |
| `selftest`: **203-DPI Thermal Print Bleed (`640 px` + `MinFilter(3)` + 1-bit) + `18°` Cam Blur + JPEG75** | `82/85` chunks valid → **100% RS recovery** |
| `selftest`: `14 KB` random multi-page (`compact`, `25%` RS) | `11` pages, `pages.zip` decoded in `1.749s` |
| Edge payloads (`0 B`, `1 B`, `50 B`) | `10×5` (`506×276 px`) and `10×6` (`506×322 px`) — exact round-trip PASS |
| HD photo (`1,510,840 B` `1280×720` PNG) & lossless (`24,137 B` PNG, `compact`) | `1.51 MB` → `1,214 B` AVIF (`22×21`, **`1` page**); lossless exact SHA-256 (`91×90`, **`1` page**) PASS |
| Camera stress (`137°` rot + `0.68×` + `GaussianBlur(0.55)` + JPEG q=75) | `64/64` chunks PASS |
| Dark monitor bezel + `42%` diagonal shadow + `18°` + JPEG q=78 | `64/64` chunks PASS |
| Perspective keystone warp + **3/4 corner headers wiped** | `64/64` chunks PASS |
| Real `29.08 MB` 4K 30s video (`29,081,895 B` MP4) | FFmpeg compressed → **`68,035 B` MP4** → **ONLY `7` pages** (`56×56`, `17.48s`), ZIP decoded PASS |
| Multi-page `180 KB` random binary (`max` preset) | `21` pages (`56×56`), encode `5.62s`, shuffled PNGs decode `27.13s`, PDF decode `25.49s` PASS |
| Live HTTP UI E2E (`/encode_stream` + `/decode_*`) | `22×22` (`2` pages) pure white UI encoded & recovered PASS |
