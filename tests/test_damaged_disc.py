#!/usr/bin/env python3
"""
Tests for scratched-DVD recovery, dvdbackup error tracking, BUP fallback,
and converter resilience on zero-padded/corrupted synthetic media.
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, HERE)
sys.path.insert(0, SCRIPTS)

import av_sync  # noqa: E402
import tinydvd_library  # noqa: E402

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


def test_dvdbackup_report_and_recovery(tmpdir: str) -> None:
    print("Test 5: DvdBackupReport, partial-rip recovery, and mount IFO rescue")

    # 5a. DvdBackupReport parsing
    rep = tinydvd_library.DvdBackupReport()
    for line in (
        "Error reading VTS_01_2.VOB at block 12345, read error returned",
        "padding 512 blocks",
        "Error reading VTS_01_2.VOB at block 13000",
        "padding single block",
        "Error reading IFO for title set 2",
        "Mirror of Title set 2 failed",
    ):
        rep.record_line(line)

    assert rep.padded_blocks_by_file == {"VTS_01_2.VOB": 513}, rep.padded_blocks_by_file
    assert rep.read_errors_by_file == {"VTS_01_2.VOB": 2}, rep.read_errors_by_file
    assert rep.failed_title_sets == [2], rep.failed_title_sets
    assert rep.total_padded_blocks() == 513
    assert rep.has_warnings()
    wlines = rep.warning_lines()
    assert any("513 unreadable sectors" in w and "VTS_01_2.VOB" in w for w in wlines), wlines
    assert any("Title set 2" in w for w in wlines), wlines
    summary = rep.short_summary()
    assert "skipped title set 2" in summary and "513 sectors" in summary, summary
    assert len(summary) <= 220

    # 5b. Partial-rip recovery with a fake dvdbackup script
    fake_bin = os.path.join(tmpdir, "fake_dvdbackup")
    vmg_bytes = _make_ifo(b"DVDVIDEO-VMG", num_vts=3)
    vts_bytes = _make_ifo(b"DVDVIDEO-VTS")
    with open(fake_bin, "w", encoding="utf-8") as f:
        f.write(f"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
out_dir = args[args.index("-o") + 1]
disc_dir = os.path.join(out_dir, "TEST_DISC", "VIDEO_TS")
os.makedirs(disc_dir, exist_ok=True)
if "-M" in args:
    open(os.path.join(disc_dir, "VIDEO_TS.IFO"), "wb").write({vmg_bytes!r})
    open(os.path.join(disc_dir, "VIDEO_TS.BUP"), "wb").write({vmg_bytes!r})
    open(os.path.join(disc_dir, "VTS_01_0.IFO"), "wb").write({vts_bytes!r})
    open(os.path.join(disc_dir, "VTS_01_1.VOB"), "wb").write(b"V" * 4096)
    # Leave a broken 0-byte IFO for VTS_02
    open(os.path.join(disc_dir, "VTS_02_0.IFO"), "wb").write(b"")
    print("Error reading IFO for title set 2", file=sys.stderr)
    print("Mirror of Title set 2 failed", file=sys.stderr)
    sys.exit(1)
if "-T" in args:
    t = int(args[args.index("-T") + 1])
    if t == 3:
        open(os.path.join(disc_dir, "VTS_03_0.IFO"), "wb").write({vts_bytes!r})
        open(os.path.join(disc_dir, "VTS_03_1.VOB"), "wb").write(b"W" * 4096)
        sys.exit(0)
sys.exit(1)
""")
    os.chmod(fake_bin, os.stat(fake_bin).st_mode | stat.S_IXUSR)

    lib_dir = os.path.join(tmpdir, "lib")
    os.makedirs(lib_dir)
    lib = tinydvd_library.TinyDVDLibrary(lib_dir)
    try:
        rip_tmp = os.path.join(tmpdir, "rip_a")
        os.makedirs(rip_tmp)
        rep_a = tinydvd_library.DvdBackupReport()

        def on_line_a(s: str) -> None:
            rep_a.record_line(s)

        rip_dir = lib._run_dvdbackup_with_recovery(fake_bin, "/dev/nonexistent", rip_tmp, "TEST_DISC", on_line_a, rep_a)
        vts_dir = os.path.join(rip_dir, "VIDEO_TS")
        assert os.path.isfile(os.path.join(vts_dir, "VTS_01_1.VOB"))
        assert os.path.isfile(os.path.join(vts_dir, "VTS_03_1.VOB"))
        assert not os.path.exists(os.path.join(vts_dir, "VTS_02_0.IFO")), "broken 0-byte VTS_02_0.IFO should be removed"
        assert rep_a.failed_title_sets == [2], rep_a.failed_title_sets

        # 5c. Complete failure raises RuntimeError mentioning scratched/unreadable
        fail_bin = os.path.join(tmpdir, "fail_dvdbackup")
        with open(fail_bin, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\nimport sys\nprint('Mirror of DVD failed', file=sys.stderr)\nsys.exit(1)\n")
        os.chmod(fail_bin, os.stat(fail_bin).st_mode | stat.S_IXUSR)
        rip_tmp_b = os.path.join(tmpdir, "rip_b")
        os.makedirs(rip_tmp_b)
        rep_b = tinydvd_library.DvdBackupReport()
        raised = False
        try:
            lib._run_dvdbackup_with_recovery(fail_bin, "/dev/nonexistent", rip_tmp_b, "BAD_DISC", rep_b.record_line, rep_b)
        except RuntimeError as exc:
            msg = str(exc).lower()
            assert "scratched" in msg or "unreadable" in msg, f"unexpected error: {exc}"
            raised = True
        assert raised, "expected RuntimeError on total rip failure"
    finally:
        lib.destroy()

    # 5d. _rescue_ifos_from_mount
    fake_mount = os.path.join(tmpdir, "mount")
    os.makedirs(os.path.join(fake_mount, "VIDEO_TS"))
    with open(os.path.join(fake_mount, "VIDEO_TS", "VIDEO_TS.BUP"), "wb") as f:
        f.write(vmg_bytes)
    with open(os.path.join(fake_mount, "VIDEO_TS", "VTS_01_0.BUP"), "wb") as f:
        f.write(vts_bytes)
    target_vts = os.path.join(tmpdir, "rescue_vts")
    os.makedirs(target_vts)
    with open(os.path.join(target_vts, "VTS_01_0.IFO"), "wb") as f:
        f.write(b"\x00" * SECTOR_SIZE)
    rep_c = tinydvd_library.DvdBackupReport()
    rescued = tinydvd_library._rescue_ifos_from_mount(fake_mount, target_vts, rep_c)
    assert rescued == ["VIDEO_TS.IFO", "VTS_01_0.IFO"], rescued
    assert open(os.path.join(target_vts, "VIDEO_TS.IFO"), "rb").read() == vmg_bytes
    assert open(os.path.join(target_vts, "VTS_01_0.IFO"), "rb").read() == vts_bytes
    assert rep_c.rescued_ifos == ["VIDEO_TS.IFO", "VTS_01_0.IFO"]
    print("  - DvdBackupReport, -T recovery, fatal failure error, and mount BUP rescue: OK")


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
        test_dvdbackup_report_and_recovery(tmpdir)
    print("All damaged disc recovery tests passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
