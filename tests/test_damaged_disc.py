#!/usr/bin/env python3
"""
Tests for scratched-DVD recovery, libdvdread ctypes ripper, BUP fallback,
and converter resilience on zero-padded/corrupted synthetic media.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import importlib
import io
import json
import os
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, HERE)
sys.path.insert(0, SCRIPTS)

import av_sync  # noqa: E402
import tinydvd_archive  # noqa: E402
import tinydvd_library  # noqa: E402
import tinydvd_rip  # noqa: E402

converter = importlib.import_module("convert-to-tinydvd")

SECTOR_SIZE = 2048


def _make_ifo(magic: bytes, *, num_vts: int = 1, menu_pal: bool = False, title_pal: bool = False,
              menu_audio_count: int = 0, title_audio_count: int = 0) -> bytes:
    buf = bytearray(SECTOR_SIZE)
    buf[:len(magic)] = magic
    if magic == b"DVDVIDEO-VMG":
        struct.pack_into(">H", buf, 0x3E, num_vts)
    if menu_pal:
        buf[0x100] = 0x10
    if title_pal:
        buf[0x200] = 0x10
    if menu_audio_count:
        struct.pack_into(">H", buf, 0x102, menu_audio_count)
        for n in range(menu_audio_count):
            buf[0x104 + 8 * n] = 0x00  # AC-3
    if title_audio_count:
        struct.pack_into(">H", buf, 0x202, title_audio_count)
        for n in range(title_audio_count):
            buf[0x204 + 8 * n] = 0x00  # AC-3
    return bytes(buf)


def _make_nv_pck(s_ptm: int, e_ptm: int, vob_id: int = 1, c_id: int = 1) -> bytes:
    buf = bytearray(SECTOR_SIZE)
    buf[0:4] = b"\x00\x00\x01\xba"
    buf[4:13] = b"\x44\x00\x04\x00\x04\x01\x01\x89\xc3"
    buf[13] = 0xF8
    buf[14:18] = b"\x00\x00\x01\xbb"
    buf[18:20] = b"\x00\x12"
    buf[38:42] = b"\x00\x00\x01\xbf"
    buf[42:44] = struct.pack(">H", 980)
    buf[44] = 0x00
    struct.pack_into(">I", buf, 57, s_ptm)
    struct.pack_into(">I", buf, 61, e_ptm)
    buf[1024:1028] = b"\x00\x00\x01\xbf"
    buf[1028:1030] = struct.pack(">H", 1018)
    buf[1030] = 0x01
    struct.pack_into(">H", buf, 1055, vob_id)
    buf[1058] = c_id
    return bytes(buf)


def _make_dvd_mpeg(path: str, duration: float, flash_at: float | None = None, pitch: int = 1000) -> None:
    enable = f"between(t,{flash_at},{flash_at + 0.1})" if flash_at is not None else "0"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", f"testsrc=s=720x480:r=30000/1001:d={duration},drawbox=c=white:t=fill:enable='{enable}'",
            "-f", "lavfi", "-i", f"aevalsrc='if({enable},0.5*sin(2*PI*{pitch}*t),0)':s=48000:c=stereo:d={duration}",
            "-map", "0:v", "-map", "1:a", "-t", str(duration),
            "-target", "ntsc-dvd", "-aspect", "4:3", "-ac", "2", path,
        ],
        check=True,
    )


def test_title_zero_hole(tmpdir: str) -> None:
    print("Test 1: Zero-padded hole in a full-length title VOB")
    title = os.path.join(tmpdir, "title_hole.mpg")
    flash_target = 4.004
    _make_dvd_mpeg(title, duration=6.0, flash_at=flash_target, pitch=1000)

    data = bytearray(open(title, "rb").read())
    hole_size = 256 * 1024
    # Place the hole around 1/4 of the file (well before the flash at 4s), sector-aligned.
    hole_start = (len(data) // 4) & ~(SECTOR_SIZE - 1)
    assert hole_start + hole_size < len(data), "synthetic MPEG too small for 256 KB hole"
    data[hole_start:hole_start + hole_size] = b"\x00" * hole_size
    with open(title, "wb") as f:
        f.write(data)

    raw_dmg: list[dict] = []
    converter.scan_vts_vobus([title], 30000 / 1001, damaged_out=raw_dmg)
    assert len(raw_dmg) >= 1, "expected scan_vts_vobus to report zero-padded hole"
    total_zero_sectors = sum(r["sectors"] for r in raw_dmg)
    assert total_zero_sectors >= hole_size // SECTOR_SIZE, (total_zero_sectors, hole_size // SECTOR_SIZE)
    assert 0.0 <= raw_dmg[0]["start_sec"] <= raw_dmg[0]["end_sec"] <= 6.5, raw_dmg

    out_dir = os.path.join(tmpdir, "out_hole")
    os.makedirs(out_dir)
    work = converter.work_path(out_dir, "VTS_01_VIDEO.mp4")
    converter.transcode_video([title], None, work, crf=30, preset="veryfast")
    converter.finish_video(work, out_dir, "VTS_01_VIDEO.mp4")

    video_mp4 = os.path.join(out_dir, "VTS_01_VIDEO.mp4")
    audio_mp4 = os.path.join(out_dir, "VTS_01_AUDIO_1.mp4")
    assert os.path.isfile(video_mp4) and os.path.isfile(audio_mp4)

    flash_t = av_sync.flash_time(video_mp4)
    beep = av_sync.beep(audio_mp4)
    assert flash_t is not None, "no flash found after zero-padded hole"
    assert beep is not None, "no beep found after zero-padded hole"
    diff_ms = 1000.0 * (beep[0] - flash_t)
    print(f"  - flash at {flash_t:.4f}s (expected ~{flash_target:.3f}s), audio {diff_ms:+.1f} ms from picture")
    assert abs(beep[0] - flash_t) <= 0.020, f"A/V drifted {diff_ms:+.1f} ms after zero-padded hole"


def test_segmented_videoless_segment(tmpdir: str) -> None:
    print("Test 2: Zero-padded videoless segment in _transcode_segmented_vob")
    seg0 = os.path.join(tmpdir, "seg0.mpg")
    seg1 = os.path.join(tmpdir, "seg1_zero.mpg")
    seg2 = os.path.join(tmpdir, "seg2.mpg")
    _make_dvd_mpeg(seg0, duration=2.0, flash_at=None)
    with open(seg1, "wb") as f:
        f.write(b"\x00" * (16 * SECTOR_SIZE))
    _make_dvd_mpeg(seg2, duration=2.0, flash_at=1.001, pitch=1000)

    segments = [
        {"vob_path": seg0, "start_byte": 0, "end_byte": os.path.getsize(seg0),
         "duration_sec": 2.0, "audio_sectors": 1, "video_sectors": 10, "vob_id": 1},
        {"vob_path": seg1, "start_byte": 0, "end_byte": os.path.getsize(seg1),
         "duration_sec": 2.0, "audio_sectors": 0, "video_sectors": 0, "vob_id": 2},
        {"vob_path": seg2, "start_byte": 0, "end_byte": os.path.getsize(seg2),
         "duration_sec": 2.0, "audio_sectors": 1, "video_sectors": 10, "vob_id": 3},
    ]

    out_dir = os.path.join(tmpdir, "out_seg")
    os.makedirs(out_dir)
    work = converter.work_path(out_dir, "VTS_01_0_VIDEO.mp4")
    converter._transcode_segmented_vob(segments, work, crf=30, preset="veryfast", audio_ids=[0x80])
    converter.finish_video(work, out_dir, "VTS_01_0_VIDEO.mp4")

    video_mp4 = os.path.join(out_dir, "VTS_01_0_VIDEO.mp4")
    audio_mp4 = os.path.join(out_dir, "VTS_01_0_AUDIO_1.mp4")
    flash_t = av_sync.flash_time(video_mp4)
    beep = av_sync.beep(audio_mp4)
    assert flash_t is not None and abs(flash_t - 5.001) < 0.015, f"expected flash near 5.001s, got {flash_t}"
    assert beep is not None and abs(beep[0] - flash_t) <= 0.020, (
        f"segment audio drifted: flash={flash_t}, beep={beep}"
    )
    print(f"  - segment 2 flash at {flash_t:.4f}s, audio {1000 * (beep[0] - flash_t):+.1f} ms: OK")


def test_ifo_bup_fallback(tmpdir: str) -> None:
    print("Test 3: Corrupt/missing .IFO repaired from .BUP")
    in_dir = os.path.join(tmpdir, "ifo_in")
    out_dir = os.path.join(tmpdir, "ifo_out")
    os.makedirs(in_dir)
    os.makedirs(out_dir)

    vmg_bup = _make_ifo(b"DVDVIDEO-VMG", num_vts=1, menu_pal=False, menu_audio_count=1)
    vts_bup = _make_ifo(b"DVDVIDEO-VTS", title_pal=True, title_audio_count=2)

    # VIDEO_TS.IFO missing; VTS_01_0.IFO zeroed out
    with open(os.path.join(in_dir, "VIDEO_TS.BUP"), "wb") as f:
        f.write(vmg_bup)
    with open(os.path.join(in_dir, "VTS_01_0.IFO"), "wb") as f:
        f.write(b"\x00" * SECTOR_SIZE)
    with open(os.path.join(in_dir, "VTS_01_0.BUP"), "wb") as f:
        f.write(vts_bup)

    assert os.path.basename(converter._find_valid_ifo(in_dir, "VIDEO_TS.IFO")) == "VIDEO_TS.BUP"
    assert os.path.basename(converter._find_valid_ifo(in_dir, "VTS_01_0.IFO")) == "VTS_01_0.BUP"
    assert converter.ifo_video_standard(in_dir, "VIDEO_TS.IFO", 0x100) == "ntsc"
    assert converter.ifo_video_standard(in_dir, "VTS_01_0.IFO", 0x200) == "pal"
    assert converter.dvd_audio_stream_ids(in_dir, "VIDEO_TS.IFO", 0x102) == [0x80]
    assert converter.dvd_audio_stream_ids(in_dir, "VTS_01_0.IFO", 0x202) == [0x80, 0x81]

    converter.copy_ifo_and_bup(in_dir, out_dir)
    assert open(os.path.join(out_dir, "VIDEO_TS.IFO"), "rb").read() == vmg_bup
    assert open(os.path.join(out_dir, "VTS_01_0.IFO"), "rb").read() == vts_bup
    print("  - _find_valid_ifo, standards, audio IDs, and copy_ifo_and_bup repair: OK")


def test_all_zero_vts_skipped_and_rip_warnings(tmpdir: str) -> None:
    print("Test 4: All-zero VTS skipped and --rip-warning metadata flag")
    dvd_dir = os.path.join(tmpdir, "dvd2")
    vts_dir = os.path.join(dvd_dir, "VIDEO_TS")
    os.makedirs(vts_dir)

    with open(os.path.join(vts_dir, "VIDEO_TS.IFO"), "wb") as f:
        f.write(_make_ifo(b"DVDVIDEO-VMG", num_vts=2))
    with open(os.path.join(vts_dir, "VTS_01_0.IFO"), "wb") as f:
        f.write(_make_ifo(b"DVDVIDEO-VTS", title_audio_count=1))
    with open(os.path.join(vts_dir, "VTS_02_0.IFO"), "wb") as f:
        f.write(_make_ifo(b"DVDVIDEO-VTS", title_audio_count=1))

    clip = os.path.join(tmpdir, "clip.mpg")
    _make_dvd_mpeg(clip, duration=1.5, flash_at=None)
    with open(os.path.join(vts_dir, "VTS_01_1.VOB"), "wb") as f:
        f.write(_make_nv_pck(0, 135000, vob_id=1, c_id=1))
        f.write(open(clip, "rb").read())
    with open(os.path.join(vts_dir, "VTS_02_1.VOB"), "wb") as f:
        f.write(b"\x00" * (32 * SECTOR_SIZE))

    script = os.path.join(SCRIPTS, "convert-to-tinydvd.py")
    out_warn = os.path.join(tmpdir, "with_warn.tdvd")
    res = subprocess.run(
        [
            sys.executable, script, dvd_dir, out_warn,
            "--skip-enrichment", "--crf", "30", "--preset", "veryfast",
            "--rip-warning", "VTS_02_1.VOB: 32 unreadable sectors (64.0 KB) skipped",
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    assert res.returncode == 0, f"convert failed:\n{res.stdout}\n{res.stderr}"
    with zipfile.ZipFile(out_warn) as zf:
        names = set(zf.namelist())
        assert "VTS_01_VIDEO.mp4" in names, f"missing VTS_01_VIDEO.mp4 in {names}"
        assert "VTS_02_VIDEO.mp4" not in names, f"unexpected VTS_02_VIDEO.mp4 in {names}"
        meta = json.loads(zf.read("metadata.json").decode("utf-8"))
        assert meta.get("rip_warnings") == ["VTS_02_1.VOB: 32 unreadable sectors (64.0 KB) skipped"]

    out_clean = os.path.join(tmpdir, "clean.tdvd")
    res2 = subprocess.run(
        [
            sys.executable, script, dvd_dir, out_clean,
            "--skip-enrichment", "--crf", "30", "--preset", "veryfast",
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    assert res2.returncode == 0, f"clean convert failed:\n{res2.stdout}\n{res2.stderr}"
    with zipfile.ZipFile(out_clean) as zf:
        if "metadata.json" in zf.namelist():
            meta2 = json.loads(zf.read("metadata.json").decode("utf-8"))
            assert "rip_warnings" not in meta2
    print("  - VTS_01 converted, all-zero VTS_02 skipped, rip_warnings written only when supplied: OK")


class _FakeLibDvdRead:
    """In-memory mock of libdvdread's C API for testing tinydvd_rip.rip_disc()."""

    def __init__(
        self,
        files: dict[tuple[int, int], bytes],
        *,
        fail_blocks: dict[tuple[int, int, int], int] | None = None,
        bad_blocks: dict[tuple[int, int], set[int]] | None = None,
    ):
        self.files = files
        self.fail_blocks = fail_blocks or {}
        self.bad_blocks = bad_blocks or {}
        self.read_calls = 0
        self.read_counts: list[int] = []
        self._handles: dict[int, tuple[int, int, int]] = {}
        self._next_h = 10

    def DVDOpen(self, _path: bytes) -> int:
        return 1

    def DVDClose(self, _dvd: int) -> None:
        return None

    def DVDUDFVolumeInfo(self, _dvd: int, volid, _vsz: int, _volset, _vssz: int) -> int:
        raw = b"FAKE_DVD_LABEL"
        ctypes.memmove(volid, raw, len(raw))
        return 0

    def DVDISOVolumeInfo(self, _dvd: int, _volid, _vsz: int, _volset, _vssz: int) -> int:
        return -1

    def DVDFileStat(self, _dvd: int, vts: int, domain: int, st_ptr) -> int:
        data = self.files.get((vts, domain))
        if data is None:
            return -1
        st = ctypes.cast(st_ptr, ctypes.POINTER(tinydvd_rip.DvdStat)).contents
        st.size = len(data)
        st.nr_parts = 1 if domain == tinydvd_rip.DVD_READ_TITLE_VOBS else 0
        st.parts_size[0] = len(data)
        return 0

    def DVDOpenFile(self, _dvd: int, vts: int, domain: int) -> int:
        if (vts, domain) not in self.files:
            return 0
        h = self._next_h
        self._next_h += 1
        self._handles[h] = (vts, domain, 0)
        return h

    def DVDCloseFile(self, h: int) -> None:
        self._handles.pop(h, None)

    def DVDFileSeek(self, h: int, off: int) -> int:
        vts, domain, _ = self._handles[h]
        self._handles[h] = (vts, domain, off)
        return off

    def DVDFileSize(self, h: int) -> int:
        vts, domain, _ = self._handles[h]
        return len(self.files[(vts, domain)]) // SECTOR_SIZE

    def DVDReadBytes(self, h: int, buf, nbytes: int) -> int:
        vts, domain, pos = self._handles[h]
        data = self.files[(vts, domain)][pos:pos + nbytes]
        ctypes.memmove(buf, data, len(data))
        self._handles[h] = (vts, domain, pos + len(data))
        return len(data)

    def DVDReadBlocks(self, h: int, block_off: int, count: int, buf) -> int:
        self.read_calls += 1
        self.read_counts.append(count)
        vts, domain, _ = self._handles[h]
        data = self.files[(vts, domain)]
        if (vts, domain, block_off) in self.fail_blocks:
            good = self.fail_blocks[(vts, domain, block_off)]
            if good > 0:
                chunk = data[block_off * SECTOR_SIZE:(block_off + good) * SECTOR_SIZE]
                ctypes.memmove(buf, chunk, len(chunk))
            return good
        bset = self.bad_blocks.get((vts, domain))
        if bset:
            good = 0
            for i in range(count):
                if (block_off + i) in bset:
                    break
                good += 1
            if good == 0:
                return 0
            if good < count:
                chunk = data[block_off * SECTOR_SIZE:(block_off + good) * SECTOR_SIZE]
                ctypes.memmove(buf, chunk, len(chunk))
                return good
        chunk = data[block_off * SECTOR_SIZE:(block_off + count) * SECTOR_SIZE]
        ctypes.memmove(buf, chunk, len(chunk))
        return len(chunk) // SECTOR_SIZE


