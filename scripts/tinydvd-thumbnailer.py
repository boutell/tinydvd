#!/usr/bin/env python3
"""
tinydvd-thumbnailer: FreeDesktop/GNOME thumbnailer for .tdvd packages.

Uses the package's embedded thumbnail.png when there is one.
Otherwise it picks a frame from the disc's videos:

1. An interactive menu whose .mvob navigation packs define multi-button
   highlights (2+ buttons), checking the main feature's title-set menu
   (VTS_NN_0_VIDEO.mp4) first and then disc-level or other title-set
   menus (skipping copyright warnings and single-button intro loops).
2. If no multi-button menu is found, 30 seconds into the largest title video,
   past any fade-in.

tinydvd-set-thumbnail uses this script (with --frame-only) to choose the
frame it embeds, so both always agree.
"""

from __future__ import annotations

import argparse
import os
import re
import struct
import subprocess
import sys
import tempfile

import tinydvd_archive

TITLE_VIDEO_RE = re.compile(r"^VTS_(\d\d)_VIDEO\.mp4$", re.IGNORECASE)
MENU_VIDEO_RE = re.compile(r"^(?:VIDEO_TS|VTS_\d\d_0)_VIDEO\.mp4$", re.IGNORECASE)
MIN_MENU_BYTES = 100 * 1024
MIN_MENU_BUTTONS = 2
MIN_ANIMATED_MENU_SEC = 2.0
MAX_MVOB_SCAN_BYTES = 32 * 1024 * 1024
MENU_OFFSET = 5          # seconds into the menu video, once any fade-in is over
FEATURE_OFFSET = 30      # seconds into the largest video, past any fade-in


def scan_menu_button_runs(mvob_bytes: bytes) -> list[tuple[int, float, float]]:
    """Return [(btn_ns, start_sec, end_sec), ...] runs across NV_PCK + MVOB video refs."""
    runs: list[list] = []
    active_btns = 0
    pending: int | None = None
    for off in range(0, len(mvob_bytes) - 2047, 2048):
        sec = mvob_bytes[off:off + 2048]
        if sec[:4] != b"\x00\x00\x01\xba":
            continue
        if sec[14:18] == b"\x00\x00\x01\xbb" and sec[38:42] == b"\x00\x00\x01\xbf" and sec[44] == 0x00:
            pci = sec[45:45 + 980]
            hli_ss = struct.unpack(">H", pci[0x60:0x62])[0] & 3
            btn_ns = min(36, pci[0x72] & 0x3F)
            if hli_ss in (1, 3):
                active_btns = btn_ns
            elif hli_ss == 2:
                # 2 = keep active highlight table unless none is set yet
                if active_btns == 0 and btn_ns > 0:
                    active_btns = btn_ns
            else:
                active_btns = 0
            pending = active_btns
        elif pending is not None:
            pes_off = 14 + (sec[13] & 7)
            if pes_off + 9 <= 2048 and sec[pes_off:pes_off + 3] == b"\x00\x00\x01" and 0xE0 <= sec[pes_off + 3] <= 0xEF:
                pay = pes_off + 9 + sec[pes_off + 8]
                if pay + 25 <= 2048:
                    magic = sec[pay:pay + 4]
                    if magic == b"BOVM":
                        _, ver, _, _, pts_ns, dur_ns, _ = struct.unpack("<4sHHIQIB", sec[pay:pay + 25])
                    elif magic == b"MVOB":
                        _, ver, _, _, pts_ns, dur_ns, _ = struct.unpack(">4sHHIQIB", sec[pay:pay + 25])
                    else:
                        ver = 0
                    if ver == 1:
                        pts = pts_ns / 1e9
                        dur = dur_ns / 1e9
                        if runs and runs[-1][0] == pending and abs(pts - runs[-1][2]) < 2.0:
                            runs[-1][2] = pts + dur
                        else:
                            runs.append([pending, pts, pts + dur])
                        pending = None
    return [(int(b), t0, t1) for b, t0, t1 in runs]


def best_menu_button_run(mvob_bytes: bytes) -> tuple[float, float] | None:
    """Return (target_sec, duration_sec) for the best 2+ button menu run, or None."""
    runs = [r for r in scan_menu_button_runs(mvob_bytes) if r[0] >= MIN_MENU_BUTTONS]
    if not runs:
        return None
    anim = [r for r in runs if (r[2] - r[1]) >= MIN_ANIMATED_MENU_SEC]
    _btns, t0, t1 = anim[0] if anim else runs[0]
    span = max(0.0, t1 - t0)
    return (round(t0 + min(MENU_OFFSET, span * 0.5), 2), span)


def _menu_run_for(package: str | None, video_name: str | None) -> tuple[float, float] | None:
    """Inspect the matching .mvob for `video_name` and return best_menu_button_run()."""
    if not package or not video_name:
        return None
    mvob_name = re.sub(r"_VIDEO\.mp4$", ".mvob", video_name, flags=re.IGNORECASE)
    data = tinydvd_archive.read_member(package, mvob_name, MAX_MVOB_SCAN_BYTES)
    return best_menu_button_run(data) if data else None


