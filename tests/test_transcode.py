#!/usr/bin/env python3
"""
Integration test for tinydvd transcoder and packager.
Validates:
1. Sector reading, NV_PCK parsing, and keyframe discovery.
2. Binary descriptor packing in Python and interoperability with C parser.
3. Collapsing of multiple video sectors per VOBU into a single mvob_video_ref_t sector.
4. Synthetic mvob_video_ref_t injection for still-frame hold VOBUs with 0 raw video sectors.
5. Verbatim preservation of NV_PCK and SPU sectors (and optional audio preservation).
"""

import contextlib
import importlib
import io
import os
import shutil
import sys
import tempfile
import struct
import subprocess

SECTOR_SIZE = 2048


def build_pack_header(scr=0):
    buf = bytearray(14)
    buf[0:4] = b"\x00\x00\x01\xba"
    buf[4:13] = b"\x44\x00\x04\x00\x04\x01\x01\x89\xc3"
    buf[13] = 0xF8  # stuffing = 0
    return bytes(buf)


def build_nv_pck(s_ptm, e_ptm, vob_id=1, c_id=1):
    buf = bytearray(SECTOR_SIZE)
    buf[0:14] = build_pack_header()
    # System header
    buf[14:18] = b"\x00\x00\x01\xbb"
    buf[18:20] = b"\x00\x12"  # 18 bytes
    # PCI PES packet at offset 38
    buf[38:42] = b"\x00\x00\x01\xbf"
    buf[42:44] = struct.pack(">H", 980)  # len
    buf[44] = 0x00  # PCI substream
    # pci_gi: offset 57..61 is vobu_s_ptm, 61..65 is vobu_e_ptm
    buf[57:61] = struct.pack(">I", s_ptm)
    buf[61:65] = struct.pack(">I", e_ptm)
    # DSI PES packet at offset 1024
    buf[1024:1028] = b"\x00\x00\x01\xbf"
    buf[1028:1030] = struct.pack(">H", 1018)
    buf[1030] = 0x01  # DSI substream
    buf[1055:1057] = struct.pack(">H", vob_id)
    buf[1058] = c_id
    return bytes(buf)


def build_video_sector(payload_pattern=0xAA):
    buf = bytearray(SECTOR_SIZE)
    buf[0:14] = build_pack_header()
    # PES video packet
    buf[14:18] = b"\x00\x00\x01\xe0"
    buf[18:20] = struct.pack(">H", SECTOR_SIZE - 20)
    buf[20] = 0x80
    buf[21] = 0x80  # PTS present
    buf[22] = 0x05  # header data len 5
    buf[23:28] = b"\x21\x00\x01\x00\x01"  # PTS
    # Payload starts at 28
    buf[28:] = bytes([payload_pattern]) * (SECTOR_SIZE - 28)
    return bytes(buf)


