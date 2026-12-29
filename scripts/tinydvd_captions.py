"""
Closed captions (CEA-608, a DVD's "line 21" captions) in TinyDVD's video files.

A DVD carries line-21 captions as user data in its MPEG-2 video, and an H.264
file carries them much the same way: A53 SEI messages in the frames, which
FFmpeg (so mpv) and hls.js read. ffmpeg copies them across while encoding, but
not reliably through a deinterlacer:

- yadif and bwdif re-time captions for the frame rate they declare. Soft-
  telecined film has about 24 coded frames a second carrying 30 a second of
  caption data, so more than half of it is dropped and the text comes out
  garbled.
- w3fdif and estdif copy a frame's captions onto both of the fields they
  split it into, so every letter of interlaced video's captions comes out twice.

So the converter reads the captions from the source itself (read_captions),
encodes without them (-a53cc 0), and puts them back into the finished video,
each on the frame it came with (add_captions): the first, for a frame split
into two fields.
"""

from __future__ import annotations

import bisect
import json
import os
import shutil
import struct
import subprocess

import tinydvd_mp4

# One A53 message holds at most 31 caption triplets (cc_count is 5 bits)
MAX_CC_COUNT = 31

# Line 21 carries one caption byte pair per field type every two fields
PAIRS_PER_SECOND = 30000 / 1001


# -- Reading the source ---------------------------------------------------


def _filter_arg(text: str) -> str:
    """Escape text as a filter option value inside a filtergraph (FFmpeg's two levels of quoting)."""
    level1 = "".join("\\" + c if c in "\\':" else c for c in text)
    return "".join("\\" + c if c in "\\'[],;" else c for c in level1)


def _first_frame_pts(src: str, fmt: str) -> float | None:
    """
    When the first decodable video frame is shown, the time the encode's
    setpts=PTS-STARTPTS makes 0. That's its best-effort timestamp, as for the
    encode and the captions, since an MPEG stream needn't time every frame. A
    piece of a VOB may start mid-GOP, so read up to 5 s, enough for any DVD GOP.
    """
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-f", fmt, "-select_streams", "v:0",
                              "-show_entries", "frame=best_effort_timestamp_time", "-read_intervals", "%+5",
                              "-of", "csv=p=0", src],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout
    except OSError:
        return None
    times = []
    for line in out.split():
        try:
            times.append(float(line.strip(",")))
        except ValueError:
            pass
    return min(times) if times else None


def _hexdump_bytes(dump: str) -> bytes:
    """The bytes of ffprobe's packet hexdump ('00000000: fc80 80fd ...  ascii')."""
    out = bytearray()
    for line in dump.splitlines():
        if len(line) > 10 and line[8:10] == ": ":
            out += bytes.fromhex(line[10:50].replace(" ", ""))
    return bytes(out)


def read_captions(src: str, fmt: str = "mpeg") -> list[tuple[float, bytes]]:
    """
    The closed captions in a video file (a VOB, or a concat: URL of several):
    [(seconds after the first video frame, caption data)]: A53 cc_data, 3
    bytes per caption byte pair, as FFmpeg reads it from either a DVD's or an
    ATSC stream's user data, one entry per caption pair period (see _paced).
    Empty if there are none.
    """
    start = _first_frame_pts(src, fmt)
    if start is None:
        return []
    cmd = ["ffprobe", "-v", "error", "-f", "lavfi", "-i", f"movie={_filter_arg(src)}:f={fmt}[out0+subcc]",
           "-select_streams", "1", "-show_entries", "packet=pts_time,data", "-show_data", "-of", "json"]
    res = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise RuntimeError(f"couldn't read closed captions from {src}: {res.stderr.strip()}")
    entries = []
    for packet in json.loads(res.stdout or "{}").get("packets", []):
        try:
            t = float(packet["pts_time"]) - start
        except (KeyError, ValueError):
            continue
        data = _hexdump_bytes(packet.get("data", ""))
        data = data[:len(data) - len(data) % 3]
        if data:
            entries.append((t, data))
    entries.sort(key=lambda e: e[0])
    return _paced(entries)


def _paced(entries: list[tuple[float, bytes]]) -> list[tuple[float, bytes]]:
    """
    Split each entry into one per caption pair period (two fields), as a
    DVD player sends them. A DVD stores a whole GOP's captions in one block,
    which FFmpeg hands over on one frame, so left as it is, a caption could
    show up to half a second early. Each field 1 caption triplet starts a
    new period; the triplets after it (field 2, digital TV captions) go with
    it. A period never runs past the next entry, so the order stays the same.
    """
    out = []
    for n, (t, data) in enumerate(entries):
        limit = entries[n + 1][0] if n + 1 < len(entries) else float("inf")
        slots: list[bytearray] = []
        for i in range(0, len(data), 3):
            if not slots or data[i] & 3 == 0:
                slots.append(bytearray())
            slots[-1] += data[i:i + 3]
        for k, slot in enumerate(slots):
            out.append((min(t + k / PAIRS_PER_SECOND, limit), bytes(slot)))
    return out


