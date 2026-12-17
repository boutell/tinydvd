#!/usr/bin/env python3
"""Tests for automatic WebVTT subtitle generation, storage, and metadata handling."""

from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave
import zipfile
import importlib.util

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(ROOT_DIR, "scripts")
FIXTURE_TDVD = os.path.join(ROOT_DIR, "tests", "fixtures", "TestDisc.tdvd")

if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import tinydvd_archive  # noqa: E402
import tinydvd_metadata  # noqa: E402
import tinydvd_subtitles  # noqa: E402


class TestAutoSubtitles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="tdvd_sub_test_")
        self.cfg_dir = os.path.join(self.tmpdir, "config")
        os.makedirs(self.cfg_dir, exist_ok=True)
        self._orig_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = os.path.join(self.tmpdir, "xdg")
        self._orig_config_dir = tinydvd_subtitles.config_dir
        tinydvd_subtitles.config_dir = lambda: self.cfg_dir

    def tearDown(self) -> None:
        tinydvd_subtitles.config_dir = self._orig_config_dir
        if self._orig_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._orig_xdg
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_vtt_formatting_and_escaping(self) -> None:
        self.assertEqual(tinydvd_subtitles.format_vtt_timestamp(0.0), "00:00:00.000")
        self.assertEqual(tinydvd_subtitles.format_vtt_timestamp(3661.25), "01:01:01.250")
        vtt = tinydvd_subtitles.segments_to_vtt([
            (1.0, 2.5, "  Hello --> world  \n  line 2 "),
            (3.0, 3.5, "   "),
            (5.0, 4.0, "Clamped end"),
            (10.0, 35.0, "Too long without next"),
            (25.0, 45.0, "Overlaps next"),
            (28.0, 30.0, "Next cue"),
        ]).decode("utf-8")
        self.assertTrue(vtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.000 --> 00:00:02.500\nHello --\u200b> world\nline 2\n", vtt)
        self.assertIn("00:00:05.000 --> 00:00:05.100\nClamped end\n", vtt)
        self.assertIn("00:00:10.000 --> 00:00:20.000\nToo long without next\n", vtt)
        self.assertIn("00:00:25.000 --> 00:00:28.000\nOverlaps next\n", vtt)
        self.assertNotIn("00:00:03.000", vtt)

    def test_preferences_roundtrip_and_invalid_values(self) -> None:
        self.assertEqual(
            tinydvd_subtitles.load_preferences(),
            {"mode": "source", "model": "medium"},
        )
        saved = tinydvd_subtitles.save_preferences(mode="english", model="large-v3")
        self.assertEqual(saved, {"mode": "english", "model": "large-v3"})
        self.assertEqual(
            tinydvd_subtitles.load_preferences(),
            {"mode": "english", "model": "large-v3"},
        )
        # Preserve valid values when passed unsupported ones
        tinydvd_subtitles.save_preferences(mode="bogus", model="tiny")
        self.assertEqual(
            tinydvd_subtitles.load_preferences(),
            {"mode": "english", "model": "large-v3"},
        )

    def test_unavailable_error_message(self) -> None:
        orig_avail = tinydvd_subtitles.is_available
        try:
            tinydvd_subtitles.is_available = lambda: False
            pkg = os.path.join(self.tmpdir, "TestDisc.tdvd")
            shutil.copy2(FIXTURE_TDVD, pkg)
            with self.assertRaises(RuntimeError) as ctx:
                tinydvd_subtitles.generate_subtitles(pkg, mode="english", model_name="medium")
            self.assertIn("--with-subtitles", str(ctx.exception))
        finally:
            tinydvd_subtitles.is_available = orig_avail

    def test_archive_generate_replace_and_add_tracks(self) -> None:
        pkg = os.path.join(self.tmpdir, "TestDisc.tdvd")
        shutil.copy2(FIXTURE_TDVD, pkg)

        orig_bytes = {}
        with zipfile.ZipFile(pkg, "r") as zf:
            for name in ("VIDEO_TS.IFO", "VTS_01_0.IFO", "VTS_01_1.MVOB", "VTS_01_VIDEO.MP4", "VTS_01_AUDIO_1.MP4"):
                # Match case-insensitively across fixture names
                matched = next((m for m in zf.namelist() if m.lower() == name.lower()), None)
                self.assertIsNotNone(matched, f"Expected fixture member {name}")
                orig_bytes[matched] = zf.read(matched)

        def mock_en(wav_path: str, task: str, base: str):
            self.assertEqual(task, "translate")
            self.assertEqual(base, "VTS_01")
            self.assertTrue(os.path.getsize(wav_path) > 44)
            return [(1.0, 3.0, "First English subtitle")], "ja"

        rec1 = tinydvd_subtitles.generate_subtitles(
            pkg,
            mode="english",
            model_name="medium",
            transcribe_fn=mock_en,
        )
        self.assertEqual(rec1["id"], "auto_en")
        self.assertEqual(rec1["language"], "en")
        self.assertEqual(rec1["source_language"], "ja")
        self.assertEqual(rec1["files"], {"VTS_01": "VTS_01_SUB_auto_en.vtt"})
        self.assertEqual(
            tinydvd_subtitles.load_preferences(),
            {"mode": "english", "model": "medium"},
        )

        # Verify ZIP_STORED and untouched existing DVD/video/audio members
        with zipfile.ZipFile(pkg, "r") as zf:
            info = zf.getinfo("VTS_01_SUB_auto_en.vtt")
            self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            vtt_text = zf.read("VTS_01_SUB_auto_en.vtt").decode("utf-8")
            self.assertIn("First English subtitle", vtt_text)
            for name, raw in orig_bytes.items():
                self.assertEqual(zf.read(name), raw, f"{name} was modified")

        # Re-run English -> replaces auto_en in place, no duplicate records
        rec1b = tinydvd_subtitles.generate_subtitles(
            pkg,
            mode="english",
            model_name="small",
            transcribe_fn=lambda _w, _t, _b: ([(2.0, 4.0, "Replaced English subtitle")], "ja"),
        )
        self.assertEqual(rec1b["id"], "auto_en")
        self.assertEqual(rec1b["model"], "small")
        meta = tinydvd_archive.read_metadata(pkg)
        self.assertEqual(len(meta.get("auto_subtitles", [])), 1)
        with zipfile.ZipFile(pkg, "r") as zf:
            vtt_text = zf.read("VTS_01_SUB_auto_en.vtt").decode("utf-8")
            self.assertIn("Replaced English subtitle", vtt_text)
            self.assertNotIn("First English subtitle", vtt_text)

        # Add a second track (source mode, Japanese) -> both tracks kept
        rec2 = tinydvd_subtitles.generate_subtitles(
            pkg,
            mode="source",
            model_name="large-v2",
            transcribe_fn=lambda _w, _t, _b: ([(1.5, 3.5, "日本語字幕")], "ja"),
        )
        self.assertEqual(rec2["id"], "auto_ja")
        meta = tinydvd_archive.read_metadata(pkg)
        self.assertEqual([x["id"] for x in meta["auto_subtitles"]], ["auto_en", "auto_ja"])

        # Regenerating with replace_id removes the old track file even if detected lang differs
        rec3 = tinydvd_subtitles.generate_subtitles(
            pkg,
            mode="source",
            model_name="large-v3",
            replace_id="auto_ja",
            transcribe_fn=lambda _w, _t, _b: ([(1.5, 3.5, "Sous-titre")], "fr"),
        )
        self.assertEqual(rec3["id"], "auto_fr")
        meta = tinydvd_archive.read_metadata(pkg)
        self.assertEqual([x["id"] for x in meta["auto_subtitles"]], ["auto_en", "auto_fr"])
        with zipfile.ZipFile(pkg, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("VTS_01_SUB_auto_en.vtt", names)
            self.assertIn("VTS_01_SUB_auto_fr.vtt", names)
            self.assertNotIn("VTS_01_SUB_auto_ja.vtt", names)

    def test_unpacked_dir_and_metadata_enrich_preserves_auto_subtitles(self) -> None:
        unpacked = os.path.join(self.tmpdir, "TestDisc")
        os.makedirs(unpacked, exist_ok=True)
        with zipfile.ZipFile(FIXTURE_TDVD, "r") as zf:
            for member in zf.namelist():
                out = os.path.join(unpacked, member)
                with open(out, "wb") as f:
                    f.write(zf.read(member))

        tinydvd_subtitles.generate_subtitles(
            unpacked,
            mode="source",
            model_name="small",
            transcribe_fn=lambda _w, _t, _b: ([(0.5, 2.0, "Directory cue")], "en"),
        )
        self.assertTrue(os.path.isfile(os.path.join(unpacked, "VTS_01_SUB_auto_en.vtt")))

        # Replace auto_en with auto_fr via replace_id in unpacked directory
        tinydvd_subtitles.generate_subtitles(
            unpacked,
            mode="source",
            model_name="medium",
            replace_id="auto_en",
            transcribe_fn=lambda _w, _t, _b: ([(0.5, 2.0, "Repertoire")], "fr"),
        )
        self.assertFalse(os.path.exists(os.path.join(unpacked, "VTS_01_SUB_auto_en.vtt")))
        self.assertTrue(os.path.isfile(os.path.join(unpacked, "VTS_01_SUB_auto_fr.vtt")))

        # enrich_movie must preserve auto_subtitles when rebuilding metadata
        orig_lookup = tinydvd_metadata.lookup_metadata
        try:
            tinydvd_metadata.lookup_metadata = lambda *a, **kw: None
            enriched = tinydvd_metadata.enrich_movie(unpacked, write=False)
        finally:
            tinydvd_metadata.lookup_metadata = orig_lookup
        self.assertIsNotNone(enriched)
        assert enriched is not None
        self.assertEqual([x["id"] for x in enriched.get("auto_subtitles", [])], ["auto_fr"])

    def test_detect_disc_subtitles_fixture(self) -> None:
        subs = tinydvd_subtitles.detect_disc_subtitles(FIXTURE_TDVD)
        self.assertTrue(
            any(s["type"] == "dvd" and s["language"] == "en" and s["language_name"] == "English" for s in subs),
            subs,
        )
        self.assertTrue(any(s["type"] == "line21" for s in subs), subs)
        summary = tinydvd_subtitles.format_disc_subtitle_summary(subs)
        self.assertIn("English (en)", summary)
        self.assertIn("Closed Captions (Line 21)", summary)
        self.assertEqual(tinydvd_subtitles.format_disc_subtitle_summary([]), "None detected on main program")

    def test_detect_disc_subtitles_picks_longest_program(self) -> None:
        def make_ifo(hms: tuple[int, int, int], streams: list[tuple[bytes, int, bool]], line21: bool) -> bytes:
            def bcd(v: int) -> int:
                return ((v // 10) << 4) | (v % 10)

            buf = bytearray(4096)
            base = 2048
            struct.pack_into(">I", buf, 0xCC, 1)  # VTS_PGCIT at sector 1
            struct.pack_into(">H", buf, 0x200, 0x0080 if line21 else 0x0000)
            struct.pack_into(">H", buf, 0x254, len(streams))
            struct.pack_into(">H", buf, base, 1)  # num_pgcs
            struct.pack_into(">I", buf, base + 12, 16)  # pgc_off = base + 16
            pgc_off = base + 16
            h, m, s = hms
            buf[pgc_off + 4] = bcd(h)
            buf[pgc_off + 5] = bcd(m)
            buf[pgc_off + 6] = bcd(s)
            for idx, (lang_b, ext, avail) in enumerate(streams):
                buf[0x256 + idx * 6 + 2:0x256 + idx * 6 + 4] = lang_b
                buf[0x256 + idx * 6 + 5] = ext
                struct.pack_into(">I", buf, pgc_off + 0x1C + idx * 4, 0x80000000 if avail else 0)
            return bytes(buf)

        pkg_dir = os.path.join(self.tmpdir, "MultiVTS")
        os.makedirs(pkg_dir, exist_ok=True)
        # VTS_01: short 30s bumper in Japanese
        with open(os.path.join(pkg_dir, "VTS_01_0.IFO"), "wb") as f:
            f.write(make_ifo((0, 0, 30), [(b"ja", 0, True)], True))
        # VTS_02: 1h30m main program with EN normal, FR forced, DE unavailable slot
        with open(os.path.join(pkg_dir, "VTS_02_0.IFO"), "wb") as f:
            f.write(make_ifo((1, 30, 0), [(b"en", 0, True), (b"fr", 9, True), (b"de", 0, False)], False))

        subs = tinydvd_subtitles.detect_disc_subtitles(pkg_dir)
        self.assertEqual(
            subs,
            [
                {"type": "dvd", "track": 1, "language": "en", "language_name": "English", "kind": ""},
                {"type": "dvd", "track": 2, "language": "fr", "language_name": "French", "kind": "Forced"},
            ],
        )
        self.assertEqual(
            tinydvd_subtitles.format_disc_subtitle_summary(subs),
            "English (en), French (fr) [Forced]",
        )

    def test_load_wav_float32(self) -> None:
        if importlib.util.find_spec("numpy") is None:
            self.skipTest("numpy not installed in this Python interpreter")
        import numpy as np

        wav_ok = os.path.join(self.tmpdir, "ok.wav")
        samples = struct.pack("<hhh", 0, 16384, -32768)
        with wave.open(wav_ok, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(samples)
        arr = tinydvd_subtitles._load_wav_float32(wav_ok)
        self.assertEqual(arr.dtype, np.float32)
        self.assertTrue(np.allclose(arr, np.array([0.0, 0.5, -1.0], dtype=np.float32)))

        wav_empty = os.path.join(self.tmpdir, "empty.wav")
        with wave.open(wav_empty, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"")
        arr_empty = tinydvd_subtitles._load_wav_float32(wav_empty)
        self.assertEqual(arr_empty.dtype, np.float32)
        self.assertEqual(arr_empty.size, 0)

        wav_stereo = os.path.join(self.tmpdir, "stereo.wav")
        with wave.open(wav_stereo, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00\x00\x00")
        with self.assertRaises(RuntimeError):
            tinydvd_subtitles._load_wav_float32(wav_stereo)

    def test_hf_token_storage_and_env(self) -> None:
        orig_tok = os.environ.pop("HF_TOKEN", None)
        orig_hub_tok = os.environ.pop("HUGGING_FACE_HUB_TOKEN", None)
        orig_home = os.environ.get("HF_HOME")
        orig_cache = os.environ.get("HF_HUB_CACHE")
        orig_xet = os.environ.get("HF_XET_CACHE")
        try:
            self.assertFalse(tinydvd_subtitles.has_hf_token())
            self.assertEqual(tinydvd_subtitles.load_hf_token(), "")

            tinydvd_subtitles.save_hf_token("  hf_test_secret_123  ")
            self.assertTrue(tinydvd_subtitles.has_hf_token())
            self.assertEqual(tinydvd_subtitles.load_hf_token(), "hf_test_secret_123")
            mode = os.stat(tinydvd_subtitles.settings_path()).st_mode & 0o777
            self.assertEqual(mode, 0o600)

            cache_dir = os.path.join(self.tmpdir, "hf_models")
            writable = os.path.join(self.tmpdir, "hf_writable")
            tinydvd_subtitles._prepare_hf_env(cache_dir, writable_home_dir=writable)
            self.assertEqual(os.environ.get("HF_HOME"), os.path.join(writable, ".hf_home"))
            self.assertEqual(os.environ.get("HF_HUB_CACHE"), cache_dir)
            self.assertEqual(os.environ.get("HF_XET_CACHE"), os.path.join(writable, ".hf_home", "xet"))
            self.assertTrue(os.path.isdir(os.environ["HF_XET_CACHE"]))
            self.assertEqual(os.environ.get("HF_TOKEN"), "hf_test_secret_123")
            self.assertEqual(os.environ.get("HUGGING_FACE_HUB_TOKEN"), "hf_test_secret_123")

            os.environ.pop("HF_TOKEN", None)
            os.environ.pop("HUGGING_FACE_HUB_TOKEN", None)
            tinydvd_subtitles.save_hf_token("")
            self.assertNotIn("hf_token", tinydvd_subtitles._load_settings())
            self.assertFalse(tinydvd_subtitles.has_hf_token())
        finally:
            for k, v in (
                ("HF_TOKEN", orig_tok),
                ("HUGGING_FACE_HUB_TOKEN", orig_hub_tok),
                ("HF_HOME", orig_home),
                ("HF_HUB_CACHE", orig_cache),
                ("HF_XET_CACHE", orig_xet),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