def build_audio_sector(substream=0x80):
    buf = bytearray(SECTOR_SIZE)
    buf[0:14] = build_pack_header()
    # Private Stream 1 (AC-3 / DTS)
    buf[14:18] = b"\x00\x00\x01\xbd"
    buf[18:20] = struct.pack(">H", SECTOR_SIZE - 20)
    buf[20] = 0x80
    buf[21] = 0x00
    buf[22] = 0x00
    buf[23] = substream  # AC-3 audio stream 0
    buf[24:] = b"\x0B\x77" * ((SECTOR_SIZE - 24) // 2)  # AC-3 syncword
    return bytes(buf)


def build_spu_sector(substream=0x20):
    buf = bytearray(SECTOR_SIZE)
    buf[0:14] = build_pack_header()
    # Private Stream 1 (SPU)
    buf[14:18] = b"\x00\x00\x01\xbd"
    buf[18:20] = struct.pack(">H", SECTOR_SIZE - 20)
    buf[20] = 0x80
    buf[21] = 0x00
    buf[22] = 0x00
    buf[23] = substream  # SPU stream 0
    buf[24:] = b"\x55" * (SECTOR_SIZE - 24)
    return bytes(buf)


sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
transcoder = importlib.import_module("convert-to-tinydvd")


def main():
    print("=== Running convert-to-tinydvd Integration Test ===")

    with tempfile.TemporaryDirectory() as tmpdir:
        input_dir = os.path.join(tmpdir, "in")
        output_dir = os.path.join(tmpdir, "out")
        os.makedirs(input_dir)

        # Create dummy IFO files
        with open(os.path.join(input_dir, "VIDEO_TS.IFO"), "wb") as f:
            f.write(b"DVDVIDEO-VMG" + b"\x00" * 2036)
        with open(os.path.join(input_dir, "VTS_01_0.IFO"), "wb") as f:
            f.write(b"DVDVIDEO-VTS" + b"\x00" * 2036)

        # Create synthetic VTS_01_1.VOB with 3 VOBUs:
        # VOBU 0: 1 NV_PCK + 5 video sectors + 2 audio sectors + 1 SPU sector
        # VOBU 1: 1 NV_PCK + 3 video sectors + 1 audio sector
        # VOBU 2 (still hold in VOB_ID 2): 1 NV_PCK + 0 video sectors + 1 SPU sector
        vob_path = os.path.join(input_dir, "VTS_01_1.VOB")
        nv1 = build_nv_pck(s_ptm=0, e_ptm=45000, vob_id=1, c_id=1)      # 0.0s to 0.5s
        v1 = build_video_sector(payload_pattern=0x11)
        a1 = build_audio_sector(substream=0x80)
        s1 = build_spu_sector(substream=0x20)
        nv2 = build_nv_pck(s_ptm=45000, e_ptm=90000, vob_id=1, c_id=1)  # 0.5s to 1.0s
        v2 = build_video_sector(payload_pattern=0x22)
        nv3 = build_nv_pck(s_ptm=0, e_ptm=45000, vob_id=2, c_id=1)      # 1.0s to 1.5s (new VOB_ID)

        with open(vob_path, "wb") as f:
            # VOBU 0 (9 sectors total)
            f.write(nv1)
            for _ in range(5):
                f.write(v1)
            f.write(a1)
            f.write(a1)
            f.write(s1)
            # VOBU 1 (5 sectors total)
            f.write(nv2)
            for _ in range(3):
                f.write(v2)
            f.write(a1)
            # VOBU 2 (2 sectors total, 0 video sectors)
            f.write(nv3)
            f.write(s1)


        # Test scan
        vobus, keyframes, segments = transcoder.scan_vts_vobus([vob_path], fps=29.97, return_segments=True)
        assert len(vobus) == 3, f"Expected 3 VOBUs, got {len(vobus)}"
        assert len(segments) == 2, f"Expected 2 VOB_ID segments, got {len(segments)}"
        assert keyframes == [0, 15, 30], f"Expected keyframes [0, 15, 30], got {keyframes}"
        assert vobus[2]["pts_nanos"] == int(1.0 * 1e9), f"Expected VOBU 2 pts_nanos=1e9, got {vobus[2]['pts_nanos']}"
        print("VOBU and VOB_ID segment scanning: OK")

        # Test qpfile generation
        qpfile = os.path.join(tmpdir, "keyframes.txt")
        transcoder.generate_qpfile(keyframes, qpfile)
        with open(qpfile) as f:
            content = f.read().strip().splitlines()
        assert content == ["0 I -1", "15 I -1", "30 I -1"], f"Unexpected qpfile: {content}"
        print("qpfile emission: OK")

        # Test compact MVOB emission (default keep_audio=False)
        os.makedirs(output_dir, exist_ok=True)
        transcoder.emit_mvob_files([vob_path], vts_id=1, vobus=vobus, output_dir=output_dir)

        out_mvob = os.path.join(output_dir, "VTS_01_1.mvob")
        assert os.path.exists(out_mvob), "Output .mvob missing"
        assert not os.path.lexists(os.path.join(output_dir, "VTS_01_1.VOB")), "a VOB name must not point at the .mvob"
        orig_size = os.path.getsize(vob_path)
        mvob_size = os.path.getsize(out_mvob)
        # Original had 16 sectors; compact .mvob must have:
        # VOBU 0: nv1 + v1_ref + s1 (3 sectors)
        # VOBU 1: nv2 + v2_ref (2 sectors)
        # VOBU 2: nv3 + s1 + v3_dummy_ref (3 sectors)
        # Total = 8 sectors (half the size even on a tiny synthetic stream)
        assert mvob_size == 8 * SECTOR_SIZE, f"Expected 8 sectors ({8*SECTOR_SIZE}B), got {mvob_size}B (orig {orig_size}B)"
        print("Compact MVOB size reduction & multi-video-sector collapsing: OK")

        # Verify sectors in emitted .mvob
        with open(out_mvob, "rb") as f:
            sec_nv1 = f.read(SECTOR_SIZE)
            sec_v1 = f.read(SECTOR_SIZE)
            sec_s1 = f.read(SECTOR_SIZE)
            sec_nv2 = f.read(SECTOR_SIZE)
            sec_v2 = f.read(SECTOR_SIZE)
            sec_nv3 = f.read(SECTOR_SIZE)
            sec_s3 = f.read(SECTOR_SIZE)
            sec_v3 = f.read(SECTOR_SIZE)

        assert sec_nv1 == nv1, "NV_PCK 1 modified"
        assert sec_s1 == s1, "SPU sector 1 modified"
        assert sec_nv2 == nv2, "NV_PCK 2 modified"
        assert sec_nv3 == nv3, "NV_PCK 3 modified"
        assert sec_s3 == s1, "SPU sector 3 modified"
        print("NV_PCK and SPU sector verbatim preservation: OK")

        # Video sector 1: payload at offset 28
        ref1 = sec_v1[28:28 + 40]
        magic, ver, vts, idx, pts, dur, is_idr, _ = transcoder.MVOB_STRUCT.unpack(ref1)
        assert (magic, ver, vts, idx, pts, is_idr) == (transcoder.MVOB_MAGIC, 1, 1, 0, 0, 1)
        assert sec_v1[28 + 40:] == b"\x00" * (SECTOR_SIZE - 68)

        # Video sector 2: payload at offset 28
        ref2 = sec_v2[28:28 + 40]
        magic, ver, vts, idx, pts, dur, is_idr, _ = transcoder.MVOB_STRUCT.unpack(ref2)
        assert (magic, ver, vts, idx, pts, is_idr) == (transcoder.MVOB_MAGIC, 1, 1, 1, int(0.5 * 1e9), 1)

        # Video sector 3 (synthetic dummy video sector for 0-video-sector VOBU): payload at offset 23
        ref3 = sec_v3[23:23 + 40]
        magic, ver, vts, idx, pts, dur, is_idr, _ = transcoder.MVOB_STRUCT.unpack(ref3)
        assert (magic, ver, vts, idx, pts, is_idr) == (transcoder.MVOB_MAGIC, 1, 1, 2, int(1.0 * 1e9), 1)
        print("Video reference descriptors (hollowed & synthetic): OK")

        # Test single-file .tdvd archive packaging (ZIP_STORED)
        transcoder.copy_ifo_and_bup(input_dir, output_dir)
        for name in ("VTS_01_VIDEO.mp4", "VTS_01_AUDIO_1.mp4"):
            with open(os.path.join(output_dir, name), "wb") as f:
                f.write(b"\x00\x00\x00\x08ftyp" + b"\x00" * 4096)
        # A leftover encode from a failed run must never be packaged
        with open(os.path.join(output_dir, ".work_VTS_01_VIDEO.mkv"), "wb") as f:
            f.write(b"\x1a\x45\xdf\xa3")
        tdvd_file = os.path.join(tmpdir, "test_movie.tdvd")
        transcoder.package_tdvd_archive(output_dir, tdvd_file)
        assert os.path.exists(tdvd_file), ".tdvd archive not created"
        import zipfile
        with zipfile.ZipFile(tdvd_file, "r") as zf:
            names = zf.namelist()
            assert "VIDEO_TS.IFO" in names and "VTS_01_1.mvob" in names and "VTS_01_VIDEO.mp4" in names
            assert "VTS_01_AUDIO_1.mp4" in names and not any(n.startswith(".") for n in names), names
            for info in zf.infolist():
                assert info.compress_type == zipfile.ZIP_STORED, f"Expected ZIP_STORED (0), got {info.compress_type}"
        print("Single-file .tdvd (ZIP_STORED) packaging: OK")

        # The importer's temporary rip is deleted before packaging; nothing else is
        rip = os.path.join(tmpdir, ".tdvd_rip_x", "DISC")
        os.makedirs(os.path.join(rip, "VIDEO_TS"))
        transcoder._delete_temporary_rip(rip)
        assert not os.path.exists(rip), "temporary rip not deleted"
        transcoder._delete_temporary_rip(input_dir)
        assert os.path.isdir(input_dir), "deleted a folder that isn't a temporary rip"
        print("Temporary rip deleted before packaging, other sources never: OK")

    test_audio_streams()
    test_multi_vob_segmentation()
    test_progress_reporting()

    print("\nAll Transcoder integration tests passed successfully!")


def test_audio_streams():
    """Audio tracks follow the DVD's stream numbers, as the IFO declares them."""
    with tempfile.TemporaryDirectory() as d:
        ifo = os.path.join(d, "VTS_01_0.IFO")
        data = bytearray(SECTOR_SIZE)
        data[:12] = b"DVDVIDEO-VTS"
        # Title: 3 streams, AC-3, MPEG-1, LPCM; menu: 1 stream, AC-3
        struct.pack_into(">H", data, 0x202, 3)
        data[0x204] = 0 << 5
        data[0x20C] = 2 << 5
        data[0x214] = 4 << 5
        struct.pack_into(">H", data, 0x102, 1)
        with open(ifo, "wb") as f:
            f.write(data)
        assert transcoder.dvd_audio_stream_ids(d, "VTS_01_0.IFO", 0x202) == [0x80, 0x1C1, 0xA2]
        assert transcoder.dvd_audio_stream_ids(d, "VTS_01_0.IFO", 0x102) == [0x80]
        assert transcoder.dvd_audio_stream_ids(d, "VTS_09_0.IFO", 0x202) is None
    # Declared order wins over the order found in the VOB; unreadable IFO: stream number order
    assert transcoder.audio_track_ids([0x80, 0x81], [0x81, 0x80]) == [0x80, 0x81]
    assert transcoder.audio_track_ids(None, [0x82, 0x80]) == [0x80, 0x82]
    print("Audio tracks in DVD stream order: OK")


def _ffprobe_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        text=True, stdin=subprocess.DEVNULL
    ).strip()
    return float(out)


