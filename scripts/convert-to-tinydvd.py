#!/usr/bin/env python3
"""
convert-to-tinydvd: tinydvd Converter & Packager CLI
Decomposes DVD title sets and menus into compact Meta-VOB (.mvob) sector
containers (1 video reference sector per VOBU + NV_PCK + SPU) and companion
H.264 video and AAC audio, as fragmented MP4s that both the desktop and web
players read in place (see tinydvd_mp4.py).
"""

from __future__ import annotations

import sys
import errno
import os
import glob
import struct
import argparse
import subprocess
import re
import shutil
import signal
import tempfile
import threading
import time
import contextlib
import json
from fractions import Fraction

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import tinydvd_archive  # noqa: E402
import tinydvd_captions  # noqa: E402
import tinydvd_metadata  # noqa: E402
import tinydvd_mp4  # noqa: E402

SECTOR_SIZE = 2048
ZERO_SECTOR = b"\x00" * SECTOR_SIZE
MVOB_MAGIC = 0x4D564F42  # "MVOB" in little-endian uint32
MVOB_VERSION = 1

# Struct format:
# magic (uint32)
# version (uint16)
# vts_id (uint16)
# vobu_index (uint32)
# pts_nanos (uint64)
# duration_nanos (uint32)
# is_idr (uint8)
# reserved (15 bytes)
MVOB_STRUCT = struct.Struct("<IHHIQIB15s")
assert MVOB_STRUCT.size == 40, f"Expected struct size 40, got {MVOB_STRUCT.size}"


def pack_mvob_video_ref(vts_id, vobu_index, pts_nanos, duration_nanos, is_idr=1):
    return MVOB_STRUCT.pack(
        MVOB_MAGIC,
        MVOB_VERSION,
        int(vts_id),
        int(vobu_index),
        max(0, int(pts_nanos)),
        max(0, int(duration_nanos)),
        1 if is_idr else 0,
        b"\x00" * 15
    )


def is_pack_header(sector):
    return len(sector) >= 14 and sector[:4] == b"\x00\x00\x01\xba"


def is_nv_pck(sector):
    if not is_pack_header(sector) or len(sector) < SECTOR_SIZE:
        return False
    # NV_PCK contains PCI PES packet with stream ID 0xBF and substream ID 0x00
    return sector[38:42] == b"\x00\x00\x01\xbf" and sector[44] == 0x00


def parse_nv_pck_timestamps(sector):
    """
    Extract vobu_s_ptm and vobu_e_ptm from a PCI packet in NV_PCK.
    vobu_s_ptm is at sector offset 57..61 (90kHz ticks)
    vobu_e_ptm is at sector offset 61..65 (90kHz ticks)
    """
    if not is_nv_pck(sector):
        return None, None
    s_ptm = struct.unpack(">I", sector[57:61])[0]
    e_ptm = struct.unpack(">I", sector[61:65])[0]
    return s_ptm, e_ptm


def parse_nv_pck_dsi_ids(sector):
    """
    Extract (vob_id, c_id) from the DSI packet in NV_PCK (at sector offset 1024).
    Returns (0, 0) if DSI packet header is not present.
    """
    if len(sector) < SECTOR_SIZE:
        return 0, 0
    if sector[1024:1028] == b"\x00\x00\x01\xbf" and sector[1030] == 0x01:
        vob_id = struct.unpack(">H", sector[1055:1057])[0]
        c_id = sector[1058]
        return vob_id, c_id
    return 0, 0


def _get_pes_stream_and_substream(sector):
    if not is_pack_header(sector) or len(sector) < 24:
        return None, None
    pack_stuffing = sector[13] & 0x07
    pes_offset = 14 + pack_stuffing
    if pes_offset + 9 > len(sector):
        return None, None
    if sector[pes_offset:pes_offset + 3] != b"\x00\x00\x01":
        return None, None
    stream_id = sector[pes_offset + 3]
    if stream_id in (0xBB, 0xBE, 0xBF):
        return stream_id, None
    pes_header_data_len = sector[pes_offset + 8]
    payload_start = pes_offset + 9 + pes_header_data_len
    substream_id = sector[payload_start] if payload_start < len(sector) else None
    return stream_id, substream_id


def is_video_sector(sector):
    stream_id, _ = _get_pes_stream_and_substream(sector)
    return stream_id is not None and (0xE0 <= stream_id <= 0xEF)


def is_spu_sector(sector):
    stream_id, substream_id = _get_pes_stream_and_substream(sector)
    return stream_id == 0xBD and substream_id is not None and (0x20 <= substream_id <= 0x3F)


def is_audio_sector(sector):
    stream_id, substream_id = _get_pes_stream_and_substream(sector)
    if stream_id is None:
        return False
    if 0xC0 <= stream_id <= 0xDF:
        return True
    if stream_id == 0xBD and substream_id is not None:
        return (0x80 <= substream_id <= 0x8F) or (0xA0 <= substream_id <= 0xAF)
    return False


def hollow_video_sector(sector, ref_bytes):
    """
    Replaces video payload with mvob_video_ref_t and zeroes out to 2048 bytes.
    """
    pack_stuffing = sector[13] & 0x07
    pes_offset = 14 + pack_stuffing
    if pes_offset + 9 > len(sector):
        return create_dummy_video_sector(ref_bytes)

    pes_header_data_len = sector[pes_offset + 8]
    payload_start = pes_offset + 9 + pes_header_data_len
    if payload_start + len(ref_bytes) > SECTOR_SIZE:
        return create_dummy_video_sector(ref_bytes)

    # Keep original pack header and PES header up to payload_start
    hollowed = bytearray(sector[:payload_start])
    hollowed.extend(ref_bytes)
    if len(hollowed) < SECTOR_SIZE:
        hollowed.extend(b"\x00" * (SECTOR_SIZE - len(hollowed)))
    return bytes(hollowed[:SECTOR_SIZE])


def create_dummy_video_sector(ref_bytes):
    buf = bytearray(SECTOR_SIZE)
    # Pack header (14 bytes)
    buf[0:4] = b"\x00\x00\x01\xba"
    buf[4:13] = b"\x44\x00\x04\x00\x04\x01\x01\x89\xc3"
    buf[13] = 0xF8
    # PES video header (9 bytes)
    buf[14:18] = b"\x00\x00\x01\xe0"
    buf[18:20] = struct.pack(">H", SECTOR_SIZE - 20)
    buf[20] = 0x80
    buf[21] = 0x00
    buf[22] = 0x00
    # Payload starts at 23
    buf[23:23 + len(ref_bytes)] = ref_bytes
    return bytes(buf)


def scan_vts_vobus(vob_paths, fps, return_segments=False, damaged_out=None):
    """
    Scan all NV_PCK headers across VOB files to record VOBU start times, frame indices,
    and contiguous VOB_ID segments.
    Ensures continuous, strictly non-negative timestamps across multi-VOB and VOB_ID boundaries.
    """
    vobus = []
    segments = []
    raw_damaged = []
    zero_sectors = 0
    zero_start_sec = 0.0
    zero_files = []
    base_time_sec = 0.0
    segment_start_ptm = None
    last_s_ptm = None
    last_vob_id = None
    last_vobu_end_sec = 0.0
    current_seg = None

    for vob_path in vob_paths:
        print(f"[scan] Analyzing NV_PCKs in {os.path.basename(vob_path)}...")
        file_offset = 0
        with open(vob_path, "rb") as f:
            while True:
                sector = f.read(SECTOR_SIZE)
                if len(sector) < SECTOR_SIZE:
                    break
                if is_nv_pck(sector):
                    s_ptm, e_ptm = parse_nv_pck_timestamps(sector)
                    vob_id, c_id = parse_nv_pck_dsi_ids(sector)
                    duration_sec = (e_ptm - s_ptm) / 90000.0 if e_ptm >= s_ptm else 0.5
                    if duration_sec <= 0:
                        duration_sec = 0.5

                    pts_reset = last_s_ptm is not None and s_ptm < last_s_ptm
                    new_segment = False
                    if segment_start_ptm is None:
                        new_segment = True
                    elif vob_id != 0 and last_vob_id not in (None, 0) and vob_id != last_vob_id:
                        new_segment = True
                    elif pts_reset:
                        new_segment = True

                    if new_segment:
                        if current_seg is not None:
                            segments.append(current_seg)
                        base_time_sec = last_vobu_end_sec
                        segment_start_ptm = s_ptm
                        time_sec = base_time_sec
                        current_seg = {
                            "vob_id": vob_id,
                            "vob_path": vob_path,
                            "start_byte": file_offset,
                            "end_byte": file_offset + SECTOR_SIZE,
                            "chunks": [[vob_path, file_offset, file_offset + SECTOR_SIZE]],
                            "pts_reset": pts_reset,
                            "first_s_ptm": s_ptm,
                            "last_e_ptm": e_ptm,
                            "base_time_sec": base_time_sec,
                            "duration_sec": duration_sec,
                            "vobu_count": 1,
                            "video_sectors": 0,
                            "audio_sectors": 0,
                        }
                    else:
                        time_sec = base_time_sec + max(0.0, (s_ptm - segment_start_ptm) / 90000.0)
                        if current_seg is not None:
                            chunks = current_seg["chunks"]
                            if chunks[-1][0] == vob_path:
                                chunks[-1][2] = file_offset + SECTOR_SIZE
                            else:
                                chunks.append([vob_path, file_offset, file_offset + SECTOR_SIZE])
                            current_seg["end_byte"] = file_offset + SECTOR_SIZE
                            current_seg["last_e_ptm"] = e_ptm
                            current_seg["duration_sec"] = (time_sec + duration_sec) - current_seg["base_time_sec"]
                            current_seg["vobu_count"] += 1

                    last_s_ptm = s_ptm
                    last_vob_id = vob_id
                    last_vobu_end_sec = time_sec + duration_sec

                    if zero_sectors > 0:
                        raw_damaged.append({
                            "start_sec": zero_start_sec,
                            "end_sec": time_sec,
                            "sectors": zero_sectors,
                            "files": list(zero_files),
                        })
                        zero_sectors = 0
                        zero_files = []

                    pts_nanos = max(0, int(round(time_sec * 1e9)))
                    duration_nanos = max(0, int(round(duration_sec * 1e9)))
                    frame_idx = max(0, int(round(time_sec * fps)))

                    vobus.append({
                        "index": len(vobus),
                        "vob_id": vob_id,
                        "c_id": c_id,
                        "s_ptm": s_ptm,
                        "e_ptm": e_ptm,
                        "time_sec": time_sec,
                        "frame_idx": frame_idx,
                        "pts_nanos": pts_nanos,
                        "duration_nanos": duration_nanos,
                    })
                else:
                    if sector[3] == 0 and sector == ZERO_SECTOR:
                        if zero_sectors == 0:
                            zero_start_sec = vobus[-1]["time_sec"] if vobus else 0.0
                            zero_files = []
                        zero_sectors += 1
                        fname = os.path.basename(vob_path)
                        if fname not in zero_files:
                            zero_files.append(fname)
                    if current_seg is not None:
                        chunks = current_seg["chunks"]
                        if chunks[-1][0] == vob_path:
                            chunks[-1][2] = file_offset + SECTOR_SIZE
                        else:
                            chunks.append([vob_path, file_offset, file_offset + SECTOR_SIZE])
                        current_seg["end_byte"] = file_offset + SECTOR_SIZE
                        if is_video_sector(sector):
                            current_seg["video_sectors"] += 1
                        elif is_audio_sector(sector):
                            current_seg["audio_sectors"] += 1

                file_offset += SECTOR_SIZE

    if current_seg is not None:
        segments.append(current_seg)
    if zero_sectors > 0 and vobus:
        raw_damaged.append({
            "start_sec": zero_start_sec,
            "end_sec": last_vobu_end_sec,
            "sectors": zero_sectors,
            "files": list(zero_files),
        })
    if damaged_out is not None and vobus:
        damaged_out.extend(raw_damaged)

    # Deduplicate frame indices
    unique_frames = []
    seen = set()
    for v in vobus:
        f = v["frame_idx"]
        if f not in seen:
            seen.add(f)
            unique_frames.append(f)
    unique_frames.sort()

    if return_segments:
        return vobus, unique_frames, segments
    return vobus, unique_frames


