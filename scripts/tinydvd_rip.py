#!/usr/bin/env python3
"""
tinydvd_rip: standalone DVD disc ripper using libdvdread via ctypes.

Running libdvdread in this short-lived subprocess keeps libtinydvd_core and
the player/web-server process completely free of any libdvdread dependency.
libdvdread automatically dlopens libdvdcss (if installed) inside DVDOpen()
and transparently decrypts CSS-protected VOB sectors during DVDReadBlocks().

Unlike dvdbackup:
- Falls back from .IFO to its byte-identical .BUP backup on every title set,
  preserving both navigation and the title set's VOBs when only the .IFO is
  scratched.
- Never aborts the whole disc when one title set fails; skips it and records
  it in a structured [rip-report] JSON summary.
- Emits throttled [progress] lines with overall percentage, current file,
  copied/total size, and MB/s throughput.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import struct
import sys
import time

try:
    import tinydvd_archive
except ImportError:
    tinydvd_archive = None

SECTOR_SIZE = 2048
CHUNK_BLOCKS = 512  # 1 MiB, matches dvdbackup -r m
PROBE_BLOCKS = 16  # 1 DVD ECC block (32 KB) for fast probing inside damaged areas
MAX_PART_BLOCKS = 524288  # 1024 MiB split if DVDFileStat doesn't report parts

DVD_READ_INFO_FILE = 0
DVD_READ_INFO_BACKUP_FILE = 1
DVD_READ_MENU_VOBS = 2
DVD_READ_TITLE_VOBS = 3

_ZERO_CACHE: dict[int, bytes] = {}
_C_SSIZE_T = getattr(ctypes, "c_ssize_t", ctypes.c_long)


class DvdStat(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_int64),
        ("nr_parts", ctypes.c_int),
        ("parts_size", ctypes.c_int64 * 9),
    ]


def _format_size(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def _zero_bytes(nbytes: int) -> bytes:
    buf = _ZERO_CACHE.get(nbytes)
    if buf is None:
        buf = b"\x00" * nbytes
        if len(_ZERO_CACHE) < 8:
            _ZERO_CACHE[nbytes] = buf
    return buf


def _expected_magic(vts_nr: int) -> bytes:
    return b"DVDVIDEO-VMG" if vts_nr == 0 else b"DVDVIDEO-VTS"


def find_libdvdread() -> str | None:
    """Locate the system libdvdread shared library, or return None."""
    env_path = os.environ.get("TINYDVD_LIBDVDREAD", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path

    if sys.platform == "darwin":
        for cand in (
            "/opt/homebrew/lib/libdvdread.8.dylib",
            "/opt/homebrew/lib/libdvdread.dylib",
            "/usr/local/lib/libdvdread.8.dylib",
            "/usr/local/lib/libdvdread.dylib",
        ):
            if os.path.exists(cand):
                return cand
        return ctypes.util.find_library("dvdread")

    found = ctypes.util.find_library("dvdread")
    if found:
        return found
    for name in ("libdvdread.so.8", "libdvdread.so.7", "libdvdread.so.4", "libdvdread.so"):
        try:
            ctypes.CDLL(name)
            return name
        except OSError:
            continue
    return None


def load_libdvdread(path: str | None = None):
    """Load libdvdread via ctypes and configure function signatures."""
    lib_path = path or find_libdvdread()
    if not lib_path:
        if sys.platform == "darwin":
            raise RuntimeError(
                "libdvdread is not installed (install with: brew install libdvdread)."
            )
        raise RuntimeError(
            "libdvdread is not installed (install libdvdread8 / libdvdread via your package manager)."
        )
    lib = ctypes.CDLL(lib_path)

    lib.DVDOpen.argtypes = [ctypes.c_char_p]
    lib.DVDOpen.restype = ctypes.c_void_p

    lib.DVDClose.argtypes = [ctypes.c_void_p]
    lib.DVDClose.restype = None

    lib.DVDFileStat.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(DvdStat),
    ]
    lib.DVDFileStat.restype = ctypes.c_int

    lib.DVDOpenFile.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.DVDOpenFile.restype = ctypes.c_void_p

    lib.DVDCloseFile.argtypes = [ctypes.c_void_p]
    lib.DVDCloseFile.restype = None

    lib.DVDFileSeek.argtypes = [ctypes.c_void_p, ctypes.c_int32]
    lib.DVDFileSeek.restype = ctypes.c_int32

    lib.DVDFileSize.argtypes = [ctypes.c_void_p]
    lib.DVDFileSize.restype = _C_SSIZE_T

    lib.DVDReadBytes.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    lib.DVDReadBytes.restype = _C_SSIZE_T

    lib.DVDReadBlocks.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_size_t,
        ctypes.c_void_p,
    ]
    lib.DVDReadBlocks.restype = _C_SSIZE_T

    if hasattr(lib, "DVDUDFVolumeInfo"):
        lib.DVDUDFVolumeInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        lib.DVDUDFVolumeInfo.restype = ctypes.c_int

    if hasattr(lib, "DVDISOVolumeInfo"):
        lib.DVDISOVolumeInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        lib.DVDISOVolumeInfo.restype = ctypes.c_int

    return lib


def _read_disc_label(lib, dvd) -> str:
    volid = ctypes.create_string_buffer(33)
    volset = ctypes.create_string_buffer(129)
    for fn_name in ("DVDUDFVolumeInfo", "DVDISOVolumeInfo"):
        fn = getattr(lib, fn_name, None)
        if fn is None:
            continue
        try:
            rc = fn(dvd, volid, 32, volset, 128)
        except Exception:
            continue
        if rc == 0:
            raw = volid.value.decode("latin-1", errors="ignore").strip("\x00 ").strip()
            if raw:
                return raw
    return ""


def _read_ifo_domain(lib, dvd, vts_nr: int, domain: int) -> bytes | None:
    f = lib.DVDOpenFile(dvd, vts_nr, domain)
    if not f:
        return None
    try:
        nblocks = int(lib.DVDFileSize(f))
        if nblocks <= 0:
            return None
        nbytes = nblocks * SECTOR_SIZE
        if nbytes < SECTOR_SIZE:
            return None
        lib.DVDFileSeek(f, 0)
        buf = ctypes.create_string_buffer(nbytes)
        got = int(lib.DVDReadBytes(f, buf, nbytes))
        if got != nbytes:
            return None
        raw = buf.raw
        if len(raw) < SECTOR_SIZE or raw[:12] != _expected_magic(vts_nr):
            return None
        return raw
    finally:
        lib.DVDCloseFile(f)


def _read_ifo_with_bup_fallback(lib, dvd, vts_nr: int) -> tuple[bytes | None, bool]:
    data = _read_ifo_domain(lib, dvd, vts_nr, DVD_READ_INFO_FILE)
    if data is not None:
        return data, False
    bup = _read_ifo_domain(lib, dvd, vts_nr, DVD_READ_INFO_BACKUP_FILE)
    if bup is not None:
        return bup, True
    return None, False


def _split_blocks(total_blocks: int, vts_nr: int) -> list[tuple[str, int]]:
    parts: list[tuple[str, int]] = []
    rem = total_blocks
    idx = 1
    while rem > 0 and idx <= 9:
        n = min(MAX_PART_BLOCKS, rem)
        parts.append((f"VTS_{vts_nr:02d}_{idx}.VOB", n))
        rem -= n
        idx += 1
    return parts


def _stat_vob_parts(lib, dvd, vts_nr: int, domain: int) -> list[tuple[str, int]]:
    menu_name = "VIDEO_TS.VOB" if vts_nr == 0 else f"VTS_{vts_nr:02d}_0.VOB"
    st = DvdStat()
    try:
        rc = int(lib.DVDFileStat(dvd, vts_nr, domain, ctypes.byref(st)))
    except Exception:
        rc = -1

    if rc == 0 and st.size > 0:
        if domain == DVD_READ_MENU_VOBS:
            return [(menu_name, (int(st.size) + SECTOR_SIZE - 1) // SECTOR_SIZE)]
        if st.nr_parts > 0:
            parts: list[tuple[str, int]] = []
            for i in range(min(int(st.nr_parts), 9)):
                psz = int(st.parts_size[i])
                if psz > 0:
                    parts.append((f"VTS_{vts_nr:02d}_{i + 1}.VOB", (psz + SECTOR_SIZE - 1) // SECTOR_SIZE))
            if parts:
                return parts
        total_blocks = (int(st.size) + SECTOR_SIZE - 1) // SECTOR_SIZE
        return _split_blocks(total_blocks, vts_nr)

    # Fallback if DVDFileStat fails on a quirky disc
    f = lib.DVDOpenFile(dvd, vts_nr, domain)
    if not f:
        return []
    try:
        blocks = int(lib.DVDFileSize(f))
    finally:
        lib.DVDCloseFile(f)
    if blocks <= 0:
        return []
    if domain == DVD_READ_MENU_VOBS:
        return [(menu_name, blocks)]
    return _split_blocks(blocks, vts_nr)


def _write_ifo_pair(video_ts_dir: str, vts_nr: int, data: bytes) -> None:
    base = "VIDEO_TS" if vts_nr == 0 else f"VTS_{vts_nr:02d}_0"
    for ext in ("IFO", "BUP"):
        with open(os.path.join(video_ts_dir, f"{base}.{ext}"), "wb") as fout:
            fout.write(data)


def _copy_vob_parts(
    lib,
    dvd,
    vts_nr: int,
    domain: int,
    parts: list[tuple[str, int]],
    video_ts_dir: str,
    report: dict,
    state: dict,
    log,
    chunk_blocks: int,
    src: str = "",
) -> int:
    """Copy a domain's VOB parts with zero-padding on read errors. Returns files written."""
    if not parts:
        return 0
    f = lib.DVDOpenFile(dvd, vts_nr, domain)
    if not f:
        return 0

    buf = ctypes.create_string_buffer(chunk_blocks * SECTOR_SIZE)
    buf_view = memoryview(buf)
    block_offset = 0
    files_written = 0
    padded_by_file = report["padded_blocks_by_file"]
    errors_by_file = report["read_errors_by_file"]

    def emit_progress(fname: str, force: bool = False, skipping: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - state["last_emit"]) < 0.5:
            return
        state["last_emit"] = now
        total = max(1, state["total_bytes"])
        done = min(state["done_bytes"], total)
        pct = min(99.9, int(1000 * done / total) / 10.0)
        bad = padded_by_file.get(fname, 0)
        if skipping and bad > 0:
            log(
                f"[progress] {pct:.1f}% | Ripping {fname}: {pct:.1f}% "
                f"({_format_size(done)}/{_format_size(state['total_bytes'])}, "
                f"skipping damaged area — {_format_size(bad * SECTOR_SIZE)} skipped)"
            )
            return
        elapsed = max(0.001, now - state["t0"])
        speed_mb = (done / (1024.0 * 1024.0)) / elapsed
        speed_str = f", {speed_mb:.1f} MB/s" if elapsed >= 0.5 and speed_mb >= 0.1 else ""
        log(
            f"[progress] {pct:.1f}% | Ripping {fname}: {pct:.1f}% "
            f"({_format_size(done)}/{_format_size(state['total_bytes'])}{speed_str})"
        )

    probe_blocks = min(PROBE_BLOCKS, chunk_blocks)
    try:
        for fname, nblocks in parts:
            if nblocks <= 0:
                continue
            out_path = os.path.join(video_ts_dir, fname)
            rem = nblocks
            warned_this_file = False
            emit_progress(fname, force=True)
            with open(out_path, "wb") as fout:
                consecutive_errors = 0
                while rem > 0:
                    # Drop to single ECC-block probes inside damaged stretches so the
                    # drive doesn't grind through 32 ECC blocks on every failed read.
                    count = min(probe_blocks if consecutive_errors > 0 else chunk_blocks, rem)
                    got = int(lib.DVDReadBlocks(f, block_offset, count, buf))
                    if got == count:
                        fout.write(buf_view[:count * SECTOR_SIZE])
                        consecutive_errors = 0
                        step = count
                        skipping = False
                    else:
                        skipping = True
                        if got > 0:
                            fout.write(buf_view[:got * SECTOR_SIZE])
                            consecutive_errors = max(1, consecutive_errors)
                            step = count
                            pad = count - got
                        else:
                            consecutive_errors += 1
                            if consecutive_errors >= 2 and src and tinydvd_archive is not None:
                                drive_err = tinydvd_archive.optical_drive_problem(src)
                                if drive_err:
                                    raise RuntimeError(
                                        f"Disc was ejected or became unreadable while ripping ({drive_err})"
                                    )
                            mult = 1 if consecutive_errors <= 2 else (1 << min(consecutive_errors - 2, 3))
                            step = min(rem, chunk_blocks * mult)
                            pad = step
                        if pad > 0:
                            pad_rem = pad
                            while pad_rem > 0:
                                zcount = min(chunk_blocks, pad_rem)
                                fout.write(_zero_bytes(zcount * SECTOR_SIZE))
                                pad_rem -= zcount
                            padded_by_file[fname] = padded_by_file.get(fname, 0) + pad
                        errors_by_file[fname] = errors_by_file.get(fname, 0) + 1
                        if not warned_this_file:
                            warned_this_file = True
                            log(
                                f"[warning] Read error on {fname} at block {block_offset}; "
                                "padding unreadable sectors..."
                            )
                    block_offset += step
                    rem -= step
                    state["done_bytes"] += step * SECTOR_SIZE
                    emit_progress(fname, force=skipping, skipping=skipping)
            files_written += 1
            bad_blocks = padded_by_file.get(fname, 0)
            if bad_blocks > 0:
                plural = "s" if bad_blocks != 1 else ""
                log(
                    f"[warning] {fname}: {bad_blocks} unreadable sector{plural} "
                    f"({_format_size(bad_blocks * SECTOR_SIZE)}) skipped"
                )
    finally:
        lib.DVDCloseFile(f)

    return files_written