def test_multi_vob_segmentation():
    """Multi-VOB chunks, needs_segmented_transcode heuristics, and PTS-reset duration preservation."""
    with tempfile.TemporaryDirectory() as d:
        dummy_vob = os.path.join(d, "big.VOB")
        with open(dummy_vob, "wb") as f:
            f.truncate(6 * 1024 * 1024)
        # Single segment >5MB or trailing-still 3-segment film stays on full-length title path
        assert not transcoder.needs_segmented_transcode([dummy_vob], [{"vobu_count": 100, "pts_reset": False}], False)
        dune_like = [
            {"vobu_count": 16, "pts_reset": False},
            {"vobu_count": 18000, "pts_reset": True},
            {"vobu_count": 1, "pts_reset": False},
        ]
        assert not transcoder.needs_segmented_transcode([dummy_vob], dune_like, False)
        # >=3 PTS resets or interior 1-VOBU still triggers segmented encode
        interior_still = [
            {"vobu_count": 20, "pts_reset": False},
            {"vobu_count": 1, "pts_reset": True},
            {"vobu_count": 20, "pts_reset": True},
        ]
        assert transcoder.needs_segmented_transcode([dummy_vob], interior_still, False)
        many_resets = [{"vobu_count": 10, "pts_reset": i > 0} for i in range(4)]
        assert transcoder.needs_segmented_transcode([dummy_vob], many_resets, False)

        # Multi-file chunks tracking when a VOB_ID spans two VOB files without reset
        v1 = os.path.join(d, "VTS_01_1.VOB")
        v2 = os.path.join(d, "VTS_01_2.VOB")
        with open(v1, "wb") as f:
            f.write(build_nv_pck(25257, 70257, vob_id=1, c_id=1))
            f.write(build_video_sector())
        with open(v2, "wb") as f:
            f.write(build_nv_pck(70257, 115257, vob_id=1, c_id=2))
            f.write(build_video_sector())
        vobus, _, segs = transcoder.scan_vts_vobus([v1, v2], fps=29.97, return_segments=True)
        assert len(vobus) == 2 and len(segs) == 1
        assert len(segs[0]["chunks"]) == 2
        assert segs[0]["chunks"][0][0] == v1 and segs[0]["chunks"][1][0] == v2

        # Real ffmpeg multi-segment encode with 4 PTS resets back to 0.281s:
        # total MP4 duration must match ~4.0s instead of truncating at 1.0s
        reset_vob = os.path.join(d, "reset_title.VOB")
        parts = []
        for idx in range(4):
            mpg = os.path.join(d, f"part_{idx}.mpg")
            subprocess.run([
                "ffmpeg", "-v", "error", "-nostdin", "-y",
                "-f", "lavfi", "-i", "color=c=blue:s=720x480:r=30000/1001:d=1.0",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                "-t", "1.0", "-target", "ntsc-dvd", "-ac", "2", mpg
            ], check=True)
            with open(mpg, "rb") as f:
                raw = bytearray(f.read())
            nv_offs = [
                off for off in range(0, len(raw) - 2047, 2048)
                if transcoder.is_nv_pck(bytes(memoryview(raw)[off:off + 2048]))
            ]
            assert nv_offs, "ffmpeg ntsc-dvd emitted no NV_PCKs"
            step_ptm = 90000 // len(nv_offs)
            for k, off in enumerate(nv_offs):
                s_ptm = 25257 + k * step_ptm
                e_ptm = 25257 + (k + 1) * step_ptm
                struct.pack_into(">II", raw, off + 57, s_ptm, e_ptm)
                struct.pack_into(">H", raw, off + 1055, idx + 1)
                raw[off + 1058] = 1
            parts.append(bytes(raw))
        with open(reset_vob, "wb") as f:
            for p in parts:
                f.write(p)
        vobus, _, segs = transcoder.scan_vts_vobus([reset_vob], fps=29.97, return_segments=True)
        assert len(segs) == 4
        assert sum(1 for s in segs[1:] if s.get("pts_reset")) == 3
        work = transcoder.work_path(d, "VTS_01_VIDEO.mp4")
        seg_out, seg_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(seg_out), contextlib.redirect_stderr(seg_err):
            transcoder.transcode_video([reset_vob], None, work, crf=30, preset="veryfast", segments=segs, is_menu=False, audio_ids=[0x80])
        seg_logs = seg_out.getvalue()
        assert "[progress] " in seg_logs and "frame=" not in seg_logs and "frame=" not in seg_err.getvalue(), (
            f"Unexpected segmented transcode logs: {seg_logs!r} / {seg_err.getvalue()!r}"
        )
        transcoder.finish_video(work, d, "VTS_01_VIDEO.mp4")
        dur = _ffprobe_duration(os.path.join(d, "VTS_01_VIDEO.mp4"))
        assert 3.85 <= dur <= 4.15, f"Expected ~4.0s duration after 3 PTS resets, got {dur:.3f}s"
        print(f"Multi-VOB PTS-reset segmentation & full duration ({dur:.2f}s): OK")


