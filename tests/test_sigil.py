#!/usr/bin/env python3
"""Public test suite for SIGIL 4.0. Run: python -m unittest discover -s tests -v"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sigil_code as sc
import sigil_symbols as ss


def _perspective_warp(im: Image.Image) -> Image.Image:
    w, h = im.size
    src = np.array([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float64)
    dst = np.array([
        [w * 0.08, h * 0.04],
        [w * 0.90, h * 0.11],
        [w * 0.96, h * 0.94],
        [w * 0.03, h * 0.88],
    ], dtype=np.float64)
    A, b = [], []
    for (sx, sy), (dx, dy) in zip(src, dst):
        A.append([dx, dy, 1, 0, 0, 0, -sx * dx, -sx * dy])
        b.append(sx)
        A.append([0, 0, 0, dx, dy, 1, -sy * dx, -sy * dy])
        b.append(sy)
    coeffs = np.linalg.solve(np.array(A), np.array(b))
    return im.transform(
        (w, h),
        Image.Transform.PERSPECTIVE,
        coeffs.tolist(),
        resample=Image.Resampling.BILINEAR,
        fillcolor=(245, 245, 245),
    )


class SigilV4Tests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="sigil4_test_"))

    def _encode(self, data: bytes, name: str = "blob.bin", **kwargs):
        src = self.d / name
        src.write_bytes(data)
        return sc.encode_file(src, self.d / ("out_" + name + "_" + str(kwargs.get("mode", "def"))), **kwargs)

    def test_compact_binary_roundtrip_all_modes(self):
        data = os.urandom(2000)
        for mode, bmod, max_px in (("chroma4", 2, 750), ("chroma8", 3, 850), ("mono", 1, 1000)):
            paths, man = self._encode(data, mode=mode, ecc="balanced")
            name, out, stats = sc.decode_inputs(paths)
            self.assertEqual(out, data)
            self.assertEqual(name, "blob.bin")
            self.assertEqual(man["format"], "SIGIL-4.0")
            self.assertEqual(man["bits_per_module"], bmod)
            self.assertTrue(man["mobile_ready"])
            self.assertLessEqual(int(man["first_px"].split("x")[0]), max_px)
            self.assertEqual(stats["mode"], mode)
            self.assertEqual(stats["blocks_clean"], stats["blocks_total"])

    def test_short_text_compactness_and_a4_pdf(self):
        short_url = "https://sigil.dev/hello-world"
        p_short = self.d / "url.txt"
        p_short.write_text(short_url, encoding="utf-8")
        paths_s, man_s = sc.encode_file(p_short, self.d / "out_short", mode="chroma4")
        self.assertLessEqual(int(man_s["first_grid"].split("x")[0]), 28)
        self.assertLessEqual(int(man_s["first_px"].split("x")[0]), 420)
        _, out_s, _ = sc.decode_inputs(paths_s)
        self.assertEqual(out_s.decode("utf-8"), short_url)

        text = "SIGIL 4.0 compact public test\n" * 100
        src = self.d / "note.txt"
        src.write_bytes(text.encode("utf-8"))
        _, man = sc.encode_file(src, self.d / "out_note")
        pdf = self.d / "out_note" / "codebook.pdf"
        self.assertIn(b"/MediaBox [0 0 595.276 841.890]", pdf.read_bytes())
        name, out, stats = sc.decode_inputs([pdf])
        self.assertEqual(out, text.encode("utf-8"))
        self.assertEqual(stats["data_type"], "text")
        self.assertEqual(stats["total_bits"], len(text.encode("utf-8")) * 8)

        info = sc.inspect_page(Image.open(self.d / "out_note" / "page_0000.png"))
        self.assertEqual(info["format"], "SIGIL-4.0")
        self.assertEqual(info["header_version"], 4)
        self.assertEqual(info["data_type"], "text")
        self.assertEqual(info["read_direction"], "serpentine-row-major")

    def test_camera_blur_rotation_and_perspective(self):
        data = os.urandom(1400)
        for mode in ("chroma4", "chroma8", "mono"):
            paths, _ = self._encode(data, f"cam_{mode}.bin", mode=mode)
            im = Image.open(paths[0]).convert("RGB")
            # 137-deg rotation + 0.65x downscale + Gaussian blur + JPEG 75
            tw = int(im.width * 0.65)
            rot_im = (
                im.resize((tw, int(im.height * tw / im.width)), Image.Resampling.BILINEAR)
                .rotate(137.0, expand=True, resample=Image.Resampling.BILINEAR, fillcolor="white")
                .filter(ImageFilter.GaussianBlur(0.4))
            )
            fp_rot = self.d / f"cam_rot_{mode}.jpg"
            rot_im.save(fp_rot, "JPEG", quality=75)
            _, out_rot, _ = sc.decode_inputs([fp_rot])
            self.assertEqual(out_rot, data)

            # Perspective keystone warp + blur + JPEG 78
            fp_p = self.d / f"cam_persp_{mode}.jpg"
            _perspective_warp(im).filter(ImageFilter.GaussianBlur(0.4)).save(fp_p, "JPEG", quality=78)
            _, out_p, _ = sc.decode_inputs([fp_p])
            self.assertEqual(out_p, data)

    def test_uneven_lighting_and_warm_wb(self):
        data = os.urandom(1400)
        for mode in ("chroma4", "chroma8"):
            paths, _ = self._encode(data, f"wb_{mode}.bin", mode=mode)
            arr = np.asarray(Image.open(paths[0]).convert("RGB"), dtype=np.float32)
            h, w = arr.shape[:2]
            yy, xx = np.mgrid[0:h, 0:w]
            grad = 0.55 + 0.45 * ((xx / w + yy / h) * 0.5)
            wb = np.array([1.05, 0.96, 0.82], dtype=np.float32)
            shifted = np.clip(arr * grad[:, :, None] * wb[None, None, :], 0, 255).astype(np.uint8)
            fp = self.d / f"shadow_{mode}.jpg"
            Image.fromarray(shifted).save(fp, "JPEG", quality=85)
            _, out, _ = sc.decode_inputs([fp])
            self.assertEqual(out, data)

    def test_thermal_photocopy_bleed_mono(self):
        data = os.urandom(1500)
        paths, _ = self._encode(data, "thermal.bin", mode="mono", ecc="balanced")
        im = (
            Image.open(paths[0])
            .convert("L")
            .filter(ImageFilter.MinFilter(3))
            .rotate(7.0, expand=True, resample=Image.Resampling.BILINEAR, fillcolor=255)
            .point(lambda p: 0 if p < 140 else 255)
            .convert("RGB")
        )
        fp = self.d / "thermal.png"
        im.save(fp)
        _, out, _ = sc.decode_inputs([fp])
        self.assertEqual(out, data)

    def test_band_and_corner_damage_and_3corner_fallback(self):
        data = os.urandom(1600)
        for mode in ("chroma4", "mono"):
            paths, man = self._encode(data, f"dmg_{mode}.bin", mode=mode, ecc="balanced")
            arr = np.asarray(Image.open(paths[0]).convert("RGB")).copy()
            h, w = arr.shape[:2]
            # Erase an interior horizontal band (~8% of height)
            band_arr = arr.copy()
            band_arr[int(h * 0.46):int(h * 0.54), :] = 255
            fp_band = self.d / f"band_{mode}.png"
            Image.fromarray(band_arr).save(fp_band)
            _, out_band, _ = sc.decode_inputs([fp_band])
            self.assertEqual(out_band, data)

            # Destroy TR corner + adjacent header (~14% area)
            corn_arr = arr.copy()
            corn_arr[:int(h * 0.38), int(w * 0.62):] = 255
            fp_corn = self.d / f"corn_{mode}.png"
            Image.fromarray(corn_arr).save(fp_corn)
            _, out_corn, _ = sc.decode_inputs([fp_corn])
            self.assertEqual(out_corn, data)

        # Tiny N<44 code with 1 corner destroyed (3-corner parallelogram fallback)
        tiny = b"SIGIL-4-PARALLELOGRAM"
        paths_t, _ = self._encode(tiny, "tiny.txt", mode="chroma4", ecc="balanced")
        t_arr = np.asarray(Image.open(paths_t[0]).convert("RGB")).copy()
        th, tw = t_arr.shape[:2]
        t_arr[:int(th * 0.28), int(tw * 0.72):] = 255
        fp_t = self.d / "tiny_corner.png"
        Image.fromarray(t_arr).save(fp_t)
        _, out_t, _ = sc.decode_inputs([fp_t])
        self.assertEqual(out_t, tiny)

    def test_right_43_percent_destroyed_armored(self):
        data = os.urandom(1800)
        for mode in ("chroma4", "mono"):
            paths, _ = self._encode(data, f"arm_{mode}.bin", mode=mode, ecc="armored")
            arr = np.asarray(Image.open(paths[0]).convert("RGB")).copy()
            arr[:, int(arr.shape[1] * 0.57):] = 255
            fp = self.d / f"erased43_{mode}.png"
            Image.fromarray(arr).save(fp)
            _, out, stats = sc.decode_inputs([fp])
            self.assertEqual(out, data)
            self.assertLess(stats["blocks_clean"], stats["blocks_total"])

    def test_rs_errors_and_erasures_mathematical_bound(self):
        rng = random.Random(12345)
        for k, r in ((24, 10), (60, 22), (100, 100)):
            n = k + r
            for _ in range(40):
                msg = rng.randbytes(k)
                cw = sc.rs_encode_block(msg, r)
                e = rng.randint(0, r)
                t = rng.randint(0, (r - e) // 2)
                pos = list(range(n))
                rng.shuffle(pos)
                er_pos = pos[:e]
                err_pos = pos[e:e + t]
                bad = bytearray(cw)
                for p in er_pos:
                    bad[p] ^= rng.randint(0, 255)
                for p in err_pos:
                    bad[p] ^= rng.randint(1, 255)
                dec = sc._rs_decode_core(list(bad), r, er_pos)
                self.assertEqual(dec[:k], msg)

    def test_grid_geometry_no_collisions(self):
        for N in range(ss.MIN_N, 122, 2):
            for mode in (ss.MODE_MONO, ss.MODE_CHROMA4, ss.MODE_CHROMA8):
                hrc, drc = ss.page_order(N, mode)
                hset = set(map(tuple, hrc))
                dset = set(map(tuple, drc))
                self.assertEqual(len(hset), len(hrc))
                self.assertEqual(len(dset), len(drc))
                self.assertTrue(hset.isdisjoint(dset))
                sw = {(r, c) for g in ss.swatch_positions(N, mode) for r, c, _ in g}
                self.assertTrue(hset.isdisjoint(sw))
                self.assertTrue(dset.isdisjoint(sw))

    def test_refuses_corrupted_unrecoverable(self):
        data = os.urandom(1200)
        paths, _ = self._encode(data, "fail.bin", mode="chroma4", ecc="compact")
        arr = np.asarray(Image.open(paths[0]).convert("RGB")).copy()
        # Erase 70% of the code (far beyond 20% parity)
        arr[:, int(arr.shape[1] * 0.30):] = 255
        fp = self.d / "doomed.png"
        Image.fromarray(arr).save(fp)
        with self.assertRaises(ValueError):
            sc.decode_inputs([fp])

    def test_web_ui_http_roundtrip(self):
        import json
        import socket
        import threading
        import time
        import urllib.request

        # Pick an ephemeral localhost port and launch serve() in a daemon thread
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()

        t = threading.Thread(target=sc.serve, args=(port, self.d / "web_root"), daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(30):
            try:
                html = urllib.request.urlopen(base + "/", timeout=1).read().decode("utf-8")
                if "SIGIL" in html:
                    break
            except Exception:
                time.sleep(0.1)

        payload = b'{"sigil":4,"compact":true,"ok":1}'
        req = urllib.request.Request(
            base + "/encode_stream?name=api.json&mode=chroma4&ecc=balanced",
            data=payload,
            method="POST",
        )
        jid = json.loads(urllib.request.urlopen(req).read())["job_id"]
        enc_res = None
        for _ in range(50):
            j = json.loads(urllib.request.urlopen(f"{base}/job/{jid}").read())
            if j["status"] == "done":
                enc_res = j
                break
            time.sleep(0.05)
        self.assertIsNotNone(enc_res)
        self.assertEqual(enc_res["manifest"]["format"], "SIGIL-4.0")

        png_bytes = urllib.request.urlopen(base + enc_res["pageUrls"][0]).read()
        sid = json.loads(urllib.request.urlopen(urllib.request.Request(base + "/decode_start", data=b"", method="POST")).read())["sid"]
        urllib.request.urlopen(urllib.request.Request(f"{base}/decode_add?sid={sid}&name=page_0000.png", data=png_bytes, method="POST")).read()
        djid = json.loads(urllib.request.urlopen(urllib.request.Request(f"{base}/decode_run?sid={sid}", data=b"", method="POST")).read())["job_id"]
        dec_res = None
        for _ in range(50):
            j = json.loads(urllib.request.urlopen(f"{base}/job/{djid}").read())
            if j["status"] == "done":
                dec_res = j
                break
            time.sleep(0.05)
        self.assertIsNotNone(dec_res)
        got = urllib.request.urlopen(base + dec_res["file"]).read()
        self.assertEqual(got, payload)


if __name__ == "__main__":
    unittest.main()