def _has_nonempty_vob(video_ts_dir: str) -> bool:
    try:
        for entry in os.listdir(video_ts_dir):
            if entry.lower().endswith(".vob"):
                if os.path.getsize(os.path.join(video_ts_dir, entry)) > 0:
                    return True
    except OSError:
        pass
    return False


def _default_log(msg: str) -> None:
    print(msg, flush=True)


def rip_disc(
    src: str,
    out_dir: str,
    *,
    lib=None,
    log=_default_log,
    chunk_blocks: int = CHUNK_BLOCKS,
) -> dict:
    """
    Mirror a DVD (device, ISO, or folder) into <out_dir>/VIDEO_TS using
    libdvdread with automatic .IFO -> .BUP fallback and per-VTS error survival.
    """
    if tinydvd_archive is not None:
        drive_err = tinydvd_archive.optical_drive_problem(src)
        if drive_err:
            raise RuntimeError(drive_err)

    video_ts_dir = os.path.join(out_dir, "VIDEO_TS")
    os.makedirs(video_ts_dir, exist_ok=True)
    if lib is None:
        lib = load_libdvdread()

    report: dict = {
        "padded_blocks_by_file": {},
        "read_errors_by_file": {},
        "failed_title_sets": [],
        "rescued_ifos": [],
    }

    log("[progress] 0.0% | Opening disc (libdvdread / CSS)...")
    dvd = lib.DVDOpen(os.fsencode(src))
    if not dvd:
        raise RuntimeError(
            f"Could not open DVD at {src}. Check the disc and make sure libdvdcss is installed for encrypted DVDs."
        )

    try:
        label = _read_disc_label(lib, dvd)
        if label:
            log(f"[title] {label}")

        vmg_data, vmg_used_bup = _read_ifo_with_bup_fallback(lib, dvd, 0)
        if vmg_data is None:
            raise RuntimeError(
                "Could not read VIDEO_TS.IFO or VIDEO_TS.BUP. The disc may be scratched or unreadable."
            )
        if vmg_used_bup:
            report["rescued_ifos"].append("VIDEO_TS.IFO")
            log("[recovery] VIDEO_TS.IFO repaired from VIDEO_TS.BUP")
        _write_ifo_pair(video_ts_dir, 0, vmg_data)

        num_vts = min(99, struct.unpack(">H", vmg_data[0x3E:0x40])[0])

        # Pre-plan all VOB parts so progress reflects the full disc size.
        vmg_menu_parts = _stat_vob_parts(lib, dvd, 0, DVD_READ_MENU_VOBS)
        plan: dict[int, tuple[list[tuple[str, int]], list[tuple[str, int]]]] = {}
        total_blocks = sum(n for _, n in vmg_menu_parts)
        for vts in range(1, num_vts + 1):
            m_parts = _stat_vob_parts(lib, dvd, vts, DVD_READ_MENU_VOBS)
            t_parts = _stat_vob_parts(lib, dvd, vts, DVD_READ_TITLE_VOBS)
            plan[vts] = (m_parts, t_parts)
            total_blocks += sum(n for _, n in m_parts) + sum(n for _, n in t_parts)

        state = {
            "total_bytes": total_blocks * SECTOR_SIZE,
            "done_bytes": 0,
            "t0": time.monotonic(),
            "last_emit": 0.0,
        }

        if vmg_menu_parts:
            _copy_vob_parts(
                lib, dvd, 0, DVD_READ_MENU_VOBS, vmg_menu_parts,
                video_ts_dir, report, state, log, chunk_blocks, src=src,
            )

        for vts in range(1, num_vts + 1):
            m_parts, t_parts = plan[vts]
            planned_bytes = (sum(n for _, n in m_parts) + sum(n for _, n in t_parts)) * SECTOR_SIZE

            ifo_data, used_bup = _read_ifo_with_bup_fallback(lib, dvd, vts)
            if ifo_data is None:
                log(
                    f"[warning] Title set {vts} (VTS_{vts:02d}) IFO and BUP unreadable; "
                    "skipping title set"
                )
                report["failed_title_sets"].append(vts)
                state["done_bytes"] += planned_bytes
                continue
            if used_bup:
                ifo_name = f"VTS_{vts:02d}_0.IFO"
                report["rescued_ifos"].append(ifo_name)
                log(f"[recovery] {ifo_name} repaired from VTS_{vts:02d}_0.BUP")
            _write_ifo_pair(video_ts_dir, vts, ifo_data)

            menu_written = _copy_vob_parts(
                lib, dvd, vts, DVD_READ_MENU_VOBS, m_parts,
                video_ts_dir, report, state, log, chunk_blocks, src=src,
            )
            title_written = _copy_vob_parts(
                lib, dvd, vts, DVD_READ_TITLE_VOBS, t_parts,
                video_ts_dir, report, state, log, chunk_blocks, src=src,
            )
            if t_parts and title_written == 0:
                if menu_written == 0:
                    log(
                        f"[warning] Title set {vts} (VTS_{vts:02d}) VOBs could not be opened; "
                        "skipping title set"
                    )
                    report["failed_title_sets"].append(vts)
                state["done_bytes"] += sum(n for _, n in t_parts) * SECTOR_SIZE

        if not _has_nonempty_vob(video_ts_dir):
            raise RuntimeError(
                "No playable video could be read from the disc. The disc may be scratched or unreadable."
            )

        log(f"[progress] 99.9% | Rip complete ({_format_size(state['done_bytes'])})")
        log(f"[rip-report] {json.dumps(report, separators=(',', ':'))}")
        return report
    finally:
        lib.DVDClose(dvd)


def main() -> int:
    # Leave SIGTERM at SIG_DFL: a Python handler would be deferred during
    # blocking ctypes calls into libdvdread/libdvdcss, delaying cancel.
    parser = argparse.ArgumentParser(
        prog="tinydvd_rip",
        description="Mirror a DVD into <output>/VIDEO_TS using libdvdread with .BUP fallback.",
    )
    parser.add_argument("input", help="DVD device path, ISO image, or VIDEO_TS folder")
    parser.add_argument("output", help="Destination folder (writes into <output>/VIDEO_TS)")
    args = parser.parse_args()
    try:
        rip_disc(args.input, args.output)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
