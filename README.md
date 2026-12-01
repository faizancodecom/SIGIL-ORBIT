# SIGIL-ORBIT / SIGIL-GLYPH

**Created by Faizan (FAIZAN DEV).**

> **STATUS: UNDER CONSTRUCTION — EXPERIMENTAL RESEARCH CODE.**
> This is a working prototype, not a finished barcode standard. It is still being
> improved for print and phone-camera reliability. Do not use it as the only copy
> of important data.

SIGIL-ORBIT stores any file — text, JSON, a photo, or a **motion video with its
audio track** — on **one printable black-and-white page** and recovers the exact
original bytes from a digital copy, a scan, a photocopy, or a phone photo.

It is **not** a QR code. The default layer is a custom bold alignment code; an
optional layer is a 16-symbol visual alphabet. The symbol-based identity is kept.

---

## Repository layout

```text
.
├── sigil_code.py              encoder/decoder, Reed-Solomon, FFmpeg, web UI
├── glyph_symbols.py           optional 16-glyph alphabet (4 bits per glyph)
├── start.bat                  Windows launcher (English)
├── requirements.txt           dependencies
├── README.md                  this document (full explanation + diagrams)
├── docs/
│   ├── SIGIL_RESEARCH.md      design history and earlier measurements
│   └── SYMBOL_SPEC.md         glyph dictionary and profile specification
└── benchmarks/
    ├── benchmark_glyph.py     measured benchmark runner
    └── benchmark_results.json last real benchmark output
```

Quick start:

```bash
pip install -r requirements.txt
python sigil_code.py selftest

python sigil_code.py encode video.mp4 out --red 0.35
python sigil_code.py decode out/codebook.pdf -o recovered.mp4
python sigil_code.py serve 8010          # web UI on http://127.0.0.1:8010
python benchmarks/benchmark_glyph.py
```

---

## 1. The whole system in one diagram

```mermaid
flowchart LR
    A[Any file<br/>video + audio] --> B[FFmpeg / AVIF<br/>compression]
    B --> C[Container<br/>name + length + CRC32]
    C --> D[zlib or LZMA<br/>stream framing]
    D --> E[Chunking<br/>14 / 30 / 60 bytes]
    E --> F[Cauchy Reed-Solomon<br/>parity + interleaving]
    F --> G[Physical symbols<br/>header + data]
    G --> H[ONE printable page<br/>4 markers + quiet zone]
    H --> I[Print / camera / scan]
    I --> J[Marker detection + homography]
    J --> K[Symbol recognition + CRC]
    K --> L[RS erasure repair]
    L --> M[Exact original file<br/>SHA-256 verified]
```

Decoding walks the same chain backwards. Every arrow is checked: a failed check
is reported as an erasure and repaired; it is never silently guessed.

---

## 2. How the symbols are actually formed

### 2.1 Default layer: bold 1-bit GRID

One bit becomes one solid square module.

```text
bit = 1   ->   ██████        bit = 0   ->   □□□□□□
               ██████                        □□□□□□   (6 x 6 px, pure black/white)
```

Assembly rules:

| Item | Rule |
|------|------|
| Cell | 6×6 px solid square, no anti-aliasing |
| Word | 32 modules = one 32-bit word = 4 bytes |
| Header | 20 bytes (magic, flags, geometry, page info, file id, CRC-32) = 160 modules, repeated **5×** |
| Markers | four 12×12-module concentric squares at the corners |
| Moat | 4 white modules between each marker and the data area |
| Margin | 3 modules white quiet zone around the page |
| Grid | N×N modules; N starts at 120 and grows by 4 until the whole stream fits |
| Output | 1-bit PNG, `total_pages = 1` always |

```mermaid
flowchart TB
    subgraph PAGE[one N x N page]
      M1[marker] --- R[moat + header copies + data modules] --- M2[marker]
      R --- M3[marker] --- M4[marker]
    end
```

Header layout (20 bytes):

```text
2s   magic "SO"
B    flags = compression id | chunk id << 2
B    redundancy percent
I    packed geometry: Gx(10b) | Gy(10b) | page_K(12b)
H    page index
H    total pages (always 1)
I    file id (CRC-32 of stream)
I    CRC-32 of the 16 bytes above
```

