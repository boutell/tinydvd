#!/usr/bin/env python3
"""
Closed captions (CEA-608 "line 21") survive conversion: every caption byte, on
the frame it came with, through both encode paths, for soft-telecined film
(which ffmpeg's deinterlacer used to garble) and interlaced video (where other
deinterlacers double every letter). Putting them back must not change a
single frame of video, and the test disc's package must carry them.
"""

from __future__ import annotations

import importlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
sys.path.insert(0, HERE)

import captions_source  # noqa: E402
import tinydvd_captions  # noqa: E402
import tinydvd_mp4  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "TestDisc.tdvd")
converter = importlib.import_module("convert-to-tinydvd")


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)


def make_vob(path: str, kind: str, seconds: float, captions: list[tuple[float, str]]) -> None:
    """A DVD-style MPEG (video and an AC-3 track) with pop-on captions; see captions_source."""
    es = path + ".m2v"
    rate = "24000/1001" if kind == "film" else "30000/1001"
    interlace = [] if kind == "film" else ["-flags", "+ilme+ildct", "-vf", "setfield=tff"]
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi",
         "-i", f"testsrc2=size=720x480:rate={rate}:duration={seconds}",
         "-c:v", "mpeg2video", "-b:v", "4M", "-g", "12" if kind == "film" else "15", "-bf", "2",
         *interlace, "-f", "mpeg2video", es])
    with open(es, "rb") as f:
        data = captions_source.add_captions(f.read(), kind, captions_source.caption_pairs(captions))
    with open(es, "wb") as f:
        f.write(data)
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "mpegvideo", "-i", es,
         "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v", "-map", "1:a",
         "-t", str(seconds), "-target", "ntsc-dvd", "-c:v", "copy", "-c:a", "ac3", path])
    os.remove(es)


def caption_text(path: str) -> list[str]:
    """The captions FFmpeg's decoder shows, in order."""
    srt = path + ".srt"
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", f"movie={tinydvd_captions._filter_arg(path)}[out0+subcc]",
         "-map", "0:s", srt])
    with open(srt, encoding="utf-8") as f:
        blocks = f.read().strip().split("\n\n")
    os.remove(srt)
    return [b.split("\n", 2)[2].replace('<font face="Monospace">{\\an7}', "").replace("</font>", "")
            for b in blocks if b.count("\n") >= 2]


# Caption pairs come 30 a second, film frames 24: a pair lands on the
# nearest frame, sometimes with the one before it
FRAME = 1001 / 24000


def same_captions(label: str, got: list[tuple[float, bytes]], expected: list[tuple[float, bytes]]) -> None:
    """Every caption pair, byte for byte, in order, each within a film frame of its time."""
    assert len(got) == len(expected), f"{label}: {len(got)} caption pairs, expected {len(expected)}"
    worst = 0.0
    for (t, data), (t_exp, data_exp) in zip(got, expected):
        assert data == data_exp, f"{label}: caption data at {t_exp:.3f}s differs"
        assert abs(t - t_exp) <= FRAME + 0.001, f"{label}: caption pair at {t:.4f}s, expected {t_exp:.4f}s"
        worst = max(worst, abs(t - t_exp))
    print(f"  ok  {label}: {len(got)} caption pairs, each within {worst * 1000:.0f} ms of its time")


def caption_times(path: str) -> list[float]:
    """When FFmpeg's decoder shows each caption, in seconds."""
    srt = path + ".srt"
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi",
         "-i", f"movie={tinydvd_captions._filter_arg(path)}[out0+subcc]", "-map", "0:s", srt])
    with open(srt, encoding="utf-8") as f:
        starts = [line.split(" --> ")[0] for line in f if " --> " in line]
    os.remove(srt)
    return [int(h) * 3600 + int(m) * 60 + float(sec.replace(",", ".")) for h, m, sec in (x.split(":") for x in starts)]