def generate_qpfile(keyframes, output_path):
    """
    Emit vobu_keyframes.txt formatted for x264:
    0 I -1
    15 I -1
    ...
    """
    with open(output_path, "w") as f:
        for fidx in keyframes:
            f.write(f"{fidx} I -1\n")
    print(f"[transcode] Wrote {len(keyframes)} keyframe points to {output_path}")


VIDEO_RATES = {"ntsc": (30000 / 1001, "30000/1001"), "pal": (25.0, "25")}


def find_dvd_files(input_dir, pattern):
    """
    Files matching a glob pattern such as "VTS_01_[1-9]*.VOB", named in
    upper or lower case, from the disc folder or else its VIDEO_TS folder.
    """
    for sdir in (input_dir, os.path.join(input_dir, "VIDEO_TS")):
        for pat in (pattern, pattern.lower()):
            matched = sorted(glob.glob(os.path.join(sdir, pat)))
            if matched:
                return matched
    return []


def _expected_ifo_magic(filename):
    return b"DVDVIDEO-VMG" if os.path.basename(filename).upper().startswith("VIDEO_TS.") else b"DVDVIDEO-VTS"


def _is_valid_ifo_bytes(data, expected_magic):
    return len(data) >= SECTOR_SIZE and data[:12] == expected_magic


def _is_valid_ifo_file(path, expected_magic):
    try:
        with open(path, "rb") as f:
            data = f.read(SECTOR_SIZE)
    except OSError:
        return False
    return _is_valid_ifo_bytes(data, expected_magic)


def _find_valid_ifo(input_dir, ifo_name):
    """
    Return the path to a valid IFO file, falling back to its paired BUP backup
    if the IFO is missing or fails the DVD magic/size check.
    """
    expected_magic = _expected_ifo_magic(ifo_name)
    bup_name = os.path.splitext(ifo_name)[0] + ".BUP"
    for cand_name in (ifo_name, bup_name):
        for path in find_dvd_files(input_dir, cand_name):
            if _is_valid_ifo_file(path, expected_magic):
                return path
    return None


def ifo_video_standard(input_dir, ifo_name, attr_offset):
    """
    Return "ntsc" or "pal" from a video attributes field of an IFO file:
    0x100 is the menu video (VMGM in VIDEO_TS.IFO, VTSM in VTS_NN_0.IFO) and
    0x200 the title video (VTS_NN_0.IFO). Bits 5-4 of its first byte are the
    video standard, 0 = NTSC (525/60) and 1 = PAL (625/50). None if unreadable.
    """
    path = _find_valid_ifo(input_dir, ifo_name)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(attr_offset)
            b = f.read(1)
    except OSError:
        return None
    if len(b) == 1:
        return "pal" if ((b[0] >> 4) & 0x03) == 1 else "ntsc"
    return None


# The MPEG stream ID of DVD audio stream n, by coding mode (bits 7-5 of the
# stream's first attribute byte): AC-3, MPEG-1, MPEG-2 extended, LPCM, DTS
AUDIO_STREAM_ID_BASE = {0: 0x80, 2: 0x1C0, 3: 0x1C0, 4: 0xA0, 6: 0x88}


def dvd_audio_stream_ids(input_dir, ifo_name, count_offset):
    """
    The MPEG stream IDs of a menu's or title's declared audio streams, in DVD
    stream number order, from its IFO: the stream count is at 0x102 for
    menus (VMGM in VIDEO_TS.IFO, VTSM in VTS_NN_0.IFO) and 0x202 for titles,
    followed by 8 bytes of attributes per stream. None if unreadable.
    The player picks audio track N for DVD audio stream N, so the encoded
    tracks must follow this order, not the order streams turn up in the VOB.
    """
    path = _find_valid_ifo(input_dir, ifo_name)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(count_offset)
            raw = f.read(2 + 8 * 8)
    except OSError:
        return None
    if len(raw) < 2:
        return None
    count = min(struct.unpack(">H", raw[:2])[0], 8)
    ids = []
    for n in range(count):
        attr = raw[2 + 8 * n:3 + 8 * n]
        base = AUDIO_STREAM_ID_BASE.get(attr[0] >> 5) if attr else None
        if base is None:
            return None
        ids.append(base + n)
    return ids


def present_audio_ids(input_spec, fmt=None):
    """The MPEG stream IDs of the audio streams ffmpeg finds in a VOB (or concat: of VOBs)."""
    cmd = ["ffprobe", "-v", "error", "-probesize", "50M", "-analyzeduration", "50M"]
    if fmt:
        cmd += ["-f", fmt]
    cmd += ["-select_streams", "a", "-show_entries", "stream=id", "-of", "csv=p=0", input_spec]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    except OSError:
        return []
    ids = []
    for line in out.split():
        try:
            ids.append(int(line.strip().strip(","), 16))
        except ValueError:
            pass
    return ids


def _probe_video_stream(input_spec, fmt="mpeg"):
    """
    Return {"width": int, "height": int, "sar": str | None} for the first
    decodable video stream in input_spec, or None if none can be found.
    """
    cmd = ["ffprobe", "-v", "error", "-probesize", "50M", "-analyzeduration", "50M"]
    if fmt:
        cmd += ["-f", fmt]
    cmd += [
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height,sample_aspect_ratio",
        "-of", "json", input_spec,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
        info = json.loads(out or "{}")
    except (OSError, ValueError):
        return None
    streams = info.get("streams") or []
    if not streams:
        return None
    st = streams[0]
    try:
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    raw_sar = str(st.get("sample_aspect_ratio") or "").strip()
    if raw_sar in ("", "0:1", "N/A"):
        raw_sar = None
    return {"width": w, "height": h, "sar": raw_sar}


def video_start_offset(vob_path):
    """
    How far a VOB's first video frame comes after the file's start (its
    earliest stream), in seconds: where ffmpeg puts the video when it reads
    the file, since it starts the file's timeline at 0.
    """
    def start(args):
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-probesize", "50M", "-analyzeduration", "50M",
                 "-f", "mpeg", *args, "-of", "csv=p=0", vob_path],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
            ).stdout.split()
            return float(out[0].strip(","))
        except (OSError, ValueError, IndexError):
            return None
    file_start = start(["-show_entries", "format=start_time"])
    video_start = start(["-select_streams", "v:0", "-show_entries", "stream=start_time"])
    if file_start is None or video_start is None:
        return 0.0
    return max(0.0, video_start - file_start)


def audio_track_ids(declared, present):
    """
    The stream IDs to encode as audio tracks 1..N: the declared streams
    (missing ones become silence, so track numbers stay aligned), or, when
    the IFO can't be read, whatever the VOB has, in stream number order.
    """
    if declared is not None:
        return list(declared)
    return sorted(present)


def video_rate(input_dir, ifo_name, attr_offset, fps_override=None):
    """(frames per second, ffmpeg rate string) for one menu or title video."""
    if fps_override:
        return fps_override, f"{fps_override:.6f}".rstrip("0").rstrip(".")
    standard = ifo_video_standard(input_dir, ifo_name, attr_offset) or "ntsc"
    return VIDEO_RATES[standard]


# Deinterlace only the frames the disc marks as interlaced (hard-telecined or
# native interlaced video); progressive frames, such as soft-telecined film,
# pass through untouched. Titles get one frame per field (59.94 or 50 per
# second), as a DVD player shows interlaced video; menus, which are resampled
# to the frame rate anyway, get one frame per frame.
DEINTERLACE_TITLE = "bwdif=mode=send_field:parity=auto:deint=interlaced"
DEINTERLACE_MENU = "bwdif=mode=send_frame:parity=auto:deint=interlaced"


def field_time_base(rate):
    """
    Encoder time base of one field (1001/60000 s for NTSC, 1/50 s for PAL).
    Every DVD picture starts on a field, so this keeps soft-telecined film at
    its exact 3:2 cadence and mixed film / video titles exact, where a frame
    time base rounds film frames to an uneven 1-1-1-2 frame pattern.
    """
    field = 1 / (2 * Fraction(rate).limit_denominator(1001))
    return f"{field.numerator}/{field.denominator}"


def work_path(output_dir, video_name):
    """Where to encode a video before splitting it (see finish_video)."""
    return os.path.join(output_dir, f".work_{os.path.splitext(video_name)[0]}.mkv")


def captions_path(work_mkv):
    """Where an encode leaves the source's closed captions for finish_video (see tinydvd_captions)."""
    return os.path.splitext(work_mkv)[0] + ".captions.json"


def finish_video(work_mkv, output_dir, video_name):
    """
    Split an encoded MKV into the package's MP4 video and audio files, put
    the source's closed captions back into the video, then delete the MKV.
    """
    cc_file = captions_path(work_mkv)
    try:
        names = tinydvd_mp4.split_video(work_mkv, output_dir, video_name)
        print(f"[mp4] Wrote {', '.join(names)}")
        if os.path.exists(cc_file):
            try:
                frames = tinydvd_captions.add_captions(os.path.join(output_dir, video_name),
                                                       tinydvd_captions.load(cc_file))
                if frames:
                    print(f"[cc] {video_name}: closed captions on {frames} frames")
            except (RuntimeError, ValueError, OSError) as e:
                print(f"[warning] {video_name}: couldn't add closed captions ({e}); keeping video without captions")
    finally:
        for path in (work_mkv, cc_file):
            if os.path.exists(path):
                os.remove(path)