def list_videos(path):
    """{basename: (size, MemberLocation)} for the package's videos (NAME_VIDEO.mp4)."""
    videos = {}
    for name, size in tinydvd_archive.list_members(path).items():
        if name.lower().endswith("_video.mp4"):
            loc = tinydvd_archive.locate_member(path, name)
            if loc:
                videos[name] = (size, loc)
    return videos


def frame_candidates(videos, time_offset=None, package=None):
    """Return [(video name, seconds)] to try, best first."""
    if not videos:
        return []
    titles = [n for n in videos if TITLE_VIDEO_RE.match(n)]
    largest = max(titles or videos, key=lambda n: videos[n][0])
    if time_offset is not None:
        return [(largest, time_offset), (largest, 0)]

    candidates = []
    seen = set()

    def add(name: str, sec: float) -> None:
        key = (name, sec)
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    main_menu = None
    m = TITLE_VIDEO_RE.match(largest)
    if m:
        main_menu = next((n for n in videos if n.lower() == f"vts_{m.group(1)}_0_video.mp4"), None)

    main_run = _menu_run_for(package, main_menu) if main_menu else None
    if main_menu and (main_run is not None or videos[main_menu][0] >= MIN_MENU_BYTES):
        if main_run is not None:
            add(main_menu, main_run[0])
        add(main_menu, MENU_OFFSET)
        add(main_menu, 0)

    if package is not None:
        other_menus = []
        for name, (vsize, _loc) in videos.items():
            if name == main_menu or not MENU_VIDEO_RE.match(name):
                continue
            run = _menu_run_for(package, name)
            if run is None:
                continue
            target, span = run
            other_menus.append((span >= MIN_ANIMATED_MENU_SEC, span, vsize, name, target))
        other_menus.sort(reverse=True)
        for _anim, _span, _vsize, name, target in other_menus:
            add(name, target)

    add(largest, FEATURE_OFFSET)
    add(largest, 0)
    return candidates


def grab_frame(source, seconds, out_path, max_size):
    """
    Write one frame at `seconds` to out_path as PNG. source is an ffmpeg input
    URL, or a MemberLocation to pipe in. Returns True on success.
    """
    # Unsqueeze anamorphic DVD frames (e.g. 720x480 SAR 32:27 -> 854x480 SAR 1:1) into square pixels
    unsquish = "scale='round(iw*max(1,if(gt(sar,0),sar,1))/2)*2':'round(ih/min(1,if(gt(sar,0),sar,1))/2)*2',setsar=1"
    if max_size:
        vf = ["-vf", f"{unsquish},scale='min({max_size},iw)':'min({max_size},ih)':force_original_aspect_ratio=decrease,setsar=1"]
    else:
        vf = ["-vf", unsquish]
    out = ["-frames:v", "1", "-f", "image2", "-c:v", "png", out_path]
    url = source if isinstance(source, str) else source.ffmpeg_input()
    if url:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(seconds), "-i", url] + vf + out
        ok = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    else:
        # Compressed archive entry: stream it, decoding up to `seconds`
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", "pipe:0", "-ss", str(seconds)] + vf + out
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            source.copy_to(proc.stdin)
        except OSError:
            pass  # ffmpeg stops reading once it has its frame
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
        ok = proc.wait() == 0
    return ok and os.path.exists(out_path) and os.path.getsize(out_path) > 0


def pick_frame(package, out_path, max_size=0, time_offset=None, verbose=False):
    """Write the best frame of the package to out_path. Returns (video, seconds) or None."""
    videos = list_videos(package)
    for name, seconds in frame_candidates(videos, time_offset, package=package):
        if verbose:
            print(f"  Trying {name} at {seconds}s...", file=sys.stderr)
        if grab_frame(videos[name][1], seconds, out_path, max_size):
            return name, seconds
    return None


def write_image(img_bytes, out_path, max_size):
    """Write an embedded image to out_path as a PNG scaled to max_size."""
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tmp:
        tmp.write(img_bytes)
        tmp_path = tmp.name
    try:
        return grab_frame("file:" + tmp_path, 0, out_path, max_size)
    finally:
        os.unlink(tmp_path)


def main():
    parser = argparse.ArgumentParser(description="tinydvd FreeDesktop/GNOME thumbnailer")
    parser.add_argument("-s", "--size", type=int, default=256,
                        help="Maximum thumbnail dimension (default: 256, 0 for full size)")
    parser.add_argument("--frame-only", action="store_true",
                        help="Ignore any embedded thumbnail and pick a video frame")
    parser.add_argument("-t", "--time",
                        help="Take the frame this far into the largest video instead (seconds or HH:MM:SS)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Say which video frames are tried")
    parser.add_argument("input", help="Input .tdvd / .tinydvd file or directory")
    parser.add_argument("output", help="Output PNG file path")
    args = parser.parse_args()

    inp = os.path.abspath(args.input)
    out = os.path.abspath(args.output)
    max_size = 0 if args.size == 0 else max(64, min(args.size, 1024))

    if not args.frame_only and args.time is None:
        img = tinydvd_archive.read_thumbnail(inp)
        if img and write_image(img, out, max_size):
            sys.exit(0)

    choice = pick_frame(inp, out, max_size, args.time, args.verbose)
    if choice:
        if args.verbose:
            print(f"  Used {choice[0]} at {choice[1]}s", file=sys.stderr)
        sys.exit(0)
    sys.exit(1)


if __name__ == "__main__":
    main()