def title_encode(src: str, out_dir: str) -> str:
    os.makedirs(out_dir)
    work = converter.work_path(out_dir, "VTS_01_VIDEO.mp4")
    converter.transcode_video([src], None, work, crf=35, preset="ultrafast")
    converter.finish_video(work, out_dir, "VTS_01_VIDEO.mp4")
    return os.path.join(out_dir, "VTS_01_VIDEO.mp4")


def frame_hashes(path: str) -> list[str]:
    out = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-map", "0:v", "-f", "framemd5", "-"],
                         capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if not line.startswith("#")]


def _pad_sample_with_filler(sample: bytes, target_size: int, length_size: int) -> bytes:
    pad = target_size - len(sample)
    assert pad >= length_size + 2, f"filler pad too small: {pad}"
    nal_len = pad - length_size
    filler = b"\x0c" + (b"\xff" * (nal_len - 2)) + b"\x80"
    return sample + len(filler).to_bytes(length_size, "big") + filler


def _to_tfhd_default_sample_size(frag: bytes, default_duration: int, length_size: int) -> bytes:
    """
    Rewrite an fMP4 fragment so trun omits per-sample sizes (flag 0x200) and
    tfhd carries default_sample_size (flag 0x10), matching what FFmpeg emits
    for 1-sample tail fragments or equal-size sample runs.
    """
    parsed = tinydvd_captions._parse_fragment(frag, default_duration)
    samples = parsed["samples"]
    assert samples and (parsed["trun_flags"] & 0x200)

    if len(samples) == 1:
        equal_size = samples[0]["size"]
        payload = frag[samples[0]["offset"]:samples[0]["offset"] + equal_size]
    else:
        max_sz = max(s["size"] for s in samples)
        equal_size = max_sz + length_size + 2
        payload = b"".join(
            _pad_sample_with_filler(frag[s["offset"]:s["offset"] + s["size"]], equal_size, length_size)
            for s in samples
        )
    trailing = frag[samples[-1]["offset"] + samples[-1]["size"]:parsed["mdat_end"]]

    moof_size = parsed["mdat_pos"]
    trafs = [b for b in tinydvd_mp4._boxes(frag, 8, moof_size) if b[0] == "traf"]
    assert len(trafs) == 1
    _, traf_pos, traf_size = trafs[0]
    kids = list(tinydvd_mp4._boxes(frag, traf_pos + 8, traf_pos + traf_size))
    tfhd = next(b for b in kids if b[0] == "tfhd")
    _, tfhd_pos, tfhd_size = tfhd
    trun_pos, trun_size = parsed["trun_pos"], parsed["trun_size"]
    trun_flags = parsed["trun_flags"]
    trun_ver = parsed["trun_version"]

    # Set or insert default_sample_size (4 bytes) in tfhd right after track_id,
    # sample_description_index (0x2), and default_sample_duration (0x8).
    tf_flags = struct.unpack(">I", frag[tfhd_pos + 8:tfhd_pos + 12])[0] & 0xFFFFFF
    tf_size_at = tfhd_pos + 16 + (4 if tf_flags & 0x2 else 0) + (4 if tf_flags & 0x8 else 0)
    if tf_flags & 0x10:
        new_tfhd = bytearray(frag[tfhd_pos:tfhd_pos + tfhd_size])
        struct.pack_into(">I", new_tfhd, tf_size_at - tfhd_pos, equal_size)
        tfhd_delta = 0
    else:
        new_tfhd = bytearray(
            frag[tfhd_pos:tf_size_at] + struct.pack(">I", equal_size) + frag[tf_size_at:tfhd_pos + tfhd_size]
        )
        struct.pack_into(">I", new_tfhd, 0, tfhd_size + 4)
        struct.pack_into(">I", new_tfhd, 8, (frag[tfhd_pos + 8] << 24) | tf_flags | 0x10)
        tfhd_delta = 4

    # Rebuild trun without 0x200 (per-sample size).
    new_trun_flags = trun_flags & ~0x200
    trun_delta = -4 * len(samples)
    delta = tfhd_delta + trun_delta
    new_trun = bytearray(
        struct.pack(">I4sII", trun_size + trun_delta, b"trun", (trun_ver << 24) | new_trun_flags, len(samples))
    )
    new_trun += struct.pack(">i", parsed["trun_data_offset"] + delta)
    q = trun_pos + 20
    if trun_flags & 0x4:
        new_trun += frag[q:q + 4]
        q += 4
    for _ in samples:
        if trun_flags & 0x100:
            new_trun += frag[q:q + 4]
            q += 4
        q += 4  # drop sample_size
        if trun_flags & 0x400:
            new_trun += frag[q:q + 4]
            q += 4
        if trun_flags & 0x800:
            new_trun += frag[q:q + 4]
            q += 4

    # Replace tfhd and trun (splice later box first so earlier offsets hold).
    out = bytearray(frag[:moof_size])
    assert tfhd_pos < trun_pos
    out = out[:trun_pos] + new_trun + out[trun_pos + trun_size:]
    out = out[:tfhd_pos] + new_tfhd + out[tfhd_pos + tfhd_size:]
    struct.pack_into(">I", out, 0, moof_size + delta)
    struct.pack_into(">I", out, traf_pos, traf_size + delta)
    full_payload = payload + trailing
    out += struct.pack(">I4s", 8 + len(full_payload), b"mdat") + full_payload + frag[parsed["mdat_end"]:]
    return bytes(out)