def needs_segmented_transcode(vob_paths, segments, is_menu):
    """
    Use per-VOB_ID encoding for menus, tiny VOBs, and multi-segment titles that
    reset timestamps repeatedly or contain interior single-VOBU stills.
    """
    if not segments:
        return False
    if is_menu or (len(vob_paths) == 1 and os.path.getsize(vob_paths[0]) < 5 * 1024 * 1024):
        return True
    if len(segments) > 1:
        pts_resets = sum(1 for s in segments[1:] if s.get("pts_reset"))
        interior_still = any(s.get("vobu_count", 0) == 1 for s in segments[:-1])
        return pts_resets >= 3 or interior_still
    return False


FFMPEG_OUT_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)$")


def _format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def _segments_duration_sec(segments, vobus=None) -> float:
    total = sum(max(0.0, float(s.get("duration_sec") or 0.0)) for s in (segments or ()))
    if total <= 0.0 and vobus:
        last = vobus[-1]
        total = max(0.0, (float(last.get("pts_nanos") or 0) + float(last.get("duration_nanos") or 0)) / 1e9)
    return total


def _coalesce_damaged_ranges(
    video_label: str,
    raw_runs: list[dict],
    merge_gap_sec: float = 5.0,
    track_duration_sec: float = 0.0,
) -> list[dict]:
    """Merge nearby zero-padded sector runs into readable timestamp ranges."""
    merged: list[dict] = []
    for run in sorted(raw_runs, key=lambda r: (float(r["start_sec"]), float(r["end_sec"]))):
        sectors = int(run.get("sectors") or 0)
        if sectors <= 0:
            continue
        start_s = max(0.0, float(run["start_sec"]))
        end_s = max(start_s, float(run["end_sec"]))
        files = [str(f) for f in (run.get("files") or []) if f]
        if merged and start_s <= merged[-1]["end_sec"] + merge_gap_sec:
            cur = merged[-1]
            cur["end_sec"] = max(cur["end_sec"], end_s)
            cur["sectors"] += sectors
            for fn in files:
                if fn not in cur["files"]:
                    cur["files"].append(fn)
        else:
            merged.append({
                "start_sec": start_s,
                "end_sec": end_s,
                "sectors": sectors,
                "files": list(dict.fromkeys(files)),
            })

    out: list[dict] = []
    for item in merged:
        s_sec = item["start_sec"]
        e_sec = item["end_sec"]
        sectors = item["sectors"]
        entry = {
            "video": video_label,
            "start": _format_duration(s_sec),
            "end": _format_duration(e_sec),
            "start_sec": round(s_sec, 1),
            "end_sec": round(e_sec, 1),
            "duration_sec": round(max(0.0, e_sec - s_sec), 1),
            "sectors": sectors,
            "bytes": sectors * SECTOR_SIZE,
            "files": item["files"],
        }
        if track_duration_sec > 0.0:
            entry["track_duration"] = _format_duration(track_duration_sec)
            entry["track_duration_sec"] = round(track_duration_sec, 1)
        out.append(entry)
    return out


def format_damaged_range(entry: dict) -> str:
    """Format a damaged_ranges entry as a human-readable warning string."""
    start = entry["start"]
    end = entry["end"]
    when = start if start == end else f"{start}-{end}"
    dur = float(entry.get("duration_sec") or 0.0)
    details = []
    if dur >= 60.0:
        details.append(f"~{_format_duration(dur)}")
    elif dur >= 10.0:
        details.append(f"~{int(round(dur))}s")
    elif dur > 0.0:
        details.append(f"~{dur:.1f}s")
    sectors = int(entry.get("sectors") or 0)
    noun = "sector" if sectors == 1 else "sectors"
    size_str = f"{sectors} {noun} / {_format_bytes(int(entry.get('bytes') or sectors * SECTOR_SIZE))}"
    files = entry.get("files") or []
    if files:
        size_str += f" in {', '.join(files)}"
    details.append(size_str)
    track_dur = entry.get("track_duration")
    video_part = f"{entry['video']} ({track_dur})" if track_dur else entry["video"]
    return f"Damaged media in {video_part} at {when} ({', '.join(details)})"


def _record_damaged_ranges(
    video_label: str,
    raw_runs: list[dict],
    damaged_ranges_out: list[dict] | None,
    track_duration_sec: float = 0.0,
) -> list[dict]:
    entries = _coalesce_damaged_ranges(video_label, raw_runs, track_duration_sec=track_duration_sec)
    for entry in entries:
        print(f"[warning] {format_damaged_range(entry)}")
        if damaged_ranges_out is not None:
            damaged_ranges_out.append(entry)
    return entries


def _print_damage_summary(damaged_ranges: list[dict], skipped_videos: list[str]) -> None:
    """Print grouped damage details at the end of conversion without [warning] prefixes."""
    if not damaged_ranges and not skipped_videos:
        return
    print("\n[summary] Disc damage summary:")
    for entry in damaged_ranges:
        print(f"[summary]   - {format_damaged_range(entry)}")
    for label in skipped_videos:
        print(f"[summary]   - Skipped undecodable video: {label}")


def _parse_ffmpeg_time_us(fields: dict) -> float | None:
    raw_us = fields.get("out_time_us", "")
    if raw_us and raw_us != "N/A":
        try:
            val = int(raw_us)
            if val >= 0:
                return val / 1e6
        except ValueError:
            pass
    m = FFMPEG_OUT_TIME_RE.match(fields.get("out_time", ""))
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return None


def _format_ffmpeg_speed(raw: str) -> str:
    s = (raw or "").strip()
    if not s or s == "N/A" or not s.endswith("x"):
        return ""
    try:
        val = float(s[:-1])
    except ValueError:
        return ""
    if val >= 10.0:
        return f"{val:.0f}x"
    if val >= 0.05:
        return f"{val:.1f}x"
    return ""


def _vob_bytes(paths) -> int:
    total = 0
    for p in paths or ():
        try:
            if os.path.exists(p):
                total += os.path.getsize(p)
        except OSError:
            pass
    return total


class _ProgressTracker:
    """
    Reports DVD-wide conversion percentage (weighted by VOB size so the main
    movie dominates small menus and extras) as either an inline TTY status line
    or throttled `[progress] NN% | ...` lines for the GUI importer log parser.
    """

    def __init__(self, total_bytes: int = 0, video_count: int = 1, stream=None, is_tty: bool | None = None):
        self.total_bytes = max(0, int(total_bytes))
        self.done_bytes = 0
        self.video_count = max(1, int(video_count))
        self._stream = stream if stream is not None else sys.stdout
        self._is_tty = bool(self._stream.isatty()) if is_tty is None else bool(is_tty)
        self._lock = threading.Lock()
        self._tty_active = False
        self._last_emit = 0.0
        self._last_line = ""

    def _overall_pct(self, group_bytes: int, local_frac: float) -> float:
        clamped = max(0.0, min(1.0, local_frac))
        if self.total_bytes > 0:
            frac = (self.done_bytes + max(0, group_bytes) * clamped) / self.total_bytes
        else:
            frac = clamped
        return min(99.9, max(0.0, int(frac * 1000) / 10.0))

    def _emit(self, pct: float | None, desc: str, force: bool = False) -> None:
        with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_emit) < 0.5:
                return
            pct_str = f"{pct:.1f}%" if pct is not None else "-"
            wire = f"[progress] {pct_str} | {desc}"
            if not force and wire == self._last_line:
                return
            self._last_emit = now
            self._last_line = wire
            if self._is_tty:
                self._stream.write(f"\r{desc}\x1b[K")
                self._stream.flush()
                self._tty_active = True
            else:
                self._stream.write(wire + "\n")
                self._stream.flush()

    def report(
        self,
        label: str,
        group_bytes: int,
        cur_sec: float,
        total_dur: float,
        speed: str = "",
        force: bool = False,
    ) -> None:
        cur_sec = max(0.0, float(cur_sec))
        total_dur = max(0.0, float(total_dur))
        if total_dur > 0:
            local_frac = min(1.0, cur_sec / total_dur)
            local_pct = min(99.9, int(local_frac * 1000) / 10.0)
            overall_pct = self._overall_pct(group_bytes, local_frac)
            cur_disp = min(cur_sec, total_dur)
            detail = f"{_format_duration(cur_disp)}/{_format_duration(total_dur)}"
            if speed:
                detail += f", {speed}"
            dominant = (self.video_count == 1) or (self.total_bytes > 0 and group_bytes >= 0.90 * self.total_bytes)
            if dominant:
                desc = f"Encoding {label}: {overall_pct:.1f}% ({detail})"
            else:
                desc = f"Encoding {overall_pct:.1f}% - {label} {local_pct:.1f}% ({detail})"
            self._emit(overall_pct, desc, force=force)
        else:
            detail = _format_duration(cur_sec) + (f", {speed}" if speed else "")
            pct = self._overall_pct(group_bytes, 0.0) if self.total_bytes > 0 else None
            self._emit(pct, f"Encoding {label} ({detail})", force=force)

    def status(self, desc: str) -> None:
        if self._is_tty:
            return
        pct = self._overall_pct(0, 0.0) if self.total_bytes > 0 else None
        self._emit(pct, desc, force=True)

    def clear_tty(self) -> None:
        with self._lock:
            if self._tty_active:
                self._stream.write("\r\x1b[K")
                self._stream.flush()
                self._tty_active = False

    def finish_unit(self, group_bytes: int) -> None:
        self.clear_tty()
        with self._lock:
            if self.total_bytes > 0:
                self.done_bytes = min(self.total_bytes, self.done_bytes + max(0, int(group_bytes)))
            self._last_emit = 0.0
            self._last_line = ""