### 2.2 Optional layer: 16-glyph visual language

Each glyph occupies a 9×9 module lattice:

```text
□ □ □ □ □ □ □ □ □     1-module white quiet border
□ ■ ■ ■ ■ ■ ■ ■ □     7x7 usable drawing area
□ ■ ■ □ □ ■ ■ ■ □     every stroke >= 2 modules
□ ■ ■ □ □ ■ ■ ■ □     distinct silhouette per symbol id
□ ■ ■ □ □ ■ ■ ■ □
□ ■ ■ ■ ■ ■ ■ ■ □
□ ■ ■ ■ ■ ■ ■ ■ □
□ □ □ □ □ □ □ □ □
```

| ID | Name | Bits | ID | Name | Bits |
|----|------|------|----|------|------|
| 0 | FULL | 0000 | 8 | LEFT | 1000 |
| 1 | ORB | 0001 | 9 | TOP | 1001 |
| 2 | UP | 0010 | 10 | CHEVRON_UP | 1010 |
| 3 | DIAMOND | 0011 | 11 | CHEVRON_DN | 1011 |
| 4 | FRAME | 0100 | 12 | QUARTER | 1100 |
| 5 | RING | 0101 | 13 | BAR_H | 1101 |
| 6 | PLUS | 0110 | 14 | BAR_V | 1110 |
| 7 | CROSS | 0111 | 15 | CORNER_L | 1111 |

Recognition is deterministic template matching: each cell is sampled to a 12×12
ink map, centred, and compared by cosine similarity with all 16 prototypes.
`confidence = (best - second) / |best|`. Low margin becomes `uncertain`, no ink
becomes `missing`; both are treated as erasures. See `docs/SYMBOL_SPEC.md`.

---

## 3. How large data is handled

```mermaid
flowchart TB
    S[compressed stream] --> C1[chunk 0<br/>14/30/60 bytes + CRC]
    S --> C2[chunk 1 + CRC]
    S --> C3[chunk N + CRC]
    C1 --> RS1[RS block 1<br/>k source + r parity]
    C2 --> RS2[RS block 2]
    C3 --> RS3[RS block N]
    RS1 --> P[coprime permutation<br/>p = (i * stride) mod N_used<br/>gcd(stride, N_used) = 1]
    RS2 --> P
    RS3 --> P
    P --> FILL[fill page modules left-to-right,<br/>top-to-bottom, skipping corners]
```

Chunk formats:

| Chunk id | Data bytes | CRC | Total bytes | Used when stream is |
|----------|-----------|-----|-------------|---------------------|
| 0 | 14 | CRC-16 | 16 | ≤ 1,200 B |
| 1 | 30 | CRC-16 | 32 | ≤ 12,000 B |
| 2 | 60 | CRC-32 | 64 | larger |

Reed–Solomon blocks are limited to about 140 source chunks each and carry
25–55% parity. The coprime permutation spreads one block across the whole page,
so a scratched corner does not destroy one logical block.

**One page, always.** The encoder grows N until
`capacity(N, redundancy) >= stream_length`; it does not create page 2. Beyond
the hard ceiling it raises a clear error instead of truncating.

---

## 4. How repair works

```mermaid
flowchart TD
    A[read every chunk] --> B{CRC valid?}
    B -- yes --> K[mark OK]
    B -- no --> E[mark ERASION]
    E --> R{enough parity left?}
    R -- yes --> S[GF(2^8) Gaussian elimination<br/>reconstruct erased chunk]
    R -- no --> C[Chase-1 soft rescue<br/>flip ≤10 least-confident bits]
    C --> V{CRC valid now?}
    V -- yes --> K
    V -- no --> F[fail loudly - never guess]
    S --> K
    K --> Z[reassemble stream -> decompress]
    Z --> H{SHA-256 matches manifest?}
    H -- yes --> DONE[return exact file]
    H -- no --> F
```

Steps in detail:

1. **Marker recovery** — multiple global/local thresholds are tried; the best
   set of four markers is chosen by size consistency and corner proximity. A
   missing corner is inferred from the other three with the parallelogram rule.
2. **Geometry** — a homography fitted from the four marker centroids removes
   rotation, tilt, scale and perspective. Grid size is confirmed by header CRC.
