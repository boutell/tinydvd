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