def _run_ffmpeg_with_progress(cmd, on_progress=None, clear_tty=None):
    """
    Run ffmpeg with `-progress pipe:1`, draining stderr on a background thread
    so pipes cannot deadlock and preserving recent stderr lines on failure.
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        bufsize=1,
    )
    err_lines = []

    def drain_stderr():
        if not proc.stderr:
            return
        for raw in iter(proc.stderr.readline, ""):
            line = raw.rstrip("\r\n")
            if not line:
                continue
            if len(err_lines) >= 50:
                err_lines.pop(0)
            err_lines.append(line)
            if clear_tty is not None:
                clear_tty()
            print(line, file=sys.stderr, flush=True)

    err_t = threading.Thread(target=drain_stderr, name="tdvd-ffmpeg-stderr", daemon=True)
    err_t.start()
    try:
        fields = {}
        if proc.stdout:
            for raw in iter(proc.stdout.readline, ""):
                line = raw.strip()
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                fields[key] = val
                if key == "progress":
                    if on_progress is not None:
                        cur_sec = _parse_ffmpeg_time_us(fields)
                        if cur_sec is not None:
                            on_progress(cur_sec, _format_ffmpeg_speed(fields.get("speed", "")))
                    fields.clear()
        rc = proc.wait()
    except BaseException:
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    finally:
        err_t.join(timeout=2.0)
    return rc, err_lines


def _make_black_segment_mkv(out_mkv, dur, rate, width, height, sar_expr, audio_count,
                            crf, preset, tune_args, keyint_params):
    """
    Synthesize a black video + silent audio segment matching sibling segments
    so damaged/videoless VOB_IDs keep the menu or title timeline aligned.
    """
    audio_count = max(1, int(audio_count))
    cmd = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
        "-f", "lavfi", "-i", f"color=c=black:s={int(width)}x{int(height)}:r={rate}:d={dur:.6f}",
    ]
    maps = ["-map", "0:v:0"]
    for k in range(audio_count):
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        maps += ["-map", f"{k + 1}:a:0"]
    vf = f"setsar={sar_expr.replace(':', '/')}" if sar_expr else "setsar=1/1"
    cmd += [
        *maps,
        "-vf", vf,
        "-pix_fmt", "yuv420p",
        "-c:v", "libx264", "-crf", str(crf), "-preset", preset,
        "-a53cc", "0",
        *tune_args,
        "-x264-params", keyint_params,
        "-c:a", "pcm_f32le", "-ac", "2", "-ar", "48000",
        "-t", f"{dur:.6f}",
        out_mkv,
    ]
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL)
    return res.returncode == 0


def _write_segment_vob(seg, out_path, max_bytes=None):
    chunks = seg.get("chunks") or [(seg["vob_path"], seg["start_byte"], seg["end_byte"])]
    written = 0
    with open(out_path, "wb") as fout:
        for chunk_path, chunk_start, chunk_end in chunks:
            if max_bytes is not None and written >= max_bytes:
                break
            with open(chunk_path, "rb") as fin:
                fin.seek(chunk_start)
                remaining = chunk_end - chunk_start
                if max_bytes is not None:
                    remaining = min(remaining, max_bytes - written)
                while remaining > 0:
                    chunk = fin.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    fout.write(chunk)
                    remaining -= len(chunk)
                    written += len(chunk)


def _transcode_segmented_vob(segments, output_mkv, crf=18, preset="slow", sar=None, rate="30000/1001",
                             audio_ids=None, tune=None, is_menu=True, label=None, group_bytes=0,
                             progress=None):
    """
    Transcodes a menu or multi-segment VOB where individual VOB_IDs may be
    still-frame menus (1 I-frame held for N seconds) or have discontinuous PTS.
    Each VOB_ID segment is stretched/trimmed to its exact NV_PCK duration using tpad,
    then they're concatenated. Every segment gets the same audio tracks, one
    per entry of audio_ids (MPEG stream IDs, in DVD stream order): the
    segment's own stream padded to length, or silence where it has none.
    With no audio_ids, one track: the segment's first stream, or silence.

    Segments keep their audio uncompressed (32-bit float PCM, cut to the
    exact length; 16-bit would add dither, turning silence into noise the
    AAC encoder then spends bits on) and it's encoded to AAC once, after
    joining. Encoded segment by segment,
    every segment would start with the AAC encoder's priming samples, which
    nothing skips in the middle of a track: each later segment's sound would
    come out late.
    """
    keyint_params = "keyint=15:min-keyint=1:open-gop=0:scenecut=0" if is_menu else "keyint=30:min-keyint=1:open-gop=0:scenecut=0"
    tune_args = ["-tune", tune] if tune else []
    unit_label = label or os.path.splitext(os.path.basename(output_mkv))[0].lstrip(".")
    total_dur = sum(max(0.1, float(s["duration_sec"])) for s in segments)
    done_dur = 0.0
    captions = []
    fps_value = float(Fraction(rate))
    fallback_w = 720
    fallback_h = 480 if fps_value > 27.0 else 576
    fallback_sar = sar.replace(":", "/") if sar else ("8/9" if fps_value > 27.0 else "16/15")
    audio_count = len(audio_ids) if audio_ids else 1
    t0 = time.monotonic()

    try:
        with tempfile.TemporaryDirectory(prefix="tinydvd_seg_") as tmpdir:
            # Probe the first segment that has video so any synthetic black
            # replacement segment matches its sibling resolution and SAR for -c copy.
            for cand_seg in segments:
                if cand_seg.get("video_sectors", 1) > 0:
                    probe_path = os.path.join(tmpdir, "probe.vob")
                    try:
                        _write_segment_vob(cand_seg, probe_path, max_bytes=8 * 1024 * 1024)
                        probed = _probe_video_stream(probe_path, fmt="mpeg")
                    finally:
                        if os.path.exists(probe_path):
                            os.remove(probe_path)
                    if probed:
                        fallback_w = probed["width"]
                        fallback_h = probed["height"]
                        if not sar and probed["sar"]:
                            fallback_sar = probed["sar"].replace(":", "/")
                        break

            seg_mkvs = []
            if progress is not None:
                progress.report(unit_label, group_bytes, 0.0, total_dur, force=True)
            for idx, seg in enumerate(segments):
                dur = max(0.1, float(seg["duration_sec"]))
                seg_vob = os.path.join(tmpdir, f"seg_{idx:03d}.vob")
                seg_mkv = os.path.join(tmpdir, f"seg_{idx:03d}.mkv")

                if seg.get("video_sectors", 1) == 0:
                    if progress is not None:
                        progress.clear_tty()
                    print(f"[warning] Segment {idx} (VOB_ID {seg['vob_id']}) has no video sectors (damaged/padded); "
                          f"substituting black frame ({dur:.2f}s)")
                    if not _make_black_segment_mkv(
                        seg_mkv, dur, rate, fallback_w, fallback_h, fallback_sar, audio_count,
                        crf, preset, tune_args, keyint_params
                    ):
                        raise RuntimeError(f"FFmpeg fallback segment failed for segment {idx} (VOB_ID {seg['vob_id']})")
                    done_dur += dur
                    if progress is not None:
                        progress.report(unit_label, group_bytes, done_dur, total_dur)
                    seg_mkvs.append((seg_mkv, dur))
                    continue

                _write_segment_vob(seg, seg_vob)

                try:
                    vf = f"{DEINTERLACE_MENU},tpad=stop_mode=clone:stop_duration={dur:.6f},fps={rate},trim=duration={dur:.6f},setpts=PTS-STARTPTS"
                    if sar:
                        vf += f",setsar={sar.replace(':', '/')}"
                    seg_ids = present_audio_ids(seg_vob, "mpeg") if seg["audio_sectors"] > 0 else []
                    wanted = list(audio_ids) if audio_ids else [seg_ids[0] if seg_ids else None]
                    # The video filter (setpts=PTS-STARTPTS) starts the video at 0. Move
                    # the audio back by the same amount, so the two stay in sync, then
                    # pad or trim it to start at 0 too
                    shift = video_start_offset(seg_vob)
                    audio_filter = (f"asetpts=PTS-{shift:.6f}/TB,aresample=async=1:first_pts=0,"
                                    f"apad=whole_dur={dur:.6f}")
                    extra_input = []
                    audio_args = ["-map", "0:v:0"]
                    for k, sid in enumerate(wanted):
                        if sid is not None and sid in seg_ids:
                            # The segment's own stream, padded out to its full duration
                            audio_args += ["-map", f"0:i:{sid:#x}", f"-filter:a:{k}", audio_filter]
                        else:
                            # Not in this segment: silence, so every segment has the
                            # same tracks to concatenate
                            extra_input += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                            audio_args += ["-map", f"{len(extra_input) // 4}:a:0"]
                    audio_args += ["-t", f"{dur:.6f}"]
                    cmd = [
                        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
                        "-nostats", "-progress", "pipe:1",
                        "-fflags", "+discardcorrupt", "-err_detect", "ignore_err",
                        "-probesize", "50M", "-analyzeduration", "50M",
                        "-f", "mpeg", "-i", seg_vob,
                        *extra_input,
                        "-vf", vf,
                        *audio_args,
                        "-c:v", "libx264", "-crf", str(crf), "-preset", preset,
                        "-a53cc", "0",
                        *tune_args,
                        "-x264-params", keyint_params,
                        "-c:a", "pcm_f32le", "-ac", "2", "-ar", "48000",
                        seg_mkv
                    ]

                    on_seg_prog = (
                        (lambda cur_sec, spd, _base=done_dur, _dur=dur: progress.report(
                            unit_label, group_bytes, _base + min(cur_sec, _dur), total_dur, speed=spd
                        ))
                        if progress is not None else None
                    )
                    rc, _ = _run_ffmpeg_with_progress(
                        cmd,
                        on_progress=on_seg_prog,
                        clear_tty=progress.clear_tty if progress is not None else None,
                    )
                    if rc != 0:
                        if progress is not None:
                            progress.clear_tty()
                        print(f"[warning] Segment {idx} (VOB_ID {seg['vob_id']}) could not be decoded "
                              f"(likely damaged sectors); substituting black frame ({dur:.2f}s)")
                        if not _make_black_segment_mkv(
                            seg_mkv, dur, rate, fallback_w, fallback_h, fallback_sar, len(wanted),
                            crf, preset, tune_args, keyint_params
                        ):
                            raise RuntimeError(f"FFmpeg segment transcode failed for segment {idx} (VOB_ID {seg['vob_id']})")
                    else:
                        # The segment's frames start at done_dur in the joined video, and
                        # anything past its end was trimmed off
                        try:
                            captions += [(done_dur + t, data) for t, data in tinydvd_captions.read_captions(seg_vob)
                                         if -0.5 / fps_value < t < dur]
                        except RuntimeError as e:
                            print(f"[warning] Skipping closed captions for {unit_label} segment {idx}: {e}")
                finally:
                    if os.path.exists(seg_vob):
                        os.remove(seg_vob)
                done_dur += dur
                if progress is not None:
                    progress.report(unit_label, group_bytes, done_dur, total_dur)
                seg_mkvs.append((seg_mkv, dur))

            joined = os.path.join(tmpdir, "joined.mkv")
            if len(seg_mkvs) == 1:
                shutil.move(seg_mkvs[0][0], joined)
            else:
                concat_txt = os.path.join(tmpdir, "concat.txt")
                # Each segment's exact length, from the disc's navigation data: the
                # concat demuxer otherwise measures it, and the AAC encoder's extra
                # start-up samples make every segment look a little long, pushing
                # each later segment further from where the disc expects it
                with open(concat_txt, "w") as f:
                    for m, seg_dur in seg_mkvs:
                        f.write(f"file '{m}'\nduration {seg_dur:.6f}\n")
                cmd_concat = [
                    "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                    "-f", "concat", "-safe", "0", "-i", concat_txt,
                    "-c", "copy", joined
                ]
                res = subprocess.run(cmd_concat)
                if res.returncode != 0:
                    raise RuntimeError("FFmpeg segment concatenation failed")

            if progress is not None:
                progress.clear_tty()
                progress.status(f"Encoding {unit_label} audio...")
            # The audio, encoded once for the whole video
            res = subprocess.run([
                "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-nostats",
                "-i", joined, "-map", "0", "-c:v", "copy",
                "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000",
                output_mkv
            ])
            if res.returncode != 0:
                raise RuntimeError("FFmpeg audio encode failed")
            if captions:
                tinydvd_captions.save(captions_path(output_mkv), captions)
            if progress is not None:
                progress.finish_unit(group_bytes)
    finally:
        if progress is not None:
            progress.clear_tty()

    elapsed = time.monotonic() - t0
    print(f"[transcode] Encoded {unit_label} ({len(segments)} segments, {_format_duration(total_dur)}) in {_format_duration(elapsed)}")


def transcode_video(vob_paths, qpfile_path, output_mkv, keyframe_times=None, crf=18, preset="slow", tune="film", sar=None, segments=None, is_menu=False, rate="30000/1001", audio_ids=None, label=None, progress=None):
    """
    Run ffmpeg to encode companion video + audio into an MKV container.
    - Uses per-segment tpad encoding for menus or still-frame VOBs so every VOB_ID
      maps 1:1 to its NV_PCK timeline.
    - Uses byte-level concat: protocol for multi-file title VOBs (VTS_xx_1..N.VOB)
      to preserve continuous MPEG-PS timestamps without the 26-hour -f concat bug.
    """
    # Captions left by an earlier, interrupted run belong to that encode
    with contextlib.suppress(FileNotFoundError):
        os.remove(captions_path(output_mkv))

    if len(vob_paths) == 1:
        input_spec = os.path.abspath(vob_paths[0])
    else:
        input_spec = "concat:" + "|".join(os.path.abspath(p) for p in vob_paths)

    unit_label = label or os.path.splitext(os.path.basename(output_mkv))[0].lstrip(".")
    group_bytes = _vob_bytes(vob_paths)
    tracker = progress if progress is not None else _ProgressTracker(total_bytes=group_bytes, video_count=1)

    if needs_segmented_transcode(vob_paths, segments, is_menu):
        if audio_ids is None:
            audio_ids = sorted(present_audio_ids(input_spec))
        print(f"[ffmpeg] Encoding {len(segments)} VOB_ID segment(s) with still-frame/menu timeline preservation -> {os.path.basename(output_mkv)}")
        _transcode_segmented_vob(segments, output_mkv, crf=crf, preset=preset, sar=sar, rate=rate,
                                 audio_ids=audio_ids, tune=None if is_menu else tune, is_menu=is_menu,
                                 label=unit_label, group_bytes=group_bytes, progress=tracker)
        return

    keyframe_args = []
    if keyframe_times:
        if len(keyframe_times) <= 400:
            keyframe_args = ["-force_key_frames", ",".join(keyframe_times)]
        else:
            # Avoid giant command lines while still placing keyframes at segment boundaries
            if segments:
                seg_times = [f"{s['base_time_sec']:.3f}" for s in segments]
                keyframe_args = ["-force_key_frames", ",".join(seg_times)]

    # Audio tracks in DVD stream order; silence for a declared stream the
    # VOBs don't actually have, so track numbers stay aligned
    present = present_audio_ids(input_spec)
    ids = audio_ids if audio_ids is not None else sorted(present)
    filler_inputs, audio_maps = [], []
    for sid in ids:
        if sid in present:
            audio_maps += ["-map", f"0:i:{sid:#x}"]
        else:
            print(f"[transcode] Audio stream {sid:#x} is declared but missing; using silence")
            filler_inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            audio_maps += ["-map", f"{len(filler_inputs) // 4}:a:0"]
    if filler_inputs:
        audio_maps.append("-shortest")

    # The disc's navigation times count from the first video frame, so the
    # video starts at exactly 0 (setpts below). ffmpeg starts the file's
    # timeline at its earliest stream, often audio a few ms before the
    # video, so move the audio back by the same amount the video moves,
    # keeping the two in sync, then pad or trim it to start at 0 too
    shift = video_start_offset(input_spec)
    audio_filter = ["-af", f"asetpts=PTS-{shift:.6f}/TB,aresample=async=1:first_pts=0"] if ids else []

    cmd = [
        "ffmpeg", "-nostdin", "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
        "-fflags", "+discardcorrupt", "-err_detect", "ignore_err",
        "-probesize", "50M", "-analyzeduration", "50M",
        "-f", "mpeg",
        "-i", input_spec,
        *filler_inputs,
        "-map", "0:v:0",
        *audio_maps,
        "-c:v", "libx264",
        "-a53cc", "0",
        "-crf", str(crf),
        "-preset", preset,
        "-tune", tune,
        *keyframe_args,
        "-x264-params", "keyint=30:min-keyint=1:open-gop=0:scenecut=0",
        "-vf", "setpts=PTS-STARTPTS," + DEINTERLACE_TITLE + (f",setsar={sar.replace(':', '/')}" if sar else ""),
        "-enc_time_base:v", field_time_base(rate),
        *audio_filter,
        "-c:a", "aac",
        "-b:a", "192k",
        "-ac", "2",
        "-ar", "48000",
        output_mkv
    ]

    total_dur = sum(max(0.0, float(s["duration_sec"])) for s in segments) if segments else 0.0
    if total_dur > 0:
        print(f"[transcode] Encoding {unit_label} ({_format_duration(total_dur)})...")
    else:
        print(f"[transcode] Encoding {unit_label}...")

    # Closed captions don't survive ffmpeg's deinterlacer intact, so the
    # encode leaves them out and finish_video puts these back
    try:
        captions = tinydvd_captions.read_captions(input_spec)
    except RuntimeError as e:
        print(f"[warning] Skipping closed captions for {unit_label}: {e}")
        captions = []
    if captions:
        tinydvd_captions.save(captions_path(output_mkv), captions)

    t0 = time.monotonic()
    tracker.report(unit_label, group_bytes, 0.0, total_dur, force=True)
    try:
        rc, _ = _run_ffmpeg_with_progress(
            cmd,
            on_progress=lambda cur, spd: tracker.report(unit_label, group_bytes, cur, total_dur, speed=spd),
            clear_tty=tracker.clear_tty,
        )
    finally:
        tracker.clear_tty()
    if rc != 0:
        raise RuntimeError(f"FFmpeg transcode failed with exit code {rc}")
    tracker.finish_unit(group_bytes)

    elapsed = time.monotonic() - t0
    if total_dur > 0:
        avg_spd = f" ({total_dur / elapsed:.1f}x)" if elapsed >= 0.2 else ""
        print(f"[transcode] Encoded {unit_label} ({_format_duration(total_dur)}) in {_format_duration(elapsed)}{avg_spd}")
    else:
        print(f"[transcode] Encoded {unit_label} in {_format_duration(elapsed)}")


def _make_ref_bytes_for_vobu(vts_id, vobu):
    pts_nanos = vobu["pts_nanos"] if vobu else 0
    duration_nanos = vobu["duration_nanos"] if vobu else 500000000
    idx = vobu["index"] if vobu else 0
    return pack_mvob_video_ref(
        vts_id=vts_id,
        vobu_index=idx,
        pts_nanos=pts_nanos,
        duration_nanos=duration_nanos,
        is_idr=1
    )


def emit_mvob_files(vob_paths, vts_id, vobus, output_dir, keep_audio=False):
    """
    Emit compact VTS_xx_*.mvob (or VIDEO_TS.mvob) files:
    - NV_PCK sectors copied verbatim.
    - All video sectors in a VOBU are collapsed into a SINGLE 2048-byte
      mvob_video_ref_t sector (or a synthetic video ref sector is inserted if
      the VOBU had 0 raw video sectors, e.g. held menu still frames).
    - SPU (subtitle / menu button highlight bitmap) sectors copied verbatim.
    - Audio sectors are stripped by default (keep_audio=False) since audio is
      stored in the companion audio files, shrinking .mvob files by ~98.8%.
    """
    vobu_idx = 0
    current_vobu = None
    wrote_video_ref = True

    for vob_path in vob_paths:
        filename = os.path.basename(vob_path)
        base, _ = os.path.splitext(filename)
        base_upper = base.upper()
        out_mvob = os.path.join(output_dir, f"{base_upper}.mvob")
        out_vob_symlink = os.path.join(output_dir, f"{base_upper}.VOB")

        print(f"[mvob] Writing compact {out_mvob}...")
        with open(vob_path, "rb") as fin, open(out_mvob, "wb") as fout:
            while True:
                sector = fin.read(SECTOR_SIZE)
                if len(sector) < SECTOR_SIZE:
                    break

                if is_nv_pck(sector):
                    # If previous VOBU had no video sectors at all, emit a synthetic ref sector
                    if current_vobu is not None and not wrote_video_ref:
                        ref_bytes = _make_ref_bytes_for_vobu(vts_id, current_vobu)
                        fout.write(create_dummy_video_sector(ref_bytes))

                    # Verbatim write NV_PCK
                    fout.write(sector)
                    if vobu_idx < len(vobus):
                        current_vobu = vobus[vobu_idx]
                        vobu_idx += 1
                    wrote_video_ref = False
                elif is_video_sector(sector):
                    # Write ONLY the first video sector of the VOBU (hollowed with mvob_video_ref_t)
                    # and skip the rest of the VOBU's video sectors
                    if not wrote_video_ref:
                        ref_bytes = _make_ref_bytes_for_vobu(vts_id, current_vobu)
                        hollowed = hollow_video_sector(sector, ref_bytes)
                        fout.write(hollowed)
                        wrote_video_ref = True
                elif is_spu_sector(sector):
                    # Subpicture / menu button overlay sector: copy verbatim
                    fout.write(sector)
                elif is_audio_sector(sector):
                    if keep_audio:
                        fout.write(sector)
                else:
                    # Other system sectors if any
                    if keep_audio:
                        fout.write(sector)

            # Flush synthetic video ref if the last VOBU in this file had 0 video sectors
            if current_vobu is not None and not wrote_video_ref:
                ref_bytes = _make_ref_bytes_for_vobu(vts_id, current_vobu)
                fout.write(create_dummy_video_sector(ref_bytes))
                wrote_video_ref = True

        # Older versions also made a VTS_xx_x.VOB -> .mvob symlink. Nothing
        # needs it, and it made DVD tools read the .mvob as a real VOB, so
        # remove one left in a folder being converted again
        if os.path.islink(out_vob_symlink) and os.readlink(out_vob_symlink) == f"{base_upper}.mvob":
            os.remove(out_vob_symlink)


def copy_ifo_and_bup(input_dir, output_dir):
    """
    Copy all .IFO and .BUP files matching the original DVD structure,
    repairing any missing or corrupt .IFO from its valid .BUP backup.
    """
    copied = 0
    for pattern in ("*.IFO", "*.BUP"):
        for fpath in find_dvd_files(input_dir, pattern):
            shutil.copy2(fpath, os.path.join(output_dir, os.path.basename(fpath).upper()))
            copied += 1
    for fname in sorted(os.listdir(output_dir)):
        if not fname.upper().endswith(".BUP"):
            continue
        bup_path = os.path.join(output_dir, fname)
        ifo_name = os.path.splitext(fname)[0] + ".IFO"
        ifo_path = os.path.join(output_dir, ifo_name)
        magic = _expected_ifo_magic(ifo_name)
        if not _is_valid_ifo_file(ifo_path, magic) and _is_valid_ifo_file(bup_path, magic):
            shutil.copy2(bup_path, ifo_path)
            print(f"[recovery] Repaired {ifo_name} from {fname}")
    print(f"[transcode] Copied {copied} IFO/BUP navigation metadata files.")


def _vob_input_spec(vob_paths):
    if len(vob_paths) == 1:
        return os.path.abspath(vob_paths[0])
    return "concat:" + "|".join(os.path.abspath(p) for p in vob_paths)


def _cleanup_failed_video(output_dir, base_name, vts_id=None):
    """Remove partial artifacts for a single failed menu or title without touching sibling videos."""
    candidates = [
        work_path(output_dir, f"{base_name}_VIDEO.mp4"),
        captions_path(work_path(output_dir, f"{base_name}_VIDEO.mp4")),
        os.path.join(output_dir, f"{base_name}_VIDEO.mp4"),
    ]
    if vts_id is not None:
        candidates.append(os.path.join(output_dir, f"vts_{vts_id:02d}_keyframes.txt"))
    audio_re = re.compile(rf"^{re.escape(base_name)}_AUDIO_\d+\.mp4$", re.IGNORECASE)
    if vts_id is not None:
        mvob_re = re.compile(rf"^{re.escape(base_name)}_[1-9]\d*\.mvob$", re.IGNORECASE)
    else:
        mvob_re = re.compile(rf"^{re.escape(base_name)}\.mvob$", re.IGNORECASE)
    try:
        for fname in os.listdir(output_dir):
            if audio_re.match(fname) or mvob_re.match(fname):
                candidates.append(os.path.join(output_dir, fname))
    except OSError:
        pass
    for path in candidates:
        with contextlib.suppress(OSError):
            os.remove(path)


def _record_skipped_video(label, skipped_videos):
    if skipped_videos is not None and label not in skipped_videos:
        skipped_videos.append(label)


def process_vmgm(input_dir, output_dir, fps=None, crf=18, preset="slow", sar=None, keep_audio=False, progress=None,
                 damaged_ranges=None, skipped_videos=None):
    """Process VIDEO_TS.VOB (VMGM domain) if present."""
    vmgm_vobs = find_dvd_files(input_dir, "VIDEO_TS.VOB")
    if not vmgm_vobs:
        return

    print("\n=== Processing VMGM Menu (VIDEO_TS.VOB) ===")
    fps, rate = video_rate(input_dir, "VIDEO_TS.IFO", 0x100, fps)
    raw_dmg = []
    vobus, _, segments = scan_vts_vobus(vmgm_vobs, fps, return_segments=True, damaged_out=raw_dmg)
    if vobus:
        if _probe_video_stream(_vob_input_spec(vmgm_vobs), fmt="mpeg") is None:
            print("[warning] VMGM menu has no decodable video (damaged or empty VOBs); skipping menu")
            if progress is not None:
                progress.finish_unit(_vob_bytes(vmgm_vobs))
            _record_skipped_video("VIDEO_TS", skipped_videos)
            return
        if raw_dmg:
            _record_damaged_ranges("VIDEO_TS", raw_dmg, damaged_ranges, _segments_duration_sec(segments, vobus))
        output_mkv = work_path(output_dir, "VIDEO_TS_VIDEO.mp4")
        audio_ids = audio_track_ids(dvd_audio_stream_ids(input_dir, "VIDEO_TS.IFO", 0x102),
                                    present_audio_ids(vmgm_vobs[0]))
        try:
            transcode_video(
                vob_paths=vmgm_vobs,
                qpfile_path=None,
                output_mkv=output_mkv,
                crf=crf,
                preset=preset,
                sar=sar,
                segments=segments,
                is_menu=True,
                rate=rate,
                audio_ids=audio_ids,
                label="VMGM menu",
                progress=progress
            )
            if progress is not None:
                progress.status("Splitting VMGM menu into MP4 tracks...")
            finish_video(output_mkv, output_dir, "VIDEO_TS_VIDEO.mp4")
            if progress is not None:
                progress.status("Writing VMGM menu navigation data...")
            emit_mvob_files(vmgm_vobs, 0, vobus, output_dir, keep_audio=keep_audio)
        except RuntimeError as e:
            print(f"[warning] Could not decode VMGM menu (damaged video: {e}); skipping menu")
            _cleanup_failed_video(output_dir, "VIDEO_TS")
            if progress is not None:
                progress.finish_unit(_vob_bytes(vmgm_vobs))
            _record_skipped_video("VIDEO_TS", skipped_videos)
    else:
        print("[warning] VMGM menu has no navigation packs (damaged or empty VOBs); skipping menu")
        if progress is not None:
            progress.finish_unit(_vob_bytes(vmgm_vobs))
        _record_skipped_video("VIDEO_TS", skipped_videos)


def process_vts(input_dir, output_dir, vts_id, fps=None, crf=18, preset="slow", tune="film", sar=None, keep_audio=False, progress=None,
                damaged_ranges=None, skipped_videos=None):
    print(f"\n=== Processing Video Title Set VTS_{vts_id:02d} ===")

    vob_files = find_dvd_files(input_dir, f"VTS_{vts_id:02d}_[1-9]*.VOB")
    menu_vobs = find_dvd_files(input_dir, f"VTS_{vts_id:02d}_0.VOB")

    if not vob_files and not menu_vobs:
        print(f"Notice: No VOB files found for VTS_{vts_id:02d}")
        return

    # If menu VOB exists, encode VTS_xx_0_VIDEO.mp4 (+ audio) and emit compact VTS_xx_0.mvob
    if menu_vobs:
        print(f"[transcode] Processing menu VOB: {menu_vobs[0]}")
        menu_fps, menu_rate = video_rate(input_dir, f"VTS_{vts_id:02d}_0.IFO", 0x100, fps)
        menu_raw_dmg = []
        menu_vobus, _, menu_segments = scan_vts_vobus(menu_vobs, menu_fps, return_segments=True, damaged_out=menu_raw_dmg)
        if menu_vobus:
            if _probe_video_stream(_vob_input_spec(menu_vobs), fmt="mpeg") is None:
                print(f"[warning] VTS_{vts_id:02d} menu has no decodable video (damaged or empty VOBs); skipping menu")
                if progress is not None:
                    progress.finish_unit(_vob_bytes(menu_vobs))
                _record_skipped_video(f"VTS_{vts_id:02d}_0", skipped_videos)
            else:
                if menu_raw_dmg:
                    _record_damaged_ranges(
                        f"VTS_{vts_id:02d}_0",
                        menu_raw_dmg,
                        damaged_ranges,
                        _segments_duration_sec(menu_segments, menu_vobus),
                    )
                menu_mkv = work_path(output_dir, f"VTS_{vts_id:02d}_0_VIDEO.mp4")
                menu_audio = audio_track_ids(dvd_audio_stream_ids(input_dir, f"VTS_{vts_id:02d}_0.IFO", 0x102),
                                             present_audio_ids(menu_vobs[0]))
                try:
                    transcode_video(
                        vob_paths=menu_vobs,
                        qpfile_path=None,
                        output_mkv=menu_mkv,
                        crf=crf,
                        preset=preset,
                        sar=sar,
                        segments=menu_segments,
                        is_menu=True,
                        rate=menu_rate,
                        audio_ids=menu_audio,
                        label=f"VTS_{vts_id:02d} menu",
                        progress=progress
                    )
                    if progress is not None:
                        progress.status(f"Splitting VTS_{vts_id:02d} menu into MP4 tracks...")
                    finish_video(menu_mkv, output_dir, f"VTS_{vts_id:02d}_0_VIDEO.mp4")
                    if progress is not None:
                        progress.status(f"Writing VTS_{vts_id:02d} menu navigation data...")
                    emit_mvob_files(menu_vobs, vts_id, menu_vobus, output_dir, keep_audio=keep_audio)
                except RuntimeError as e:
                    print(f"[warning] Could not decode VTS_{vts_id:02d} menu (damaged video: {e}); skipping menu")
                    _cleanup_failed_video(output_dir, f"VTS_{vts_id:02d}_0")
                    if progress is not None:
                        progress.finish_unit(_vob_bytes(menu_vobs))
                    _record_skipped_video(f"VTS_{vts_id:02d}_0", skipped_videos)
        else:
            print(f"[warning] VTS_{vts_id:02d} menu has no navigation packs (damaged or empty VOBs); skipping menu")
            if progress is not None:
                progress.finish_unit(_vob_bytes(menu_vobs))
            _record_skipped_video(f"VTS_{vts_id:02d}_0", skipped_videos)

    if not vob_files:
        return

    # Scan VOBU keyframes and segments
    title_fps, title_rate = video_rate(input_dir, f"VTS_{vts_id:02d}_0.IFO", 0x200, fps)
    title_raw_dmg = []
    vobus, keyframes, segments = scan_vts_vobus(vob_files, title_fps, return_segments=True, damaged_out=title_raw_dmg)
    if _probe_video_stream(_vob_input_spec(vob_files), fmt="mpeg") is None:
        print(f"[warning] VTS_{vts_id:02d} has no decodable video (damaged or empty VOBs); skipping title set")
        if progress is not None:
            progress.finish_unit(_vob_bytes(vob_files))
        _record_skipped_video(f"VTS_{vts_id:02d}", skipped_videos)
        return
    if title_raw_dmg:
        _record_damaged_ranges(
            f"VTS_{vts_id:02d}",
            title_raw_dmg,
            damaged_ranges,
            _segments_duration_sec(segments, vobus),
        )
    if not keyframes:
        keyframes = [0]

    qpfile_path = os.path.join(output_dir, f"vts_{vts_id:02d}_keyframes.txt")
    generate_qpfile(keyframes, qpfile_path)

    # Encode, then split into the package's MP4s
    keyframe_times = [f"{v['time_sec']:.3f}" for v in vobus]
    seen_times = set()
    unique_times = []
    for t in keyframe_times:
        if t not in seen_times:
            seen_times.add(t)
            unique_times.append(t)

    output_mkv = work_path(output_dir, f"VTS_{vts_id:02d}_VIDEO.mp4")
    title_audio = dvd_audio_stream_ids(input_dir, f"VTS_{vts_id:02d}_0.IFO", 0x202)
    try:
        transcode_video(
            vob_paths=vob_files,
            qpfile_path=qpfile_path,
            output_mkv=output_mkv,
            keyframe_times=unique_times,
            crf=crf,
            preset=preset,
            tune=tune,
            sar=sar,
            segments=segments,
            is_menu=False,
            rate=title_rate,
            audio_ids=title_audio,
            label=f"VTS_{vts_id:02d}",
            progress=progress
        )
        if progress is not None:
            progress.status(f"Splitting VTS_{vts_id:02d} into MP4 tracks...")
        finish_video(output_mkv, output_dir, f"VTS_{vts_id:02d}_VIDEO.mp4")

        # Emit compact MVOB files
        if progress is not None:
            progress.status(f"Writing VTS_{vts_id:02d} navigation data...")
        emit_mvob_files(vob_files, vts_id, vobus, output_dir, keep_audio=keep_audio)
    except RuntimeError as e:
        print(f"[warning] Could not decode VTS_{vts_id:02d} (damaged video: {e}); skipping title set")
        _cleanup_failed_video(output_dir, f"VTS_{vts_id:02d}", vts_id=vts_id)
        if progress is not None:
            progress.finish_unit(_vob_bytes(vob_files))
        _record_skipped_video(f"VTS_{vts_id:02d}", skipped_videos)


@contextlib.contextmanager
def resolve_dvd_source(input_path, work_dir=None):
    """
    Resolves input_path to a directory containing DVD files:
    - If a directory is provided, yields it directly.
    - If a single .VOB or .IFO file is provided, yields its containing folder.
    - If an ISO (.iso, .img) is provided, automatically mounts it (on macOS/Linux)
      or extracts it, and cleans up on exit.
    """
    if os.path.isdir(input_path):
        yield input_path
        return

    if os.path.isfile(input_path):
        filename = os.path.basename(input_path).upper()
        if filename.endswith(".VOB") or filename.endswith(".IFO") or filename.endswith(".BUP"):
            parent = os.path.dirname(os.path.abspath(input_path))
            print(f"[source] File passed; using parent directory: {parent}")
            yield parent
            return

        ext = os.path.splitext(input_path)[1].lower()
        if ext in [".iso", ".img", ".nrg"]:
            print(f"[source] ISO file detected: {input_path}")
            mountpoint = None
            extracted = False
            if sys.platform == "darwin":
                cmd = ["hdiutil", "attach", "-nobrowse", "-readonly", input_path]
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                if res.returncode == 0:
                    for line in res.stdout.strip().splitlines():
                        parts = [p.strip() for p in line.split("\t") if p.strip()]
                        for part in reversed(parts):
                            if os.path.isdir(part):
                                mountpoint = part
                                break
                        if mountpoint:
                            break
                    if not mountpoint:
                        tokens = res.stdout.strip().split()
                        for tok in reversed(tokens):
                            if os.path.isdir(tok):
                                mountpoint = tok
                                break
            elif sys.platform.startswith("linux"):
                if shutil.which("7z"):
                    # Next to the output, not in /tmp, which may be small or in RAM
                    tmp_extract = tempfile.mkdtemp(prefix=".tdvd_iso_", dir=work_dir)
                    res = subprocess.run(["7z", "x", f"-o{tmp_extract}", input_path],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if res.returncode == 0:
                        mountpoint = tmp_extract
                        extracted = True
                    else:
                        shutil.rmtree(tmp_extract, ignore_errors=True)
                else:
                    raise ValueError(
                        f"Cannot read ISO image '{input_path}' directly on Linux because '7z' is not installed. "
                        "Mount the ISO first and import the mounted folder, or install p7zip/7zip."
                    )

            if mountpoint and os.path.isdir(mountpoint):
                print(f"[source] Successfully mounted ISO at: {mountpoint}")
                try:
                    yield mountpoint
                finally:
                    print(f"[source] Cleaning up mount: {mountpoint}")
                    if extracted:
                        shutil.rmtree(mountpoint, ignore_errors=True)
                    elif sys.platform == "darwin":
                        subprocess.run(["hdiutil", "detach", mountpoint, "-force"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return

    raise ValueError(f"Could not resolve DVD source at '{input_path}'. Must be a directory, an ISO image, or a VOB/IFO file.")


def is_already_converted_dir(path):
    """Returns True if path is a directory that already contains .mvob files and their videos."""
    if not os.path.isdir(path):
        return False
    entries = os.listdir(path)
    has_mvob = any(f.lower().endswith(".mvob") for f in entries)
    has_video = any(tinydvd_mp4.VIDEO_MEMBER_RE.match(f) for f in entries)
    return has_mvob and has_video


def pick_thumbnail(source_dir):
    """
    PNG bytes for the package thumbnail: the source's own thumbnail.png, or a
    frame picked the same way the file-manager thumbnailer picks one.
    """
    existing = tinydvd_archive.read_thumbnail(source_dir)
    if existing:
        return existing
    here = os.path.dirname(os.path.realpath(__file__))
    thumbnailer = os.path.join(here, "tinydvd-thumbnailer.py")
    if not os.path.isfile(thumbnailer):
        print("[package] tinydvd-thumbnailer not found; no thumbnail")
        return None
    fd, tmp_png = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        cmd = [sys.executable, thumbnailer, "--frame-only", "-s", "0", source_dir, tmp_png]
        if subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            with open(tmp_png, "rb") as f:
                data = f.read()
            if data:
                return data
        print("[package] Couldn't pick a thumbnail frame; no thumbnail")
        return None
    finally:
        os.unlink(tmp_png)


# Archive member order: navigation data first, then the small files, then
# the large videos, so the player finds what it needs near the start
PACKAGE_ORDER = {".ifo": 0, ".bup": 0, ".json": 1, ".vtt": 1, ".png": 1, ".jpg": 1, ".jpeg": 1,
                 ".mvob": 2, ".mp4": 3, ".txt": 4}


def package_tdvd_archive(source_dir, output_archive_path, extra=None):
    """
    Write a TinyDVD directory to a single uncompressed (ZIP_STORED) archive,
    which the player reads in place. extra is {name: bytes} of members to add
    or to use instead of the source's own files of the same name.
    """
    extra = dict(extra or {})
    extra_lower = {name.lower() for name in extra}
    files = []
    for fname in sorted(os.listdir(source_dir)):
        fpath = os.path.join(source_dir, fname)
        prio = PACKAGE_ORDER.get(os.path.splitext(fname)[1].lower())
        if (prio is None or fname.startswith(".") or fname.lower() in extra_lower
                or os.path.islink(fpath) or not os.path.isfile(fpath)):
            continue
        files.append((prio, fname, fpath))
    files.sort()

    print(f"\n[package] Creating archive {output_archive_path} ({len(files) + len(extra)} files, uncompressed)...")
    tinydvd_archive.create_archive(output_archive_path, [(fname, fpath) for _, fname, fpath in files], extra)
    total_mb = os.path.getsize(output_archive_path) / (1024.0 * 1024.0)
    print(f"[package] Wrote {output_archive_path} ({total_mb:.1f} MB)")


def _discover_vts_ids(input_path):
    vts_ids = set()
    for _root, _dirs, files in os.walk(input_path):
        for f in files:
            f_upper = f.upper()
            if f_upper.startswith("VTS_") and f_upper.endswith((".VOB", ".IFO", ".BUP")):
                parts = f_upper.split("_")
                if len(parts) >= 2 and parts[1].isdigit():
                    vts_ids.add(int(parts[1]))
    return sorted(vts_ids) if vts_ids else [1]


def run_conversion_to_dir(raw_input, target_dir, args):
    os.makedirs(target_dir, exist_ok=True)
    work_dir = os.path.dirname(os.path.abspath(target_dir.rstrip("/")))
    with resolve_dvd_source(raw_input, work_dir) as input_path:
        copy_ifo_and_bup(input_path, target_dir)

        groups = []
        if args.vts is None or args.vts == 0:
            groups.append(find_dvd_files(input_path, "VIDEO_TS.VOB"))
        if args.vts is None:
            vts_ids = _discover_vts_ids(input_path)
        elif args.vts != 0:
            vts_ids = [args.vts]
        else:
            vts_ids = []
        for vid in vts_ids:
            groups.append(find_dvd_files(input_path, f"VTS_{vid:02d}_0.VOB"))
            groups.append(find_dvd_files(input_path, f"VTS_{vid:02d}_[1-9]*.VOB"))
        non_empty = [g for g in groups if g]
        tracker = _ProgressTracker(
            total_bytes=sum(_vob_bytes(g) for g in non_empty),
            video_count=len(non_empty),
        )

        damaged_ranges = []
        skipped_videos = []
        if args.vts is not None:
            if args.vts == 0:
                process_vmgm(input_path, target_dir, args.fps, args.crf, args.preset, args.sar,
                             keep_audio=args.keep_mvob_audio, progress=tracker,
                             damaged_ranges=damaged_ranges, skipped_videos=skipped_videos)
            else:
                process_vts(input_path, target_dir, args.vts, args.fps, args.crf, args.preset, args.tune,
                            args.sar, keep_audio=args.keep_mvob_audio, progress=tracker,
                            damaged_ranges=damaged_ranges, skipped_videos=skipped_videos)
        else:
            process_vmgm(input_path, target_dir, args.fps, args.crf, args.preset, args.sar,
                         keep_audio=args.keep_mvob_audio, progress=tracker,
                         damaged_ranges=damaged_ranges, skipped_videos=skipped_videos)
            for vid in vts_ids:
                process_vts(input_path, target_dir, vid, args.fps, args.crf, args.preset, args.tune,
                            args.sar, keep_audio=args.keep_mvob_audio, progress=tracker,
                            damaged_ranges=damaged_ranges, skipped_videos=skipped_videos)

        if non_empty and not any(tinydvd_mp4.VIDEO_MEMBER_RE.match(f) for f in os.listdir(target_dir)):
            raise RuntimeError("No decodable video could be recovered from the disc.")
        return damaged_ranges, skipped_videos


def output_candidates(desired_path, year):
    """
    Archive names to try, in order, so an existing archive is never
    overwritten: the desired name, then '<name> (<year>)', then '<name> (2)',
    '<name> (3)', and so on. Yields (path, copy number or None).
    """
    stem, ext = os.path.splitext(desired_path)
    yield desired_path, None
    if year and f"({year})" not in os.path.basename(stem):
        yield f"{stem} ({year}){ext}", None
        stem = f"{stem} ({year})"
    n = 2
    while True:
        yield f"{stem} ({n}){ext}", n
        n += 1


def _meta_bytes(meta):
    return json.dumps(meta, indent=2, ensure_ascii=False).encode("utf-8")


def build_archive(source_dir, desired_path, meta, replace=False):
    """
    Package source_dir as a .tdvd under desired_path or the first free
    variant of it; or, if replace (which the user must have confirmed), as
    desired_path whether or not it exists. The archive is written to a hidden
    temporary file and only then moved into place, so the library never sees
    a half-written archive, and a replaced one survives a failed conversion.
    Returns the path written.
    """
    parent = os.path.dirname(desired_path) or "."
    try:
        year = int(meta.get("year") or 0)
    except (TypeError, ValueError):
        year = 0
    base_title = str(meta.get("title") or "").strip()

    candidates = output_candidates(desired_path, year)
    cand, copy_no = next(candidates)
    while os.path.exists(cand) and not (replace and cand == desired_path):
        cand, copy_no = next(candidates)

    def meta_for(n):
        if not meta:
            return {}
        out = dict(meta)
        if n and base_title:
            out["title"] = f"{base_title} ({n})"
        return out

    extra = {}
    thumb = pick_thumbnail(source_dir)
    if thumb:
        extra[tinydvd_archive.THUMBNAIL_NAME] = thumb
    if meta:
        extra[tinydvd_archive.METADATA_NAME] = _meta_bytes(meta_for(copy_no))

    fd, tmp = tempfile.mkstemp(prefix=".tdvd_tmp_", suffix=os.path.splitext(desired_path)[1] or ".tdvd", dir=parent)
    os.close(fd)
    try:
        package_tdvd_archive(source_dir, tmp, extra)
        if replace and cand == desired_path:
            replaced = os.path.exists(desired_path)
            os.chmod(tmp, tinydvd_archive.NEW_FILE_MODE)
            os.replace(tmp, desired_path)
            if replaced:
                print(f"[replace] Replaced the existing {os.path.basename(desired_path)}, as confirmed")
            return desired_path
        while True:
            if cand != desired_path:
                print(f"[duplicate] An archive already has that name; saving as {cand}")
            if tinydvd_archive.place_without_overwrite(tmp, cand):
                return cand
            # Another import took the name since we checked: use the next one
            cand, n = next(candidates)
            while os.path.exists(cand):
                cand, n = next(candidates)
            if meta and n != copy_no:
                copy_no = n
                tinydvd_archive.rewrite_archive(tmp, {tinydvd_archive.METADATA_NAME: _meta_bytes(meta_for(n))})
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def confirm_replace(output_path, is_single_file, replace_flag):
    """
    Whether to replace an existing TinyDVD at output_path. Never without the
    user's say: --replace, or (in a terminal) a yes to a question naming it.
    Asked before converting, not after. Without it, a new .tdvd is saved
    beside the old one, and a TinyDVD folder isn't written into at all.
    """
    exists = os.path.exists(output_path) if is_single_file else (
        os.path.isdir(output_path) and bool(tinydvd_archive.list_members(output_path)))
    if not exists or replace_flag:
        return replace_flag
    name = os.path.basename(output_path)
    if is_single_file:
        question = (f"{name} already exists. Replace it? "
                    f"(Otherwise the new one is saved beside it.) [y/N] ")
    else:
        question = f"The folder {name} already has files in it. Write the TinyDVD over them? [y/N] "
    answer = ""
    if sys.stdin.isatty():
        try:
            answer = input(question).strip().lower()
        except EOFError:
            answer = ""
    if answer in ("y", "yes"):
        return True
    if not is_single_file:
        sys.exit(f"Not writing into {output_path}, which already has files in it "
                 "(pass --replace to write over them, or choose another folder).")
    print(f"[duplicate] {name} already exists; the new one will be saved beside it")
    return False


def _delete_temporary_rip(path):
    """
    The importer rips a disc into a hidden .tdvd_rip_* folder. Once it's
    converted, the rip isn't needed, so delete it before packaging: packaging
    briefly holds two copies of the converted files, and the rip on top of
    that would need far more free space. Refuses anything not in such a folder.
    """
    real = os.path.realpath(path)
    if not any(p.startswith(".tdvd_rip_") for p in real.split(os.sep)):
        print(f"[warning] Not deleting {path}: it isn't a temporary rip", file=sys.stderr)
        return
    print(f"[cleanup] Deleting the ripped disc ({real}); it's converted")
    shutil.rmtree(real, ignore_errors=True)


def _exit_on_sigterm(signum, _frame):
    # Cancelling an import sends SIGTERM. Exit through SystemExit so the
    # staging folder, partial archive and ISO mount are cleaned up
    raise SystemExit(128 + signum)


def main():
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(
        prog="convert-to-tinydvd",
        description="convert-to-tinydvd: Converts a DVD directory or ISO into a single-file .tdvd archive (or directory)."
    )
    parser.add_argument("input", help="Source DVD directory, ISO file, or existing tinydvd directory")
    parser.add_argument("output", help="Output .tdvd / .tinydvd file (or output directory)")
    parser.add_argument("--vts", type=int, default=None, help="Specific VTS title set ID to process (default: all)")
    parser.add_argument("--fps", type=float, default=None,
                        help="Force this frame rate. By default it's read from the disc: "
                             "29.97 for NTSC, 25 for PAL.")
    parser.add_argument("--crf", type=int, default=18, help="x264 CRF quality level (default: 18)")
    parser.add_argument("--preset", default="slow", help="x264 encoding preset (default: slow)")
    parser.add_argument("--tune", default="film", help="x264 tune option (default: film)")
    parser.add_argument("--sar", default=None,
                        help="Force this sample (pixel) aspect ratio on every video, e.g. 32:27. "
                             "By default each video keeps its own: discs mix 4:3 and 16:9 video, "
                             "often 4:3 warning screens before a widescreen movie.")
    parser.add_argument("--keep-mvob-audio", action="store_true", help="Also retain raw audio sectors inside .mvob files")
    parser.add_argument("--delete-rip-before-packaging", action="store_true",
                        help=argparse.SUPPRESS)  # for the importer's own temporary rip only
    parser.add_argument("--rip-warning", action="append", default=[],
                        help=argparse.SUPPRESS)  # recorded in metadata.json when a rip had read errors
    parser.add_argument("--disc-mastered", default="", metavar="YYYY-MM-DD",
                        help="When the disc was mastered, if the input doesn't say (it's read from ISO "
                             "images and drives); helps pick the right film among remakes")
    parser.add_argument("--replace", action="store_true",
                        help="Replace the output .tdvd if it exists (by default the new one is saved "
                             "beside it, as '<name> (2).tdvd')")
    parser.add_argument("--skip-enrichment", action="store_true",
                        help="Don't look up the movie's details (director, cast, genres, overview, year) online. "
                             "The lookup sends only the title, to Wikidata/Wikipedia and any service you give a key for.")
    parser.add_argument("--tmdb-key", default=os.environ.get("TMDB_API_KEY", ""),
                        help="Your TMDb API key (or set TMDB_API_KEY)")
    parser.add_argument("--omdb-key", default=os.environ.get("OMDB_API_KEY", ""),
                        help="Your OMDb API key (or set OMDB_API_KEY)")

    args = parser.parse_args()

    raw_input = os.path.abspath(args.input)
    output_path = os.path.abspath(args.output)
    is_single_file = tinydvd_archive.is_tdvd_path(output_path)

    print("convert-to-tinydvd")
    print(f"Input:  {raw_input}")
    print(f"Output: {output_path}")

    def lookup_meta(source_dir, damaged_ranges=None, skipped_videos=None):
        """Metadata for the archive: looked up online, or the source's own."""
        existing = tinydvd_archive.read_metadata(source_dir)
        meta = existing
        if not args.skip_enrichment:
            print("\n[metadata] Looking up movie details...")
            mastered = args.disc_mastered or tinydvd_archive.read_volume_info(raw_input).mastered
            try:
                meta = tinydvd_metadata.enrich_movie(
                    source_dir, title_hint_path=output_path, tmdb_key=args.tmdb_key,
                    omdb_key=args.omdb_key, write=False, mastered=mastered)
            except Exception as e:
                print(f"[warning] Metadata lookup failed: {e}", file=sys.stderr)
                meta = existing
        if args.rip_warning:
            meta = dict(meta) if meta else {}
            meta["rip_warnings"] = list(args.rip_warning)
        if damaged_ranges:
            meta = dict(meta) if meta else {}
            meta["damaged_ranges"] = list(damaged_ranges)
        if skipped_videos:
            meta = dict(meta) if meta else {}
            meta["skipped_videos"] = list(skipped_videos)
        return meta

    replace = confirm_replace(output_path, is_single_file, args.replace)
    damaged_ranges, skipped_videos = [], []

    if is_single_file:
        parent_dir = os.path.dirname(output_path) or "."
        os.makedirs(parent_dir, exist_ok=True)
        if is_already_converted_dir(raw_input):
            output_path = build_archive(raw_input, output_path, lookup_meta(raw_input), replace)
        else:
            with tempfile.TemporaryDirectory(prefix=".tdvd_stage_", dir=parent_dir) as stage_dir:
                damaged_ranges, skipped_videos = run_conversion_to_dir(raw_input, stage_dir, args)
                if args.delete_rip_before_packaging:
                    _delete_temporary_rip(raw_input)
                output_path = build_archive(
                    stage_dir, output_path, lookup_meta(stage_dir, damaged_ranges, skipped_videos), replace
                )
    else:
        damaged_ranges, skipped_videos = run_conversion_to_dir(raw_input, output_path, args)
        meta = lookup_meta(output_path, damaged_ranges, skipped_videos)
        if meta and (not args.skip_enrichment or args.rip_warning or damaged_ranges or skipped_videos):
            tinydvd_metadata.write_metadata(output_path, meta)

    print(f"[output] Final archive: {output_path}")
    print("\nConversion completed successfully!")
    _print_damage_summary(damaged_ranges, skipped_videos)


if __name__ == "__main__":
    try:
        main()
    except OSError as e:
        if e.errno != errno.EIO:
            raise
        # Most often a mounted commercial DVD: its video is CSS-encrypted and
        # the drive won't hand over those sectors without authentication
        print(f"\nError: couldn't read {e.filename or 'the input'} (input/output error).", file=sys.stderr)
        print("If this is a mounted DVD, its video may be encrypted: import it with TinyDVD,\n"
              "which reads it from the drive through libdvdread, or rip it first.\n"
              "Otherwise the disc may be scratched or dirty.",
              file=sys.stderr)
        sys.exit(1)