def save(path: str, captions: list[tuple[float, bytes]]) -> None:
    with open(path, "w") as f:
        json.dump([[t, data.hex()] for t, data in captions], f)


def load(path: str) -> list[tuple[float, bytes]]:
    with open(path) as f:
        return [(t, bytes.fromhex(data)) for t, data in json.load(f)]


# -- Writing H.264 --------------------------------------------------------


def _escape(rbsp: bytes) -> bytes:
    """Add H.264's emulation prevention bytes, so no 00 00 0x (x <= 3) appears in a NAL unit."""
    out = bytearray()
    zeros = 0
    for b in rbsp:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def sei_nal(cc_data: bytes) -> bytes:
    """An H.264 SEI NAL unit (no length prefix) carrying cc_data as ATSC A53 captions."""
    rbsp = bytearray()
    for i in range(0, len(cc_data), 3 * MAX_CC_COUNT):
        chunk = cc_data[i:i + 3 * MAX_CC_COUNT]
        # ITU-T T.35 registered user data: USA, ATSC, 'GA94', cc_data, then
        # process_cc_data_flag with the count, em_data, the triplets, a marker
        body = (b"\xb5\x00\x31GA94\x03" + bytes([0x40 | (len(chunk) // 3), 0xFF]) + chunk + b"\xff")
        rbsp.append(4)  # payload type: user_data_registered_itu_t_t35
        size = len(body)
        while size >= 255:
            rbsp.append(255)
            size -= 255
        rbsp.append(size)
        rbsp += body
    rbsp.append(0x80)  # rbsp_trailing_bits
    return b"\x06" + _escape(bytes(rbsp))


def _insert_nal(sample: bytes, nal: bytes, length_size: int) -> bytes:
    """A length-prefixed H.264 sample with nal added before its first slice."""
    pos = 0
    while pos + length_size < len(sample):
        n = int.from_bytes(sample[pos:pos + length_size], "big")
        if 1 <= sample[pos + length_size] & 0x1F <= 5:
            break
        pos += length_size + n
    return sample[:pos] + len(nal).to_bytes(length_size, "big") + nal + sample[pos:]


# -- Fragmented MP4 -------------------------------------------------------


def _track_defaults(moov: bytes) -> tuple[int, int, int]:
    """(NAL length size, trex default sample duration, trex default sample size) from a single-track moov."""
    a = moov.find(b"avcC")
    if a < 4:
        raise ValueError("not an H.264 track")
    length_size = (moov[a + 8] & 3) + 1
    t = moov.find(b"trex")
    default_duration = struct.unpack(">I", moov[t + 16:t + 20])[0] if (t >= 4 and t + 20 <= len(moov)) else 0
    default_size = struct.unpack(">I", moov[t + 20:t + 24])[0] if (t >= 4 and t + 24 <= len(moov)) else 0
    return length_size, default_duration, default_size


def _parse_fragment(frag: bytes, default_duration: int, default_size: int = 0) -> dict:
    """
    The samples of one moof + mdat fragment, as split_video's muxer writes
    them. frag needs only the moof and the mdat's header.
    """
    kind, moof_size = struct.unpack(">I4s", frag[:8])[::-1]
    if moof_size + 8 > len(frag) or kind != b"moof" or frag[moof_size + 4:moof_size + 8] != b"mdat":
        raise ValueError("fragment isn't moof + mdat")
    mdat_pos = moof_size
    mdat_size = struct.unpack(">I", frag[mdat_pos:mdat_pos + 4])[0]
    trafs = [b for b in tinydvd_mp4._boxes(frag, 8, moof_size) if b[0] == "traf"]
    if len(trafs) != 1:
        raise ValueError("expected one track fragment")
    _, traf_pos, traf_size = trafs[0]
    kids = list(tinydvd_mp4._boxes(frag, traf_pos + 8, traf_pos + traf_size))
    truns = [b for b in kids if b[0] == "trun"]
    tfhd = next((b for b in kids if b[0] == "tfhd"), None)
    tfdt = next((b for b in kids if b[0] == "tfdt"), None)
    if len(truns) != 1 or not tfhd or not tfdt:
        raise ValueError("expected tfhd, tfdt and one trun")

    p = tfhd[1]
    tf_flags = struct.unpack(">I", frag[p + 8:p + 12])[0] & 0xFFFFFF
    if tf_flags & 0x1:
        raise ValueError("explicit base data offsets aren't supported")
    q = p + 16
    if tf_flags & 0x2:
        q += 4
    if tf_flags & 0x8:
        default_duration = struct.unpack(">I", frag[q:q + 4])[0]
        q += 4
    tfhd_size_at = None
    if tf_flags & 0x10:
        tfhd_size_at = q
        default_size = struct.unpack(">I", frag[q:q + 4])[0]
        q += 4

    p = tfdt[1]
    dts = struct.unpack(">Q", frag[p + 12:p + 20])[0] if frag[p + 8] == 1 else \
        struct.unpack(">I", frag[p + 12:p + 16])[0]

    _, trun_pos, trun_size = truns[0]
    p = trun_pos
    version = frag[p + 8]
    flags = struct.unpack(">I", frag[p + 8:p + 12])[0] & 0xFFFFFF
    count = struct.unpack(">I", frag[p + 12:p + 16])[0]
    if not (flags & 0x1) or (not (flags & 0x200) and count > 0 and default_size <= 0):
        raise ValueError("track run without sample sizes or data offset")
    q = p + 16
    data_offset = struct.unpack(">i", frag[q:q + 4])[0]
    q += 4
    if flags & 0x4:
        q += 4
    samples = []
    offset = data_offset
    for _ in range(count):
        duration = default_duration
        cto = 0
        if flags & 0x100:
            duration = struct.unpack(">I", frag[q:q + 4])[0]
            q += 4
        if flags & 0x200:
            size_at = q
            size = struct.unpack(">I", frag[q:q + 4])[0]
            q += 4
        else:
            size_at = None
            size = default_size
        if flags & 0x400:
            q += 4
        if flags & 0x800:
            cto = struct.unpack(">i" if version == 1 else ">I", frag[q:q + 4])[0]
            q += 4
        samples.append({"pts": dts + cto, "offset": offset, "size": size, "size_at": size_at})
        offset += size
        dts += duration
    if samples and (samples[0]["offset"] != mdat_pos + 8 or offset > mdat_pos + mdat_size):
        raise ValueError("samples aren't where expected in the fragment")
    return {
        "samples": samples,
        "mdat_pos": mdat_pos,
        "mdat_end": mdat_pos + mdat_size,
        "traf_pos": traf_pos,
        "traf_size": traf_size,
        "trun_pos": trun_pos,
        "trun_size": trun_size,
        "trun_flags": flags,
        "trun_version": version,
        "trun_data_offset": data_offset,
        "tfhd_size_at": tfhd_size_at,
    }


def add_captions(path: str, captions: list[tuple[float, bytes]], log=print) -> int:
    """
    Put closed captions into a video file written by split_video: each
    caption entry (seconds on the disc's timeline, cc_data) goes into the
    frame shown at that time, the nearest if none is exactly. Returns how
    many frames got captions.
    """
    if not captions:
        return 0
    info = tinydvd_mp4.read_mp4(path)
    timescale, media_time, frags = info["timescale"], info["media_time"], info["fragments"]
    with open(path, "rb") as f:
        head = f.read(frags[0][0])
    moov = next(((pos, size) for kind, pos, size in tinydvd_mp4._top_boxes(head) if kind == "moov"), None)
    sidx = next(((pos, size) for kind, pos, size in tinydvd_mp4._top_boxes(head) if kind == "sidx"), None)
    if not moov or not sidx:
        raise ValueError("no MP4 header or index")
    length_size, default_duration, default_size = _track_defaults(head[moov[0]:moov[0] + moov[1]])

    # Every frame's time, fragment by fragment, reading only the headers
    times = []  # (seconds, fragment index, sample index)
    with open(path, "rb") as f:
        for i, (off, length, _) in enumerate(frags):
            f.seek(off)
            moof_size = struct.unpack(">I", f.read(4))[0]
            f.seek(off)
            parsed = _parse_fragment(f.read(moof_size + 8), default_duration, default_size)["samples"]
            for j, s in enumerate(parsed):
                times.append(((s["pts"] - media_time) / timescale, i, j))
    if not times:
        return 0
    times.sort()
    keys = [t for t, _, _ in times]

    # Each caption entry onto the nearest frame, keeping their order
    wanted: dict[tuple[int, int], bytearray] = {}
    worst = 0.0
    for t, data in sorted(captions, key=lambda c: c[0]):
        k = bisect.bisect_left(keys, t)
        if k == len(keys) or (k > 0 and t - keys[k - 1] <= keys[k] - t):
            k -= 1
        if t <= keys[-1]:
            # (The last GOP's captions can run a little past the last frame: they go on it)
            worst = max(worst, abs(keys[k] - t))
        _, i, j = times[k]
        wanted.setdefault((i, j), bytearray()).extend(data)
    if worst > 1001 / 24000:  # further than a film frame: frames missing?
        log(f"[cc] Warning: some captions in {os.path.basename(path)} were up to {worst:.3f}s from any frame")

    by_frag: dict[int, dict[int, bytes]] = {}
    for (i, j), data in wanted.items():
        by_frag.setdefault(i, {})[j] = bytes(data)

    tmp = path + ".cc"
    try:
        with open(path, "rb") as src, open(tmp, "wb") as out:
            new_lengths = []
            out.write(head)
            for i, (off, length, _) in enumerate(frags):
                src.seek(off)
                frag = src.read(length)
                if i in by_frag:
                    frag = _with_captions(frag, by_frag[i], length_size, default_duration, default_size)
                out.write(frag)
                new_lengths.append(len(frag))
            out.seek(sidx[0])
            out.write(_updated_sidx(head[sidx[0]:sidx[0] + sidx[1]], new_lengths))
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return len(wanted)


def _with_captions(frag: bytes, captions: dict[int, bytes], length_size: int,
                   default_duration: int, default_size: int = 0) -> bytes:
    """A fragment with captions[j] put into its sample j; only sizes change."""
    parsed = _parse_fragment(frag, default_duration, default_size)
    out = bytearray(frag[:parsed["mdat_pos"]])
    payload = bytearray()
    new_sizes = []
    for j, s in enumerate(parsed["samples"]):
        sample = frag[s["offset"]:s["offset"] + s["size"]]
        if j in captions:
            sample = _insert_nal(sample, sei_nal(captions[j]), length_size)
        new_sizes.append(len(sample))
        payload += sample
    trun_flags = parsed["trun_flags"]
    tfhd_size_at = parsed["tfhd_size_at"]
    if trun_flags & 0x200:
        for j, s in enumerate(parsed["samples"]):
            if j in captions:
                struct.pack_into(">I", out, s["size_at"], new_sizes[j])
    elif len(new_sizes) == 1 and tfhd_size_at is not None:
        struct.pack_into(">I", out, tfhd_size_at, new_sizes[0])
    elif new_sizes:
        # Multi-sample default_sample_size fragment (or size came from trex):
        # expand trun to carry explicit per-sample sizes (flag 0x200) and
        # shift moof/traf/trun sizes and trun.data_offset accordingly.
        trun_pos = parsed["trun_pos"]
        trun_size = parsed["trun_size"]
        delta = 4 * len(new_sizes)
        new_flags = trun_flags | 0x200
        new_trun = bytearray(
            struct.pack(">I4sII", trun_size + delta, b"trun", (parsed["trun_version"] << 24) | new_flags, len(new_sizes))
        )
        new_trun += struct.pack(">i", parsed["trun_data_offset"] + delta)
        q = trun_pos + 20
        if trun_flags & 0x4:
            new_trun += frag[q:q + 4]
            q += 4
        for new_sz in new_sizes:
            if trun_flags & 0x100:
                new_trun += frag[q:q + 4]
                q += 4
            new_trun += struct.pack(">I", new_sz)
            if trun_flags & 0x400:
                new_trun += frag[q:q + 4]
                q += 4
            if trun_flags & 0x800:
                new_trun += frag[q:q + 4]
                q += 4
        out = out[:trun_pos] + new_trun + out[trun_pos + trun_size:]
        struct.pack_into(">I", out, 0, parsed["mdat_pos"] + delta)
        struct.pack_into(">I", out, parsed["traf_pos"], parsed["traf_size"] + delta)
    payload += frag[parsed["samples"][-1]["offset"] + parsed["samples"][-1]["size"]:parsed["mdat_end"]]
    out += struct.pack(">I4s", 8 + len(payload), b"mdat") + payload + frag[parsed["mdat_end"]:]
    return bytes(out)


def _updated_sidx(sidx: bytes, lengths: list[int]) -> bytes:
    """The index box with each fragment's new length."""
    out = bytearray(sidx)
    ver = out[8]
    refs = 8 + 4 + 8 + (8 if ver == 0 else 16) + 2
    count = struct.unpack(">H", out[refs:refs + 2])[0]
    if count != len(lengths):
        raise ValueError("index doesn't list one entry per fragment")
    for i, length in enumerate(lengths):
        at = refs + 2 + 12 * i
        ref = struct.unpack(">I", out[at:at + 4])[0]
        struct.pack_into(">I", out, at, (ref & 0x80000000) | length)
    return bytes(out)