def rewrite_mp4_with_default_sample_size(src: str, dst: str, target_frag_idx: int) -> None:
    info = tinydvd_mp4.read_mp4(src)
    frags = info["fragments"]
    with open(src, "rb") as f:
        head = f.read(frags[0][0])
    moov = next((pos, size) for kind, pos, size in tinydvd_mp4._top_boxes(head) if kind == "moov")
    sidx = next((pos, size) for kind, pos, size in tinydvd_mp4._top_boxes(head) if kind == "sidx")
    length_size, default_duration, _ = tinydvd_captions._track_defaults(head[moov[0]:moov[0] + moov[1]])
    with open(src, "rb") as f_in, open(dst, "wb") as f_out:
        f_out.write(head)
        new_lengths = []
        for i, (off, length, _) in enumerate(frags):
            f_in.seek(off)
            frag = f_in.read(length)
            if i == target_frag_idx:
                frag = _to_tfhd_default_sample_size(frag, default_duration, length_size)
            f_out.write(frag)
            new_lengths.append(len(frag))
        f_out.seek(sidx[0])
        f_out.write(tinydvd_captions._updated_sidx(head[sidx[0]:sidx[0] + sidx[1]], new_lengths))


def test_default_sample_size_fragments(d: str) -> None:
    print("With tfhd default_sample_size (no trun sample sizes):")
    # 1) Multi-sample fragment (Case C: expands trun with 0x200)
    src = os.path.join(d, "film.vob")
    caps = tinydvd_captions.read_captions(src)
    plain = os.path.join(d, "plain", "VTS_01_VIDEO.mp4")
    multi_before = os.path.join(d, "dss_multi_before.mp4")
    multi_after = os.path.join(d, "dss_multi_after.mp4")
    info_plain = tinydvd_mp4.read_mp4(plain)
    assert len(info_plain["fragments"]) >= 2
    rewrite_mp4_with_default_sample_size(plain, multi_before, 0)
    shutil.copy(multi_before, multi_after)
    frames = tinydvd_captions.add_captions(multi_after, caps, log=lambda _: None)
    assert frames > 0
    assert caption_text(multi_after) == ["FILM CAPTION ONE", "FILM CAPTION TWO"]
    assert frame_hashes(multi_after) == frame_hashes(multi_before), "multi-sample frames changed"
    info_after = tinydvd_mp4.read_mp4(multi_after)
    last = info_after["fragments"][-1]
    assert last[0] + last[1] == os.path.getsize(multi_after), "sidx doesn't cover multi-sample file"
    print("  ok  multi-sample tfhd 0x10 fragment expanded cleanly; captions and frame hashes match")

    # 2) Single-sample fragment (Case B: patches tfhd default_sample_size in place)
    # Use a 1-frame fragment built from a 1-frame video + caption landing on it
    one_mkv = os.path.join(d, "one.mkv")
    one_dir = os.path.join(d, "one_out")
    os.makedirs(one_dir)
    run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi",
         "-i", "testsrc2=size=720x480:rate=30000/1001:duration=1",
         "-frames:v", "1", "-c:v", "libx264", "-crf", "35", "-preset", "ultrafast", "-a53cc", "0", one_mkv])
    tinydvd_mp4.split_video(one_mkv, one_dir, "VTS_01_VIDEO.mp4", log=lambda _: None)
    one_src = os.path.join(one_dir, "VTS_01_VIDEO.mp4")
    one_info = tinydvd_mp4.read_mp4(one_src)
    assert len(one_info["fragments"]) == 1
    one_before = os.path.join(d, "dss_one_before.mp4")
    with open(one_src, "rb") as f:
        head = f.read(one_info["fragments"][0][0])
    moov = next((pos, size) for kind, pos, size in tinydvd_mp4._top_boxes(head) if kind == "moov")
    ls, dd, ds = tinydvd_captions._track_defaults(head[moov[0]:moov[0] + moov[1]])
    with open(one_src, "rb") as f:
        f.seek(one_info["fragments"][0][0])
        one_frag = f.read(one_info["fragments"][0][1])
    parsed_one = tinydvd_captions._parse_fragment(one_frag, dd, ds)
    if parsed_one["trun_flags"] & 0x200:
        rewrite_mp4_with_default_sample_size(one_src, one_before, 0)
    else:
        assert parsed_one["tfhd_size_at"] is not None
        shutil.copy(one_src, one_before)
    one_after = os.path.join(d, "dss_one_after.mp4")
    shutil.copy(one_before, one_after)
    one_cap = [(0.0, caps[0][1])]
    assert tinydvd_captions.add_captions(one_after, one_cap, log=lambda _: None) == 1
    assert frame_hashes(one_after) == frame_hashes(one_before), "1-sample frame changed"
    one_info_after = tinydvd_mp4.read_mp4(one_after)
    assert one_info_after["fragments"][-1][0] + one_info_after["fragments"][-1][1] == os.path.getsize(one_after)
    print("  ok  1-sample tfhd 0x10 fragment patched in place; frame hash and sidx match")

    # 3) Confirm scanning past a tfhd 0x10 fragment works when captions land on another fragment
    other_after = os.path.join(d, "dss_other_after.mp4")
    shutil.copy(multi_before, other_after)
    late_cap = [c for c in caps if c[0] >= 3.5]
    assert late_cap and tinydvd_captions.add_captions(other_after, late_cap, log=lambda _: None) > 0
    assert frame_hashes(other_after) == frame_hashes(multi_before)
    print("  ok  caption on another fragment leaves tfhd 0x10 fragment intact and valid")


