# SIGIL 4.0 User Guide

**SIGIL 4.0** packs text, URLs, JSON, HTML, compressed photos, and short
video+audio into **one compact, scannable code** that is faster, denser, and far
more damage-tolerant than standard QR codes.

---

## 1. Choosing Optical Mode & ECC Strength

### Optical Modes (`--mode`)
- **`chroma4` (Default · 2× QR Density):** Best all-around mode for screens, PDFs,
  mobile sharing, and color printers. Encodes 2 bits per module with 4-corner
  on-code color calibration.
- **`chroma8` (Ultra · 3× QR Density):** Best for fitting maximum data (HTML pages,
  documents, larger images/videos) into the smallest possible module grid.
- **`mono` (B&W Print & Thermal Safe · 1 bit/module):** Use whenever printing on
  black-and-white laser printers, 203-DPI thermal receipt printers, or photocopying.

### ECC Protection (`--ecc`)
- **`compact` (20%):** Tightest grid size; repairs up to ~16.7% erasure or 8.3% random errors.
- **`balanced` (35% · Default):** Optimal balance of compact footprint and strong protection (up to ~26% erasure).
- **`strong` (60%):** Survives heavy corner/band damage (~37.5% erasure).
- **`armored` (100%):** Survives **nearly half the code destroyed** (~50% erasure).

*(If unused space remains inside the selected grid `N`, SIGIL 4.0 automatically
upgrades your ECC tier for free without making the image larger.)*

---

## 2. CLI Commands

```bash
# Encode with defaults (chroma4, balanced 35% ECC)
python sigil_code.py encode banner.jpg out_dir

# B&W print-safe with strong ECC
python sigil_code.py encode secret.txt out_bw --mode mono --ecc strong

# Ultra-dense 8-color for large HTML / media
python sigil_code.py encode page.html out_c8 --mode chroma8 --ecc compact

# Decode any PNG / JPG camera photo / PDF / ZIP (mode auto-detected)
python sigil_code.py decode out_dir/codebook.pdf -o recovered.jpg

# Inspect header metadata without full decode
python sigil_code.py info out_dir/page_0000.png

# Launch Web UI & mobile camera scanner
python sigil_code.py serve 8010
```

---

## 3. Web Studio & Phone Camera Tips

1. Run `python sigil_code.py serve 8010` (or double-click `start.bat` on Windows).
2. Open `http://127.0.0.1:8010` on PC or the **LAN URL** on your phone (same Wi-Fi).
3. **Printing:** Print `codebook.pdf` at **100% scale** (disable "fit to page").
4. **Camera Scan:** Keep the 4 corner circular bullseyes inside the frame; slight
   tilt, arbitrary rotation, warm lighting, and shadows are corrected automatically.
5. **Strict Integrity:** SIGIL 4.0 never guesses corrupted files—if damage exceeds
   the ECC ceiling, the decoder raises an error instead of returning broken bytes.