3. **Symbol decision** — each cell gets a threshold; several thresholds are
   retried before failure. A chunk is only used when its CRC validates.
4. **Erasure correction** — Cauchy GF(2⁸) Reed–Solomon reconstructs missing
   chunks from source + parity rows using Gaussian elimination.
5. **Soft rescue** — if a block still fails, the least-confident bits are
   flipped one at a time and re-checked against the CRC.
6. **Integrity** — the rebuilt stream is decompressed, the container CRC is
   checked, and the file SHA-256 is compared with the embedded manifest.

---

## 5. Video with audio

FFmpeg keeps the audio stream (`-map 0:a?`) as mono AAC (16 kHz or 8 kHz in the
smallest tiers). The recovered MP4 contains both video and audio streams.
Motion is compressed, not lossless: frame rate, resolution and bitrate are
reduced so the clip fits one page. Duration and A/V sync stay in the container.

Measured example: 12 s / 640×360 + 440 Hz tone, 2,014,270 B source →
24,765 B payload on one 520×520-module page; recovered file decodes to video
64×36 @ 3 fps plus AAC 8 kHz mono, SHA-256 exact.

---

## 6. Developer API

```python
import sigil_code as sc
from PIL import Image

pages, manifest = sc.encode_bytes(data, "video.mp4", "out", profile=None)
result = sc.decode_image(Image.open("out/page_0000.png"))
print(result["name"], result["verified"], result["chunks_ok"], result["chunks_total"])
```

`decode_image` returns a structured dictionary (`name`, `data`, `sha256`,
`verified`, `chunks_ok`, `chunks_total`, `info`) and raises on any checksum
failure. `decode_inputs` accepts PNG/JPG/PDF/ZIP and multiple pages.

---

## 7. Profiles

| Profile | Symbol | Redundancy | Header copies | Use |
|---------|--------|------------|---------------|-----|
| default GRID | 6 px module | 35% | 5 | phone camera, thermal printing |
| COMPACT | 18 px glyph | 25% | 3 | digital sharing |
| STANDARD | 27 px glyph (3.4 mm @203 DPI) | 35% | 5 | ordinary A4 printing |
| HIGH_RELIABILITY | 45 px glyph (5.6 mm @203 DPI) | 55% | 6 | photocopy / imperfect scans |

---

## 8. Benchmarking

`python benchmarks/benchmark_glyph.py` writes
`benchmarks/benchmark_results.json`. It measures recognition accuracy under
blur/photocopy, encode/decode speed and full-file recovery under JPEG,
downscale, ink bloom, occlusion and scratches. No recovery percentage is
claimed without a real test in that file.

---

## 9. Why this is better than a QR code

1. **One page for large files** — a QR code holds a few KB; this stores a
   compressed video *with audio* on a single page and returns the exact file.
2. **Custom symbol identity** — it is a visual symbol language, not a standard
   QR matrix. An optional 16-glyph alphabet makes it human-distinguishable.
3. **True calibration** — four large square markers plus homography recover
   rotation, tilt and perspective; QR has fixed finders and no equivalent
   geometry search.
4. **Repair-first design** — per-chunk CRC, 25–55% Reed–Solomon, coprime
   interleaving and Chase-1 soft rescue. Uncertain symbols become erasures and
   are never guessed.
5. **Print-first** — pure 1-bit output, wide quiet zones, print-safe strokes and
   a 5.6 mm HIGH_RELIABILITY profile for photocopying.
6. **Verified integrity** — SHA-256 against an embedded manifest; ordinary QR
   scanning does not verify the decoded bytes this way.

**Honest caveat:** QR is a universal standard readable by every phone app.
SIGIL-ORBIT is experimental, needs its own decoder, and severe blur or extreme
angles can still defeat it.

---

## 10. Credits

**Created by Faizan (FAIZAN DEV).**

All algorithms, symbol design and recovery architecture in this repository are
the original work of Faizan.

## 11. Current limitations

- Video is compressed; quality is intentionally low to fit one page.
- Very large payloads produce very large single pages; print scale may shrink
  symbols. Use HIGH_RELIABILITY or accept a larger poster.
- There is a hard capacity ceiling; beyond it encoding fails explicitly.
- Camera capture still needs a few pixels per symbol; 12° rotation with strong
  blur is a known current limitation.