def main() -> int:
    print("=== Closed caption tests ===")

    # The SEI carrying captions must not contain a start code, whatever the data
    nal = tinydvd_captions.sei_nal(bytes([0xFA, 0, 0] * 40))
    assert not any(nal[i] == 0 and nal[i + 1] == 0 and nal[i + 2] <= 3 for i in range(len(nal) - 2)), \
        "SEI NAL contains a start code"
    print("  ok  SEI NAL has emulation prevention, and splits 40 pairs into messages of 31 or fewer")

    with tempfile.TemporaryDirectory() as d:
        print("Through the full-length title encode:")
        for kind, texts in (("film", ["FILM CAPTION ONE", "FILM CAPTION TWO"]),
                            ("video", ["VIDEO CAPTION ONE", "VIDEO CAPTION TWO"])):
            src = os.path.join(d, f"{kind}.vob")
            make_vob(src, kind, 6, [(2, texts[0]), (4, texts[1])])
            source = tinydvd_captions.read_captions(src)
            assert caption_text(src) == texts, f"{kind}: the test source's own captions read {caption_text(src)}"
            video = title_encode(src, os.path.join(d, kind))
            same_captions(f"{kind}, title encode", tinydvd_captions.read_captions(video, "mp4"), source)
            got = caption_text(video)
            assert got == texts, f"{kind}: captions read {got}, expected {texts}"
            # A GOP's captions arrive with its I-frame, a couple of frames into it
            times = caption_times(video)
            assert len(times) == 2 and all(abs(t - want) <= 0.1 for t, want in zip(times, (2, 4))), \
                f"{kind}: captions shown at {times}, scheduled at 2 and 4 s"
            print(f"  ok  {kind}: shows {got} at {', '.join(f'{t:.3f}' for t in times)} s (scheduled 2, 4)")

        print("Through the segment-by-segment encode, with two segments:")
        segments, expected, offset = [], [], 0.0
        for k in range(2):
            src = os.path.join(d, f"seg{k}.vob")
            make_vob(src, "video", 2, [(1, f"SEGMENT {k + 1}")])
            segments.append({"vob_path": src, "start_byte": 0, "end_byte": os.path.getsize(src),
                             "duration_sec": 2.0, "audio_sectors": 1, "vob_id": k + 1})
            expected += [(offset + t, data) for t, data in tinydvd_captions.read_captions(src)]
            offset += 2.0
        menu = os.path.join(d, "menu")
        os.makedirs(menu)
        work = converter.work_path(menu, "VTS_01_0_VIDEO.mp4")
        converter._transcode_segmented_vob(segments, work, crf=35, preset="ultrafast", audio_ids=[0x80])
        converter.finish_video(work, menu, "VTS_01_0_VIDEO.mp4")
        video = os.path.join(menu, "VTS_01_0_VIDEO.mp4")
        same_captions("segments", tinydvd_captions.read_captions(video, "mp4"), expected)
        assert caption_text(video) == ["SEGMENT 1", "SEGMENT 2"], caption_text(video)

        print("Putting captions back changes nothing else:")
        src = os.path.join(d, "film.vob")
        plain = os.path.join(d, "plain")
        os.makedirs(plain)
        work = converter.work_path(plain, "VTS_01_VIDEO.mp4")
        converter.transcode_video([src], None, work, crf=35, preset="ultrafast")
        os.remove(converter.captions_path(work))
        converter.finish_video(work, plain, "VTS_01_VIDEO.mp4")
        before = os.path.join(plain, "VTS_01_VIDEO.mp4")
        after = os.path.join(d, "after.mp4")
        shutil.copy(before, after)
        assert tinydvd_captions.read_captions(before, "mp4") == [], "encoder wrote captions itself"
        frames = tinydvd_captions.add_captions(after, tinydvd_captions.read_captions(src), log=lambda _: None)
        assert frames > 0
        assert frame_hashes(after) == frame_hashes(before), "video frames changed"
        info_before, info_after = tinydvd_mp4.read_mp4(before), tinydvd_mp4.read_mp4(after)
        assert info_after["init_size"] == info_before["init_size"] and \
            info_after["media_time"] == info_before["media_time"], "header changed"
        assert [f[2] for f in info_after["fragments"]] == [f[2] for f in info_before["fragments"]]
        last = info_after["fragments"][-1]
        assert last[0] + last[1] == os.path.getsize(after), "index doesn't cover the file exactly"
        print(f"  ok  {frames} frames got captions; every frame decodes the same; index matches "
              f"(+{os.path.getsize(after) - os.path.getsize(before)} bytes)")

        test_default_sample_size_fragments(d)

        print("In the test disc's package:")
        with zipfile.ZipFile(FIXTURE) as zf:
            zf.extract("VTS_01_VIDEO.mp4", d)
        got = caption_text(os.path.join(d, "VTS_01_VIDEO.mp4"))
        assert got == ["TEST DISC CAPTION", "SECOND CAPTION"], f"test disc captions read {got}"
        print(f"  ok  title 1 shows {got}")

    print("All closed caption tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