def test_libdvdread_ripper(tmpdir: str) -> None:
    print("Test 5: libdvdread ctypes ripper (.BUP fallback, partial read padding, per-VTS survival)")
    vmg = _make_ifo(b"DVDVIDEO-VMG", num_vts=4)
    vts1_ifo = _make_ifo(b"DVDVIDEO-VTS")
    vts2_bup = _make_ifo(b"DVDVIDEO-VTS")
    vts4_ifo = _make_ifo(b"DVDVIDEO-VTS")

    vts1_vob = b"".join(bytes([i % 251]) * SECTOR_SIZE for i in range(6))
    vts2_vob = b"B" * (3 * SECTOR_SIZE)
    vts4_vob = b"D" * (2 * SECTOR_SIZE)

    # 5a. VTS 1 has a partial read error at block 0 (2 good blocks, rest of chunk zero-padded).
    #     VTS 2 has unreadable .IFO but valid .BUP + VOB (must rescue BOTH IFO and VOB).
    #     VTS 3 has neither .IFO nor .BUP (must record failure and keep ripping VTS 4).
    #     VTS 4 is intact.
    fake = _FakeLibDvdRead(
        files={
            (0, tinydvd_rip.DVD_READ_INFO_FILE): vmg,
            (1, tinydvd_rip.DVD_READ_INFO_FILE): vts1_ifo,
            (1, tinydvd_rip.DVD_READ_TITLE_VOBS): vts1_vob,
            # (2, INFO_FILE) intentionally missing!
            (2, tinydvd_rip.DVD_READ_INFO_BACKUP_FILE): vts2_bup,
            (2, tinydvd_rip.DVD_READ_TITLE_VOBS): vts2_vob,
            # VTS 3 completely unreadable
            (4, tinydvd_rip.DVD_READ_INFO_FILE): vts4_ifo,
            (4, tinydvd_rip.DVD_READ_TITLE_VOBS): vts4_vob,
        },
        fail_blocks={(1, tinydvd_rip.DVD_READ_TITLE_VOBS, 0): 2},
    )
    out_a = os.path.join(tmpdir, "rip_fake")
    logs: list[str] = []
    report_dict = tinydvd_rip.rip_disc("/dev/fake", out_a, lib=fake, log=logs.append, chunk_blocks=4)
    vts_dir = os.path.join(out_a, "VIDEO_TS")

    assert any(l == "[title] FAKE_DVD_LABEL" for l in logs), logs
    prog_lines = [l for l in logs if l.startswith("[progress] ")]
    assert prog_lines and all(re.match(r"^\[progress\] \d+\.\d% \| ", l) for l in prog_lines), prog_lines
    assert any(l.startswith("[rip-report] ") for l in logs), logs

    # VTS 1: first 2 blocks intact, next 2 blocks zero-padded, last 2 blocks intact.
    got_vts1 = open(os.path.join(vts_dir, "VTS_01_1.VOB"), "rb").read()
    assert got_vts1[:2 * SECTOR_SIZE] == vts1_vob[:2 * SECTOR_SIZE]
    assert got_vts1[2 * SECTOR_SIZE:4 * SECTOR_SIZE] == b"\x00" * (2 * SECTOR_SIZE)
    assert got_vts1[4 * SECTOR_SIZE:] == vts1_vob[4 * SECTOR_SIZE:]

    # VTS 2: rescued from .BUP, including its VOB!
    assert open(os.path.join(vts_dir, "VTS_02_0.IFO"), "rb").read() == vts2_bup
    assert open(os.path.join(vts_dir, "VTS_02_0.BUP"), "rb").read() == vts2_bup
    assert open(os.path.join(vts_dir, "VTS_02_1.VOB"), "rb").read() == vts2_vob

    # VTS 3 skipped; VTS 4 intact
    assert not os.path.exists(os.path.join(vts_dir, "VTS_03_0.IFO"))
    assert open(os.path.join(vts_dir, "VTS_04_1.VOB"), "rb").read() == vts4_vob

    rep = tinydvd_library.RipReport.from_dict(report_dict)
    assert rep.padded_blocks_by_file == {"VTS_01_1.VOB": 2}, rep.padded_blocks_by_file
    assert rep.rescued_ifos == ["VTS_02_0.IFO"], rep.rescued_ifos
    assert rep.failed_title_sets == [3], rep.failed_title_sets
    assert rep.has_warnings()
    wlines = rep.warning_lines()
    assert any("VTS_01_1.VOB" in w and "2 unreadable sectors" in w for w in wlines), wlines
    assert any("Title set 3" in w for w in wlines), wlines
    assert any("VTS_02_0.IFO repaired from BUP backup" in w for w in wlines), wlines
    summary = rep.short_summary()
    assert "skipped title set 3" in summary and "2 sectors" in summary and "1 IFO repaired" in summary, summary
    assert len(summary) <= 220

    # 5b. Total failure (neither VIDEO_TS.IFO nor VIDEO_TS.BUP readable)
    dead = _FakeLibDvdRead(files={})
    out_b = os.path.join(tmpdir, "rip_dead")
    raised = False
    try:
        tinydvd_rip.rip_disc("/dev/fake", out_b, lib=dead, log=lambda _s: None)
    except RuntimeError as exc:
        msg = str(exc).lower()
        assert "scratched" in msg or "unreadable" in msg, f"unexpected error: {exc}"
        raised = True
    assert raised, "expected RuntimeError when VIDEO_TS.IFO and BUP are unreadable"

    # 5c. Real libdvdread CLI subprocess test against a synthetic VIDEO_TS folder
    if tinydvd_rip.find_libdvdread():
        src_dvd = os.path.join(tmpdir, "real_src")
        src_vts = os.path.join(src_dvd, "VIDEO_TS")
        os.makedirs(src_vts)
        with open(os.path.join(src_vts, "VIDEO_TS.IFO"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VMG", num_vts=1))
        with open(os.path.join(src_vts, "VIDEO_TS.BUP"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VMG", num_vts=1))
        with open(os.path.join(src_vts, "VTS_01_0.IFO"), "wb") as f:
            f.write(vts1_ifo)
        with open(os.path.join(src_vts, "VTS_01_0.BUP"), "wb") as f:
            f.write(vts1_ifo)
        with open(os.path.join(src_vts, "VTS_01_1.VOB"), "wb") as f:
            f.write(vts1_vob)
        out_real = os.path.join(tmpdir, "rip_real")
        res = subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "tinydvd_rip.py"), src_dvd, out_real],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        assert res.returncode == 0, f"tinydvd_rip.py failed:\n{res.stdout}\n{res.stderr}"
        real_lines = res.stdout.splitlines()
        assert any(l.startswith("[progress] ") for l in real_lines), real_lines
        rep_lines = [l for l in real_lines if l.startswith("[rip-report] ")]
        assert len(rep_lines) == 1, real_lines
        real_rep = json.loads(rep_lines[0][len("[rip-report] "):])
        assert real_rep["failed_title_sets"] == []
        assert real_rep["padded_blocks_by_file"] == {}
        assert open(os.path.join(out_real, "VIDEO_TS", "VTS_01_1.VOB"), "rb").read() == vts1_vob
        assert open(os.path.join(out_real, "VIDEO_TS", "VTS_01_0.IFO"), "rb").read() == vts1_ifo
        print("  - fake libdvdread + real libdvdread CLI mirror: OK")
    else:
        print("  - fake libdvdread: OK (skipping real libdvdread CLI test; libdvdread not installed)")


def test_empty_drive_detection(tmpdir: str) -> None:
    print("[6/7] Empty Linux optical drive detection...")
    reg_file = os.path.join(tmpdir, "sample.iso")
    with open(reg_file, "wb") as f:
        f.write(b"x")
    assert tinydvd_archive.optical_drive_problem(reg_file, platform="linux") == ""
    assert tinydvd_archive.optical_drive_problem(tmpdir, platform="linux") == ""

    blk_stat = lambda _p: types.SimpleNamespace(st_mode=stat.S_IFBLK | 0o660)
    fake_open = lambda _p, _flags: 42
    closed: list[int] = []
    fake_close = closed.append

    def check_status(code: int, expect_substr: str) -> None:
        msg = tinydvd_archive.optical_drive_problem(
            "/dev/sr0",
            platform="linux",
            stat_fn=blk_stat,
            open_fn=fake_open,
            close_fn=fake_close,
            ioctl_fn=lambda _fd, _req, _arg: code,
        )
        if expect_substr:
            assert expect_substr in msg, f"status {code}: got {msg!r}"
        else:
            assert msg == "", f"status {code}: expected empty, got {msg!r}"

    check_status(tinydvd_archive.CDS_NO_DISC, "No disc in drive /dev/sr0")
    check_status(tinydvd_archive.CDS_TRAY_OPEN, "Drive tray is open on /dev/sr0")
    check_status(tinydvd_archive.CDS_DRIVE_NOT_READY, "not ready")
    check_status(tinydvd_archive.CDS_DISC_OK, "")
    check_status(0, "")
    assert len(closed) == 5

    def raise_enotty(_fd, _req, _arg):
        raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")

    assert tinydvd_archive.optical_drive_problem(
        "/dev/sr0",
        platform="linux",
        stat_fn=blk_stat,
        open_fn=fake_open,
        close_fn=fake_close,
        ioctl_fn=raise_enotty,
    ) == ""

    def raise_enomedium(_p, _flags):
        raise OSError(getattr(errno, "ENOMEDIUM", 123), "No medium found")

    assert "No disc in drive /dev/sr0" in tinydvd_archive.optical_drive_problem(
        "/dev/sr0",
        platform="linux",
        stat_fn=blk_stat,
        open_fn=raise_enomedium,
    )

    lib_dir = os.path.join(tmpdir, "empty_drive_lib")
    os.makedirs(lib_dir, exist_ok=True)
    lib = tinydvd_library.TinyDVDLibrary(lib_dir)
    orig_problem = tinydvd_archive.optical_drive_problem
    orig_exists = os.path.exists
    orig_is_dev = tinydvd_library.is_device_path
    orig_opt_for = tinydvd_library.optical_device_for
    try:
        tinydvd_archive.optical_drive_problem = lambda p: "No disc in drive /dev/sr0." if p == "/dev/sr0" else ""
        os.path.exists = lambda p: True if p == "/dev/sr0" else orig_exists(p)
        tinydvd_library.is_device_path = lambda p: True if p == "/dev/sr0" else orig_is_dev(p)
        tinydvd_library.optical_device_for = lambda p: "" if p == "/dev/sr0" else orig_opt_for(p)
        ok, err = lib.start_import("/dev/sr0")
        assert not ok and "No disc in drive /dev/sr0" in err, (ok, err)
    finally:
        tinydvd_archive.optical_drive_problem = orig_problem
        os.path.exists = orig_exists
        tinydvd_library.is_device_path = orig_is_dev
        tinydvd_library.optical_device_for = orig_opt_for
        lib.destroy()
    print("  - empty drive ioctl & fast-fail start_import: OK")


def test_cancel_during_c_call_and_sigkill_escalation() -> None:
    print("[7/7] Cancel during blocking ctypes call & SIGKILL escalation...")
    # 1. Verify tinydvd_rip leaves SIGTERM at SIG_DFL and exits immediately during a C call
    code_c_block = (
        f"import ctypes, signal, sys; "
        f"sys.path.insert(0, {SCRIPTS!r}); "
        f"import tinydvd_rip; "
        f"assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL; "
        f"libc = ctypes.CDLL('libc.dylib' if sys.platform == 'darwin' else None); "
        f"print('READY', flush=True); "
        f"libc.sleep(30)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", code_c_block],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "READY"
        t0 = time.monotonic()
        os.killpg(proc.pid, signal.SIGTERM)
        rc = proc.wait(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert rc == -signal.SIGTERM, f"expected -SIGTERM, got {rc}"
        assert elapsed < 2.0, f"cancel took too long: {elapsed:.2f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # 2. Verify _terminate_process_group escalates to SIGKILL when SIGTERM is ignored
    code_ignore = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('READY', flush=True); time.sleep(30)"
    proc2 = subprocess.Popen(
        [sys.executable, "-u", "-c", code_ignore],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert proc2.stdout is not None and proc2.stdout.readline().strip() == "READY"
        t0 = time.monotonic()
        tinydvd_library._terminate_process_group(proc2, grace_sec=0.3)
        rc2 = proc2.wait(timeout=2.5)
        elapsed2 = time.monotonic() - t0
        assert rc2 == -signal.SIGKILL, f"expected -SIGKILL, got {rc2}"
        assert elapsed2 < 2.5, f"escalation took too long: {elapsed2:.2f}s"
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.wait()
    print("  - SIGTERM interrupts ctypes call & SIGKILL escalation works: OK")


def test_damaged_ranges_logging_and_metadata(tmpdir: str) -> None:
    print("[8/8] Damaged media timestamp range logging & metadata.json...")
    # Unit test coalescing and human-readable formatting
    merged = converter._coalesce_damaged_ranges(
        "VTS_01",
        [
            {"start_sec": 3733.0, "end_sec": 3734.6, "sectors": 256, "files": ["VTS_01_4.VOB"]},
            {"start_sec": 3737.0, "end_sec": 3738.0, "sectors": 256, "files": ["VTS_01_4.VOB", "VTS_01_5.VOB"]},
            {"start_sec": 4100.0, "end_sec": 4100.0, "sectors": 1, "files": ["VTS_01_5.VOB"]},
        ],
    )
    assert len(merged) == 2, merged
    assert merged[0]["video"] == "VTS_01"
    assert merged[0]["sectors"] == 512 and merged[0]["bytes"] == 512 * SECTOR_SIZE
    assert merged[0]["files"] == ["VTS_01_4.VOB", "VTS_01_5.VOB"]
    fmt0 = converter.format_damaged_range(merged[0])
    assert "Damaged media in VTS_01 at 1:02:13-1:02:18" in fmt0, fmt0
    assert "512 sectors / 1.0 MB in VTS_01_4.VOB, VTS_01_5.VOB" in fmt0, fmt0
    fmt1 = converter.format_damaged_range(merged[1])
    assert "Damaged media in VTS_01 at 1:08:20 (1 sector / 2.0 KB in VTS_01_5.VOB)" == fmt1, fmt1
    assert "track_duration" not in merged[0] and "track_duration_sec" not in merged[0]

    with_dur = converter._coalesce_damaged_ranges(
        "VTS_01",
        [{"start_sec": 6367.0, "end_sec": 6463.0, "sectors": 23981, "files": ["VTS_01_4.VOB"]}],
        track_duration_sec=6463.0,
    )
    assert with_dur[0]["track_duration"] == "1:47:43", with_dur[0]
    assert with_dur[0]["track_duration_sec"] == 6463.0, with_dur[0]
    fmt_dur = converter.format_damaged_range(with_dur[0])
    assert (
        fmt_dur
        == "Damaged media in VTS_01 (1:47:43) at 1:46:07-1:47:43 (~1:36, 23981 sectors / 46.8 MB in VTS_01_4.VOB)"
    ), fmt_dur

    buf_empty = io.StringIO()
    with contextlib.redirect_stdout(buf_empty):
        converter._print_damage_summary([], [])
    assert buf_empty.getvalue() == "", buf_empty.getvalue()

    buf_sum = io.StringIO()
    with contextlib.redirect_stdout(buf_sum):
        converter._print_damage_summary(with_dur, ["VTS_04_0"])
    sum_out = buf_sum.getvalue()
    assert "[summary] Disc damage summary:" in sum_out, sum_out
    assert f"[summary]   - {fmt_dur}" in sum_out, sum_out
    assert "[summary]   - Skipped undecodable video: VTS_04_0" in sum_out, sum_out
    assert "[warning]" not in sum_out, sum_out

    # End-to-end test: convert a damaged disc and a clean copy
    src_dmg = os.path.join(tmpdir, "dvd_dmg_ranges")
    src_clean = os.path.join(tmpdir, "dvd_clean_ranges")
    for root in (src_dmg, src_clean):
        vts = os.path.join(root, "VIDEO_TS")
        os.makedirs(vts)
        with open(os.path.join(vts, "VIDEO_TS.IFO"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VMG", num_vts=1))
        with open(os.path.join(vts, "VIDEO_TS.BUP"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VMG", num_vts=1))
        with open(os.path.join(vts, "VTS_01_0.IFO"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VTS", num_vts=1, title_audio_count=1))
        with open(os.path.join(vts, "VTS_01_0.BUP"), "wb") as f:
            f.write(_make_ifo(b"DVDVIDEO-VTS", num_vts=1, title_audio_count=1))

    clean_vob = os.path.join(src_clean, "VIDEO_TS", "VTS_01_1.VOB")
    _make_dvd_mpeg(clean_vob, duration=6.0, flash_at=None)
    raw = bytearray(open(clean_vob, "rb").read())
    hole_sectors = 128
    hole_size = hole_sectors * SECTOR_SIZE
    hole_start = (len(raw) // 2) & ~(SECTOR_SIZE - 1)
    assert hole_start + hole_size < len(raw)
    raw[hole_start:hole_start + hole_size] = b"\x00" * hole_size
    with open(os.path.join(src_dmg, "VIDEO_TS", "VTS_01_1.VOB"), "wb") as f:
        f.write(raw)

    # Count exact zero sectors in the damaged VOB (ffmpeg may include none outside the hole)
    expected_zero = sum(
        1 for off in range(0, len(raw) - SECTOR_SIZE + 1, SECTOR_SIZE)
        if raw[off:off + SECTOR_SIZE] == b"\x00" * SECTOR_SIZE
    )
    assert expected_zero >= hole_sectors

    out_dmg = os.path.join(tmpdir, "DamagedRanges.tdvd")
    res = subprocess.run(
        [
            sys.executable,
            os.path.join(SCRIPTS, "convert-to-tinydvd.py"),
            "--skip-enrichment", "--crf", "30", "--preset", "veryfast",
            src_dmg, out_dmg,
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    assert res.returncode == 0, f"damaged convert failed:\n{res.stdout}\n{res.stderr}"
    meta = tinydvd_archive.read_metadata(out_dmg)
    ranges = meta.get("damaged_ranges")
    assert isinstance(ranges, list) and len(ranges) == 1, meta
    r0 = ranges[0]
    assert r0["video"] == "VTS_01"
    assert isinstance(r0.get("track_duration"), str) and r0["track_duration"], r0
    # ffmpeg -target ntsc-dvd emits NV_PCK packs with s_ptm=e_ptm=0, so scan_vts_vobus
    # reports the fallback 0.5s duration for that synthetic fixture; verify real NV_PCK
    # timestamps separately below.
    assert r0.get("track_duration_sec", -1.0) > 0.0, r0
    assert r0["track_duration_sec"] <= 7.0, r0
    assert f"[warning] Damaged media in VTS_01 ({r0['track_duration']}) at " in res.stdout, res.stdout
    assert f"{expected_zero} sectors" in res.stdout and "VTS_01_1.VOB" in res.stdout, res.stdout
    done_idx = res.stdout.find("Conversion completed successfully!")
    sum_idx = res.stdout.find("[summary] Disc damage summary:")
    assert done_idx != -1 and sum_idx > done_idx, res.stdout
    assert f"[summary]   - {converter.format_damaged_range(r0)}" in res.stdout[sum_idx:], res.stdout[sum_idx:]
    assert r0["sectors"] == expected_zero and r0["bytes"] == expected_zero * SECTOR_SIZE
    assert r0["files"] == ["VTS_01_1.VOB"]
    assert 0.0 <= r0["start_sec"] <= r0["end_sec"] <= 6.5, r0
    assert r0["duration_sec"] == round(r0["end_sec"] - r0["start_sec"], 1)

    # Verify _segments_duration_sec + _record_damaged_ranges on realistic NV_PCK timestamps (6.0s)
    nv_vob = os.path.join(tmpdir, "timed_nv.vob")
    with open(nv_vob, "wb") as f:
        f.write(_make_nv_pck(0, 2 * 90000))
        f.write(b"\x00" * (16 * SECTOR_SIZE))
        f.write(_make_nv_pck(2 * 90000, 6 * 90000))
    nv_raw_dmg: list[dict] = []
    nv_vobus, _, nv_segs = converter.scan_vts_vobus([nv_vob], 30000 / 1001, return_segments=True, damaged_out=nv_raw_dmg)
    nv_dur = converter._segments_duration_sec(nv_segs, nv_vobus)
    assert abs(nv_dur - 6.0) < 0.01, nv_dur
    nv_entries: list[dict] = []
    buf_nv = io.StringIO()
    with contextlib.redirect_stdout(buf_nv):
        converter._record_damaged_ranges("VTS_01", nv_raw_dmg, nv_entries, nv_dur)
    assert len(nv_entries) == 1, nv_entries
    assert nv_entries[0]["track_duration"] == "0:06", nv_entries[0]
    assert nv_entries[0]["track_duration_sec"] == 6.0, nv_entries[0]
    assert "[warning] Damaged media in VTS_01 (0:06) at 0:00-0:02 " in buf_nv.getvalue(), buf_nv.getvalue()

    out_clean = os.path.join(tmpdir, "CleanRanges.tdvd")
    res_clean = subprocess.run(
        [
            sys.executable,
            os.path.join(SCRIPTS, "convert-to-tinydvd.py"),
            "--skip-enrichment", "--crf", "30", "--preset", "veryfast",
            src_clean, out_clean,
        ],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    assert res_clean.returncode == 0, f"clean convert failed:\n{res_clean.stdout}\n{res_clean.stderr}"
    assert "Damaged media" not in res_clean.stdout
    assert "Disc damage summary" not in res_clean.stdout
    assert "damaged_ranges" not in tinydvd_archive.read_metadata(out_clean)
    print("  - damaged_ranges coalescing, warning log, and metadata.json: OK")


def test_rip_backoff_ejection_and_nonblocking_status(tmpdir: str) -> None:
    print("[9/9] Rip exponential backoff, mid-rip ejection, and non-blocking import status...")
    vmg = _make_ifo(b"DVDVIDEO-VMG", num_vts=1)
    vts1_ifo = _make_ifo(b"DVDVIDEO-VTS")
    vts1_vob = b"".join(bytes([i & 0xFF]) * SECTOR_SIZE for i in range(40))

    # 1. Exponential skip backoff: 32 bad blocks (0..31) + 8 good blocks (32..39), chunk_blocks=4
    # Probes: 4(bad), 4(bad), 8(bad), 16(bad), 4(good), 4(good) = 6 read calls instead of 10.
    fake_bo = _FakeLibDvdRead(
        files={
            (0, tinydvd_rip.DVD_READ_INFO_FILE): vmg,
            (1, tinydvd_rip.DVD_READ_INFO_FILE): vts1_ifo,
            (1, tinydvd_rip.DVD_READ_TITLE_VOBS): vts1_vob,
        },
        bad_blocks={(1, tinydvd_rip.DVD_READ_TITLE_VOBS): set(range(32))},
    )
    out_bo = os.path.join(tmpdir, "rip_backoff")
    rep = tinydvd_rip.rip_disc("/dev/fake", out_bo, lib=fake_bo, log=lambda _s: None, chunk_blocks=4)
    got_bo = open(os.path.join(out_bo, "VIDEO_TS", "VTS_01_1.VOB"), "rb").read()
    assert got_bo[:32 * SECTOR_SIZE] == b"\x00" * (32 * SECTOR_SIZE)
    assert got_bo[32 * SECTOR_SIZE:] == vts1_vob[32 * SECTOR_SIZE:]
    assert rep["padded_blocks_by_file"] == {"VTS_01_1.VOB": 32}, rep
    assert fake_bo.read_calls == 6, f"expected 6 read calls with backoff, got {fake_bo.read_calls}"

    # 1b. Single ECC-block (16-sector) probing inside damaged stretches + live skip progress
    # 320 blocks with 0..255 bad, 256..319 good, chunk_blocks=64:
    # calls: 64(bad->skip 64), 16(bad->skip 64), 16(bad->skip 128), 16(good->recover), 48(good)
    big_vob = b"".join(bytes([i & 0xFF]) * SECTOR_SIZE for i in range(320))
    fake_ecc = _FakeLibDvdRead(
        files={
            (0, tinydvd_rip.DVD_READ_INFO_FILE): vmg,
            (1, tinydvd_rip.DVD_READ_INFO_FILE): vts1_ifo,
            (1, tinydvd_rip.DVD_READ_TITLE_VOBS): big_vob,
        },
        bad_blocks={(1, tinydvd_rip.DVD_READ_TITLE_VOBS): set(range(256))},
    )
    ecc_logs: list[str] = []
    out_ecc = os.path.join(tmpdir, "rip_ecc_probe")
    rep_ecc = tinydvd_rip.rip_disc("/dev/fake", out_ecc, lib=fake_ecc, log=ecc_logs.append, chunk_blocks=64)
    got_ecc = open(os.path.join(out_ecc, "VIDEO_TS", "VTS_01_1.VOB"), "rb").read()
    assert got_ecc[:256 * SECTOR_SIZE] == b"\x00" * (256 * SECTOR_SIZE)
    assert got_ecc[256 * SECTOR_SIZE:] == big_vob[256 * SECTOR_SIZE:]
    assert rep_ecc["padded_blocks_by_file"] == {"VTS_01_1.VOB": 256}, rep_ecc
    assert fake_ecc.read_counts == [64, 16, 16, 16, 48], fake_ecc.read_counts
    assert any("skipping damaged area" in l for l in ecc_logs), ecc_logs

    # 2. Mid-rip ejection stops after 2 consecutive zero reads instead of padding the whole file
    fake_ej = _FakeLibDvdRead(
        files={
            (0, tinydvd_rip.DVD_READ_INFO_FILE): vmg,
            (1, tinydvd_rip.DVD_READ_INFO_FILE): vts1_ifo,
            (1, tinydvd_rip.DVD_READ_TITLE_VOBS): vts1_vob[:16 * SECTOR_SIZE],
        },
        bad_blocks={(1, tinydvd_rip.DVD_READ_TITLE_VOBS): set(range(16))},
    )
    orig_problem = tinydvd_archive.optical_drive_problem
    ejected_checks = {"count": 0}

    def fake_ejected_problem(_p: str) -> str:
        ejected_checks["count"] += 1
        return "" if ejected_checks["count"] == 1 else "Drive tray is open on /dev/sr0."

    out_ej = os.path.join(tmpdir, "rip_ejected")
    raised = False
    try:
        tinydvd_archive.optical_drive_problem = fake_ejected_problem
        tinydvd_rip.rip_disc("/dev/sr0", out_ej, lib=fake_ej, log=lambda _s: None, chunk_blocks=4)
    except RuntimeError as exc:
        msg = str(exc).lower()
        assert "ejected" in msg and "tray is open" in msg, exc
        raised = True
    finally:
        tinydvd_archive.optical_drive_problem = orig_problem
    assert raised, "expected RuntimeError when disc is ejected mid-rip"
    assert fake_ej.read_calls == 2, f"expected 2 probes before ejection abort, got {fake_ej.read_calls}"

    # 3. Non-blocking get_import_status(): never probes while active, never blocks/stampedes when blocked
    lib_dir = os.path.join(tmpdir, "nonblock_lib")
    os.makedirs(lib_dir, exist_ok=True)
    lib = tinydvd_library.TinyDVDLibrary(lib_dir)
    release = threading.Event()
    calls = {"n": 0}
    orig_detect = tinydvd_library.detect_default_source

    def slow_detect() -> tuple[str, str]:
        calls["n"] += 1
        release.wait(timeout=5.0)
        return ("/dev/sr0", "Test")

    try:
        tinydvd_library.detect_default_source = slow_detect
        lib.imp_active = True
        lib.get_import_status()
        assert calls["n"] == 0, f"should not probe while active, got {calls['n']}"

        lib.imp_active = False
        t0 = time.monotonic()
        lib.get_import_status()
        dt1 = time.monotonic() - t0
        t1 = time.monotonic()
        lib.get_import_status()
        dt2 = time.monotonic() - t1
        assert dt1 < 1.0 and dt2 < 0.2, (dt1, dt2)
        assert calls["n"] == 1, f"expected 1 background probe, got {calls['n']}"
    finally:
        release.set()
        tinydvd_library.detect_default_source = orig_detect
        lib.destroy()
    print("  - exponential backoff, mid-rip ejection abort, non-blocking status: OK")


def test_per_vts_encode_failure_preserves_good_vts_and_full_log(tmpdir: str) -> None:
    print("[10/10] Per-VTS encode failure survival, -f mpeg leading zeroes, and full import log...")
    # 1. Real ffmpeg -f mpeg on a VOB with 64 KB of leading zero padding
    lead_src = os.path.join(tmpdir, "leading_zero_src.mpg")
    lead_vob = os.path.join(tmpdir, "leading_zero.vob")
    _make_dvd_mpeg(lead_src, duration=2.0, flash_at=None)
    with open(lead_vob, "wb") as f:
        f.write(b"\x00" * (64 * 1024))
        f.write(open(lead_src, "rb").read())
    lead_out = os.path.join(tmpdir, "lead_out")
    os.makedirs(lead_out)
    lead_work = converter.work_path(lead_out, "VTS_01_VIDEO.mp4")
    converter.transcode_video([lead_vob], None, lead_work, crf=30, preset="veryfast")
    assert os.path.isfile(lead_work) and os.path.getsize(lead_work) > 0

    # 2. Per-VTS encode failure cleans up only the failed title, preserving VTS_01 and VTS_02 menu
    src_dvd = os.path.join(tmpdir, "dvd_partial_fail")
    vts_dir = os.path.join(src_dvd, "VIDEO_TS")
    os.makedirs(vts_dir)
    for name, magic, ac in (
        ("VIDEO_TS.IFO", b"DVDVIDEO-VMG", 0),
        ("VIDEO_TS.BUP", b"DVDVIDEO-VMG", 0),
        ("VTS_01_0.IFO", b"DVDVIDEO-VTS", 1),
        ("VTS_01_0.BUP", b"DVDVIDEO-VTS", 1),
        ("VTS_02_0.IFO", b"DVDVIDEO-VTS", 1),
        ("VTS_02_0.BUP", b"DVDVIDEO-VTS", 1),
    ):
        with open(os.path.join(vts_dir, name), "wb") as f:
            f.write(_make_ifo(magic, num_vts=2, title_audio_count=ac))
    shutil.copy(lead_src, os.path.join(vts_dir, "VTS_01_1.VOB"))
    shutil.copy(lead_src, os.path.join(vts_dir, "VTS_02_1.VOB"))

    stage_dir = os.path.join(tmpdir, "stage_partial_fail")
    os.makedirs(stage_dir)
    # Seed a sibling VTS_02 menu file to verify cleanup of VTS_02 doesn't touch VTS_02_0_*
    sentinel_menu_v = os.path.join(stage_dir, "VTS_02_0_VIDEO.mp4")
    sentinel_menu_m = os.path.join(stage_dir, "VTS_02_0.mvob")
    with open(sentinel_menu_v, "wb") as f:
        f.write(b"menu")
    with open(sentinel_menu_m, "wb") as f:
        f.write(b"mvob")

    orig_transcode = converter.transcode_video

    def fail_vts02(*args, **kwargs):
        if kwargs.get("label") == "VTS_02":
            # Leave partial artifacts behind to ensure _cleanup_failed_video removes them
            out_mkv = kwargs.get("output_mkv") or args[2]
            with open(out_mkv, "wb") as f:
                f.write(b"partial")
            with open(os.path.join(stage_dir, "VTS_02_VIDEO.mp4"), "wb") as f:
                f.write(b"partial")
            with open(os.path.join(stage_dir, "VTS_02_AUDIO_1.mp4"), "wb") as f:
                f.write(b"partial")
            with open(os.path.join(stage_dir, "VTS_02_1.mvob"), "wb") as f:
                f.write(b"partial")
            raise RuntimeError("FFmpeg transcode failed with exit code 1")
        return orig_transcode(*args, **kwargs)

    import argparse
    ns = argparse.Namespace(
        vts=None, fps=None, crf=30, preset="veryfast", tune="film", sar=None, keep_mvob_audio=False
    )
    try:
        converter.transcode_video = fail_vts02
        _dmg, skipped = converter.run_conversion_to_dir(src_dvd, stage_dir, ns)
    finally:
        converter.transcode_video = orig_transcode

    assert skipped == ["VTS_02"], skipped
    assert os.path.isfile(os.path.join(stage_dir, "VTS_01_VIDEO.mp4"))
    assert os.path.isfile(os.path.join(stage_dir, "VTS_01_AUDIO_1.mp4"))
    assert os.path.isfile(os.path.join(stage_dir, "VTS_01_1.mvob"))
    for gone in (
        "VTS_02_VIDEO.mp4",
        "VTS_02_AUDIO_1.mp4",
        "VTS_02_1.mvob",
        "vts_02_keyframes.txt",
        converter.work_path(stage_dir, "VTS_02_VIDEO.mp4"),
    ):
        p = gone if os.path.isabs(gone) else os.path.join(stage_dir, gone)
        assert not os.path.exists(p), f"expected failed VTS_02 artifact removed: {p}"
    assert os.path.isfile(sentinel_menu_v) and os.path.isfile(sentinel_menu_m)

    # 3. Full import log persistence (untruncated past IMPORT_MAX_LOGS), reload across instances, pruning
    logs_dir = os.path.join(tmpdir, "import_logs")
    lib_dir = os.path.join(tmpdir, "log_lib")
    os.makedirs(lib_dir)
    orig_logs_dir = tinydvd_library.import_logs_dir
    try:
        tinydvd_library.import_logs_dir = lambda: logs_dir
        lib = tinydvd_library.TinyDVDLibrary(lib_dir)
        log_path, log_fh = tinydvd_library._open_import_log("My Damaged DVD")
        assert log_path and log_fh is not None
        with lib.import_lock:
            lib.imp_log_path = log_path
            lib._imp_log_file = log_fh
        long_suffix = "x" * 300
        total_lines = tinydvd_library.IMPORT_MAX_LOGS + 75
        for i in range(total_lines):
            lib._append_log(f"line {i:03d} {long_suffix}")
        assert len(lib.imp_logs) == tinydvd_library.IMPORT_MAX_LOGS
        assert len(lib.imp_logs[0]) == 255
        res = lib.read_import_log()
        assert res is not None
        fname, data = res
        disk_lines = data.decode("utf-8").splitlines()
        assert fname == os.path.basename(log_path)
        assert len(disk_lines) == total_lines, len(disk_lines)
        assert disk_lines[0] == f"line 000 {long_suffix}"
        assert disk_lines[-1] == f"line {total_lines - 1:03d} {long_suffix}"
        lib.destroy()

        # Fresh instance discovers the latest log on disk
        lib2 = tinydvd_library.TinyDVDLibrary(lib_dir)
        try:
            res2 = lib2.read_import_log()
            assert res2 is not None and res2[0] == fname
        finally:
            lib2.destroy()

        # Pruning keeps at most IMPORT_LOG_KEEP files
        os.makedirs(logs_dir, exist_ok=True)
        for i in range(tinydvd_library.IMPORT_LOG_KEEP + 5):
            p = os.path.join(logs_dir, f"import-20260101-0000{i:02d}-old.log")
            with open(p, "w", encoding="utf-8") as f:
                f.write("old\n")
            os.utime(p, (1700000000 + i, 1700000000 + i))
        tinydvd_library._prune_old_import_logs(logs_dir, tinydvd_library.IMPORT_LOG_KEEP)
        remaining = [f for f in os.listdir(logs_dir) if f.startswith("import-") and f.endswith(".log")]
        assert len(remaining) == tinydvd_library.IMPORT_LOG_KEEP, len(remaining)
    finally:
        tinydvd_library.import_logs_dir = orig_logs_dir
    print("  - per-VTS failure survival, -f mpeg leading zeroes, full log persistence & pruning: OK")


def main() -> int:
    print("=== Damaged disc recovery tests ===")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ERROR: ffmpeg and ffprobe are required")
        return 1
    with tempfile.TemporaryDirectory() as tmpdir:
        test_title_zero_hole(tmpdir)
        test_segmented_videoless_segment(tmpdir)
        test_ifo_bup_fallback(tmpdir)
        test_all_zero_vts_skipped_and_rip_warnings(tmpdir)
        test_libdvdread_ripper(tmpdir)
        test_empty_drive_detection(tmpdir)
        test_cancel_during_c_call_and_sigkill_escalation()
        test_damaged_ranges_logging_and_metadata(tmpdir)
        test_rip_backoff_ejection_and_nonblocking_status(tmpdir)
        test_per_vts_encode_failure_preserves_good_vts_and_full_log(tmpdir)
    print("All damaged disc recovery tests passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