def test_progress_reporting():
    """Percentage formatting, byte-weighted multi-VTS tracking, and quiet ffmpeg progress."""
    assert transcoder._format_duration(0) == "0:00"
    assert transcoder._format_duration(59) == "0:59"
    assert transcoder._format_duration(65) == "1:05"
    assert transcoder._format_duration(3661) == "1:01:01"

    assert transcoder._parse_ffmpeg_time_us({"out_time_us": "1500000", "out_time": "00:00:01.500000"}) == 1.5
    assert transcoder._parse_ffmpeg_time_us({"out_time_us": "N/A", "out_time": "01:02:03.5"}) == 3723.5
    assert transcoder._parse_ffmpeg_time_us({"out_time_us": "-10"}) is None
    assert transcoder._parse_ffmpeg_time_us({"out_time_us": "N/A", "out_time": "N/A"}) is None

    assert transcoder._format_ffmpeg_speed("6.28x") == "6.3x"
    assert transcoder._format_ffmpeg_speed("12.4x") == "12x"
    assert transcoder._format_ffmpeg_speed("N/A") == ""
    assert transcoder._format_ffmpeg_speed("0.01x") == ""

    s1 = io.StringIO()
    t1 = transcoder._ProgressTracker(total_bytes=1000, video_count=1, stream=s1, is_tty=False)
    t1.report("VTS_01", 1000, 60.0, 120.0, speed="6.3x", force=True)
    assert s1.getvalue().strip() == "[progress] 50.0% | Encoding VTS_01: 50.0% (1:00/2:00, 6.3x)", s1.getvalue()
    s1_frac = io.StringIO()
    t1_frac = transcoder._ProgressTracker(total_bytes=1000, video_count=1, stream=s1_frac, is_tty=False)
    t1_frac.report("VTS_01", 1000, 41.5, 120.0, speed="6.3x", force=True)
    assert s1_frac.getvalue().strip() == "[progress] 34.5% | Encoding VTS_01: 34.5% (0:42/2:00, 6.3x)", s1_frac.getvalue()

    s2 = io.StringIO()
    t2 = transcoder._ProgressTracker(total_bytes=2000, video_count=2, stream=s2, is_tty=False)
    t2.report("VTS_01", 1000, 50.0, 100.0, force=True)
    t2.finish_unit(1000)
    t2.report("VTS_02", 1000, 100.0, 100.0, force=True)
    lines = s2.getvalue().splitlines()
    assert lines[0].startswith("[progress] 25.0% | Encoding 25.0% - VTS_01 50.0%"), lines
    assert lines[1].startswith("[progress] 99.9% | "), lines

    with tempfile.TemporaryDirectory() as d:
        mpg1 = os.path.join(d, "part1.mpg")
        mpg2 = os.path.join(d, "part2.mpg")
        subprocess.run([
            "ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", "color=c=green:s=720x480:r=30000/1001:d=1.0",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", "1.0", "-target", "ntsc-dvd", "-ac", "2", mpg1
        ], check=True)
        shutil.copyfile(mpg1, mpg2)
        work = transcoder.work_path(d, "VTS_01_VIDEO.mp4")
        segs = [{"duration_sec": 2.0, "base_time_sec": 0.0, "vobu_count": 2, "pts_reset": False}]
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            transcoder.transcode_video([mpg1, mpg2], None, work, crf=30, preset="veryfast", segments=segs, is_menu=False, audio_ids=[0x80])
        logs = out_buf.getvalue()
        errs = err_buf.getvalue()
        assert "[progress] " in logs and "frame=" not in logs and "frame=" not in errs, f"Unexpected full-title logs: {logs!r} / {errs!r}"
        assert "[transcode] Encoded work_VTS_01_VIDEO" in logs, logs
    print("Progress formatting, tracking, and quiet ffmpeg output: OK")


if __name__ == "__main__":
    main()
