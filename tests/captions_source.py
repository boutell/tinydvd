#!/usr/bin/env python3
"""
Makes MPEG-2 video with DVD closed captions (CEA-608 "line 21" data), for
testing that they survive conversion. Used by test_captions.py and by
fixtures/make-test-disc.sh.

Captions are written the way DVDs carry them: one user data block after each
GOP header ('CC' 01 F8, then a 3-byte field 1 and field 2 pair for every two
fields the GOP shows). Two kinds of video:

  video  29.97 frames a second, one caption pair per frame
  film   23.976 frames a second, soft-telecined: the frames are flagged to
         repeat a field in a 3:2 pattern, so 4 frames show as 5 and carry 5
         caption pairs. Most film on DVD is stored like this, and it's what
         ffmpeg's deinterlacers lose captions on.

As a command:
  captions_source.py OUT.m2v video|film [TIME TEXT ...]
reads a video elementary stream (made by ffmpeg) from OUT.m2v and rewrites it
in place with pop-on captions showing TEXT from each TIME (in seconds).
"""

from __future__ import annotations

import sys

PAIRS_PER_SECOND = 30000 / 1001  # caption pairs per field: one per two fields


def _odd_parity(b: int) -> int:
    return b | 0x80 if bin(b).count("1") % 2 == 0 else b


def caption_pairs(captions: list[tuple[float, str]]) -> dict[int, tuple[int, int]]:
    """
    Field 1 caption byte pairs, by pair number (from the start of the video),
    showing each (time, text) as a pop-on caption from that time: the text
    is loaded off-screen first, then flipped on.
    """
    pairs: dict[int, tuple[int, int]] = {}
    for at, text in captions:
        codes = []

        def ctrl(a: int, b: int) -> None:
            codes.extend([(a, b), (a, b)])  # control codes are sent twice

        ctrl(0x14, 0x20)  # resume caption loading (pop-on)
        ctrl(0x14, 0x2E)  # erase the off-screen memory
        ctrl(0x14, 0x70)  # row 15, column 0
        chars = [ord(c) for c in text] + ([0] if len(text) % 2 else [])
        codes.extend((chars[i], chars[i + 1]) for i in range(0, len(chars), 2))
        ctrl(0x14, 0x2F)  # end of caption: show it
        first = round(at * PAIRS_PER_SECOND) - len(codes)
        for k, (a, b) in enumerate(codes):
            pairs[first + k] = (_odd_parity(a), _odd_parity(b) if b else 0x80)
    return pairs


def _set_bits(buf: bytearray, at: int, mask: int, on: bool) -> None:
    buf[at] = (buf[at] | mask) if on else (buf[at] & ~mask)


def add_captions(es: bytes, kind: str, pairs: dict[int, tuple[int, int]]) -> bytes:
    """
    An MPEG-2 video elementary stream with caption user data after every GOP
    header. For 'film', es must be progressive 23.976 fps video; it's
    relabelled 29.97 with 3:2 repeat-field flags (soft telecine).
    """
    film = kind == "film"
    out = bytearray()
    gop = -1
    gop_base = 0  # display number of the GOP's first frame
    current = 0  # display number of the current picture
    starts = []
    pos = es.find(b"\x00\x00\x01")
    while pos >= 0:
        starts.append(pos)
        pos = es.find(b"\x00\x00\x01", pos + 3)
    starts.append(len(es))
    # Pass 1: GOP sizes, so each GOP's block covers exactly its own fields
    gop_frames = []
    for s in starts[:-1]:
        code = es[s + 3]
        if code == 0xB8:
            gop_frames.append(0)
        elif code == 0x00 and gop_frames:
            gop_frames[-1] += 1

    def fields_before(n: int) -> int:
        # Display frames 0..n-1 show 3, 2, 3, 2... fields for film, 2 each for video
        return (5 * (n // 2) + 3 * (n % 2)) if film else 2 * n

    for k, s in enumerate(starts[:-1]):
        unit = bytearray(es[s:starts[k + 1]])
        code = unit[3]
        if code == 0xB3 and film:
            unit[7] = (unit[7] & 0xF0) | 4  # frame rate: 29.97
        elif code == 0xB5 and unit[4] >> 4 == 1 and film:
            _set_bits(unit, 5, 0x08, False)  # progressive_sequence = 0, so fields can repeat
        elif code == 0xB8:
            gop += 1
            if gop > 0:
                gop_base += gop_frames[gop - 1]
            first_pair = fields_before(gop_base) // 2
            last_pair = fields_before(gop_base + gop_frames[gop]) // 2
            groups = b"".join(bytes([0xFF, *pairs.get(n, (0x80, 0x80)), 0xFE, 0x80, 0x80])
                              for n in range(first_pair, last_pair))
            count = last_pair - first_pair
            unit = unit[:8] + b"\x00\x00\x01\xb2CC\x01\xf8" + bytes([0x80 | (count << 1)]) + groups + unit[8:]
        elif code == 0x00:
            temporal_reference = (unit[4] << 2) | (unit[5] >> 6)
            current = gop_base + temporal_reference
        elif code == 0xB5 and unit[4] >> 4 == 8 and film:
            # 3:2 pulldown by display order: top+repeat, bottom, bottom+repeat, top
            top, repeat = [(True, True), (False, False), (False, True), (True, False)][current % 4]
            _set_bits(unit, 7, 0x80, top)
            _set_bits(unit, 7, 0x02, repeat)
            _set_bits(unit, 7, 0x40, True)  # frame_pred_frame_dct
            _set_bits(unit, 7, 0x01, True)  # chroma_420_type = progressive_frame
            _set_bits(unit, 8, 0x80, True)  # progressive_frame
        out += unit
    return bytes(es[:starts[0]]) + bytes(out)


def main(argv: list[str]) -> int:
    if len(argv) < 2 or len(argv) % 2 or argv[1] not in ("video", "film"):
        print(__doc__, file=sys.stderr)
        return 2
    path, kind = argv[0], argv[1]
    captions = [(float(argv[k]), argv[k + 1]) for k in range(2, len(argv), 2)]
    with open(path, "rb") as f:
        es = f.read()
    with open(path, "wb") as f:
        f.write(add_captions(es, kind, caption_pairs(captions)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
