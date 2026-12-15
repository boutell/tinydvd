#!/usr/bin/env python3
"""Tests for automatic WebVTT subtitle generation, storage, and metadata handling."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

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
        ]).decode("utf-8")
        self.assertTrue(vtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.000 --> 00:00:02.500\nHello --\u200b> world\nline 2\n", vtt)
        self.assertIn("00:00:05.000 --> 00:00:05.100\nClamped end\n", vtt)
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


if __name__ == "__main__":
    unittest.main()
