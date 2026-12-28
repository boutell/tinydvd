#!/usr/bin/env python3
"""
Pure-Python library catalog, .tdvd archive reader, OS-native directory watcher
(kqueue on macOS, inotify on Linux), optical drive detector, and DVD import job manager.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import ctypes
import ctypes.util
import hashlib
import os
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import tinydvd_archive
import tinydvd_metadata
import tinydvd_subtitles


IMPORT_IDLE = 0
IMPORT_RIPPING = 1
IMPORT_CONVERTING = 2
IMPORT_DONE = 3
IMPORT_ERROR = 4

SUB_IDLE = 0
SUB_RUNNING = 1
SUB_DONE = 2
SUB_ERROR = 3

IMPORT_MAX_LOGS = 64
SOURCE_DETECT_TTL_SEC = 5.0

IMPORT_STATE_NAMES = {
    IMPORT_IDLE: "idle",
    IMPORT_RIPPING: "ripping",
    IMPORT_CONVERTING: "converting",
    IMPORT_DONE: "done",
    IMPORT_ERROR: "error",
}

SUB_STATE_NAMES = {
    SUB_IDLE: "idle",
    SUB_RUNNING: "running",
    SUB_DONE: "done",
    SUB_ERROR: "error",
}


def sanitize_id(name: str) -> str:
    """Keep only characters that are safe in URLs and file names."""
    if not name:
        return ""
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in name)[:127]


def disc_id_for_path(path: str) -> str:
    """
    A stable, URL-safe ID for a disc. The readable part comes from the file
    name; the hash of the full name keeps "Alien: X" and "Alien_ X" apart.
    """
    base = os.path.basename(path.rstrip("/")) or path
    digest = hashlib.blake2b(base.encode("utf-8", errors="surrogateescape"), digest_size=4).hexdigest()
    return f"{sanitize_id(tinydvd_archive.strip_tdvd_extension(base))[:100]}-{digest}"


is_tdvd_file = tinydvd_archive.is_tdvd_path


def is_dvd_dir(dir_path: str) -> bool:
    if not dir_path:
        return False
    return (
        os.path.exists(os.path.join(dir_path, "VIDEO_TS.IFO"))
        or os.path.exists(os.path.join(dir_path, "VIDEO_TS", "VIDEO_TS.IFO"))
    )


def xdg_videos_dir(home: str, config_home: str | None = None) -> str | None:
    """
    The Videos folder the Linux desktop configured, from user-dirs.dirs
    (it is renamed or translated on some systems, e.g. ~/Vidéos), or None if
    it isn't set. A value equal to $HOME means "disabled" in the XDG spec.
    """
    config_home = config_home or os.path.join(home, ".config")
    try:
        with open(os.path.join(config_home, "user-dirs.dirs"), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        m = re.match(r'\s*XDG_VIDEOS_DIR\s*=\s*"(.*)"\s*$', line)
        if not m:
            continue
        value = m.group(1).replace('\\"', '"')
        if value == "$HOME" or value.startswith("$HOME/"):
            value = home + value[len("$HOME"):]
        elif not value.startswith("/"):
            return None
        value = os.path.normpath(value)
        return None if value == os.path.normpath(home) else value
    return None


def default_library_path(home: str | None = None, platform: str | None = None,
                         config_home: str | None = None) -> str:
    """
    Where to look for movies when no path is given: ~/Movies on macOS; on
    Linux the desktop's configured Videos folder, then ~/Videos. Falls back
    to the other platform's convention if that folder exists instead.
    """
    home = home if home is not None else os.path.expanduser("~")
    if not home or home == "~":
        return "."
    platform = platform or sys.platform
    movies = os.path.join(home, "Movies")
    videos = os.path.join(home, "Videos")
    if platform == "darwin":
        candidates = [movies, videos]
    else:
        configured = xdg_videos_dir(home, config_home or os.environ.get("XDG_CONFIG_HOME") or None)
        candidates = [d for d in (configured, videos, movies) if d]
    for d in candidates:
        if os.path.isdir(d):
            return d
    return candidates[0]


# Imports work in hidden folders and files next to the library, with these
# prefixes: a disc ripped from a drive, the converter's staging folder, the
# archive being written, an extracted ISO
WORK_PREFIXES = (".tdvd_rip_", ".tdvd_stage_", ".tdvd_tmp_", ".tdvd_iso_")
# Leftovers nothing has written to for this long belong to an import that was
# killed (a crash, a power cut). Live imports write constantly
STALE_WORK_SECONDS = 3600
# The largest DVD (dual layer), assumed when a drive's disc size can't be read
DVD9_BYTES = 8_547_991_552
# Room to leave after an import, so it doesn't fill the disk to the last byte
SPACE_MARGIN_BYTES = 512 * 1024 * 1024


def _newest_mtime(path: str) -> float:
    newest = os.lstat(path).st_mtime
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    return newest


def sweep_stale_work(directory: str, now: float | None = None) -> int:
    """
    Delete import leftovers in directory that nothing has touched for
    STALE_WORK_SECONDS. Returns the bytes freed.
    """
    now = time.time() if now is None else now
    freed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(WORK_PREFIXES):
            continue
        try:
            if now - _newest_mtime(entry.path) < STALE_WORK_SECONDS:
                continue
            size = _tree_size(entry.path)
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
            freed += size
        except OSError:
            pass
    return freed


# dvdbackup --progress: "Copying Title, part 2/4: 40% done (400/1024 MiB)",
# rewritten in place with carriage returns (which read as line breaks here)
DVDBACKUP_PROGRESS_RE = re.compile(r"(Copying .*?\d+% done \(\d+/\d+ MiB\))")
DVDBACKUP_ERR_READ_RE = re.compile(r"^Error reading\s+(\S+)\s+at block\s+(\d+)")
DVDBACKUP_PAD_MULTI_RE = re.compile(r"^padding\s+(\d+)\s+blocks\b")
DVDBACKUP_PAD_SINGLE_RE = re.compile(r"^padding single block\b")
DVDBACKUP_TITLE_FAIL_RE = re.compile(r"^Mirror of [Tt]itle set\s+(\d+)\s+failed\b")
DVDBACKUP_IFO_FAIL_RE = re.compile(r"^(?:Error reading|Failed opening)\s+IFO for title set\s+(\d+)\b")
CONVERT_PROGRESS_RE = re.compile(r"^\[progress\]\s+(?:(\d+)%|-)\s*\|\s*(.+)$")
FFMPEG_STATS_RE = re.compile(r"^frame=\s*\d+\s+fps=")

DVD_SECTOR_SIZE = 2048


@dataclass
class DvdBackupReport:
    """Tracks read errors, zero-padded sectors, failed title sets, and IFO rescues."""
    padded_blocks_by_file: dict[str, int] = field(default_factory=dict)
    read_errors_by_file: dict[str, int] = field(default_factory=dict)
    failed_title_sets: list[int] = field(default_factory=list)
    rescued_ifos: list[str] = field(default_factory=list)
    last_error_file: str = ""

    def record_line(self, line: str) -> None:
        s = (line or "").strip()
        if not s:
            return
        m = DVDBACKUP_ERR_READ_RE.match(s)
        if m:
            fname = os.path.basename(m.group(1))
            self.last_error_file = fname
            self.read_errors_by_file[fname] = self.read_errors_by_file.get(fname, 0) + 1
            return
        m = DVDBACKUP_PAD_MULTI_RE.match(s)
        if m:
            blocks = int(m.group(1))
            key = self.last_error_file or "DVD"
            self.padded_blocks_by_file[key] = self.padded_blocks_by_file.get(key, 0) + blocks
            return
        if DVDBACKUP_PAD_SINGLE_RE.match(s):
            key = self.last_error_file or "DVD"
            self.padded_blocks_by_file[key] = self.padded_blocks_by_file.get(key, 0) + 1
            return
        m = DVDBACKUP_TITLE_FAIL_RE.match(s) or DVDBACKUP_IFO_FAIL_RE.match(s)
        if m:
            vts = int(m.group(1))
            if vts not in self.failed_title_sets:
                self.failed_title_sets.append(vts)

    def total_padded_blocks(self) -> int:
        return sum(self.padded_blocks_by_file.values())

    def has_warnings(self) -> bool:
        return bool(
            self.padded_blocks_by_file
            or self.failed_title_sets
            or self.rescued_ifos
        )

    def warning_lines(self) -> list[str]:
        lines: list[str] = []
        for fname in sorted(self.padded_blocks_by_file):
            blocks = self.padded_blocks_by_file[fname]
            plural = "s" if blocks != 1 else ""
            lines.append(
                f"{fname}: {blocks} unreadable sector{plural} ({format_size(blocks * DVD_SECTOR_SIZE)}) skipped"
            )
        for vts in self.failed_title_sets:
            if vts == 0:
                lines.append("Disc menu/VMG (VIDEO_TS) had read errors")
            else:
                lines.append(f"Title set {vts} (VTS_{vts:02d}) could not be ripped and was skipped")
        for ifo in self.rescued_ifos:
            lines.append(f"{ifo} repaired from BUP backup")
        return lines

    def short_summary(self, extra_warnings: list[str] | None = None) -> str:
        parts: list[str] = []
        if self.failed_title_sets:
            skipped_ts = [str(v) for v in self.failed_title_sets if v > 0]
            if skipped_ts:
                noun = "title set" if len(skipped_ts) == 1 else "title sets"
                parts.append(f"skipped {noun} {', '.join(skipped_ts)}")
            if 0 in self.failed_title_sets:
                parts.append("disc menu had read errors")
        total = self.total_padded_blocks()
        if total > 0:
            nfiles = len(self.padded_blocks_by_file)
            fword = "file" if nfiles == 1 else "files"
            sword = "sector" if total == 1 else "sectors"
            parts.append(
                f"{total} {sword} ({format_size(total * DVD_SECTOR_SIZE)}) skipped on {nfiles} {fword}"
            )
        if self.rescued_ifos:
            nifo = len(self.rescued_ifos)
            iword = "IFO" if nifo == 1 else "IFOs"
            parts.append(f"{nifo} {iword} repaired from backup")
        if extra_warnings and not parts:
            parts.append(extra_warnings[0])
        elif extra_warnings:
            n = len(extra_warnings)
            parts.append(f"{n} conversion warning{'s' if n != 1 else ''}")
        if not parts:
            return ""
        summary = "Disc had read errors: " + "; ".join(parts) + "."
        if len(summary) > 220:
            summary = summary[:217] + "..."
        return summary


def _expected_ifo_magic(filename: str) -> bytes:
    return b"DVDVIDEO-VMG" if os.path.basename(filename).upper().startswith("VIDEO_TS.") else b"DVDVIDEO-VTS"


def _is_valid_ifo_file(path: str, expected_magic: bytes) -> bool:
    try:
        with open(path, "rb") as f:
            data = f.read(DVD_SECTOR_SIZE)
    except OSError:
        return False
    return len(data) >= DVD_SECTOR_SIZE and data[:12] == expected_magic


def _find_case_insensitive_file(directory: str, target_name: str) -> str:
    if not directory or not os.path.isdir(directory):
        return ""
    want = target_name.lower()
    try:
        for entry in os.listdir(directory):
            if entry.lower() == want:
                full = os.path.join(directory, entry)
                if os.path.isfile(full):
                    return full
    except OSError:
        pass
    return ""


def _vmg_title_set_count(video_ts_dir: str) -> int:
    for name in ("VIDEO_TS.IFO", "VIDEO_TS.BUP"):
        path = _find_case_insensitive_file(video_ts_dir, name)
        if not path:
            continue
        try:
            with open(path, "rb") as f:
                data = f.read(DVD_SECTOR_SIZE)
        except OSError:
            continue
        if len(data) >= DVD_SECTOR_SIZE and data[:12] == b"DVDVIDEO-VMG":
            count = struct.unpack(">H", data[0x3E:0x40])[0]
            if 0 <= count <= 99:
                return count
    return 0


def _rescue_ifos_from_mount(mount_point: str, video_ts_dir: str, report: DvdBackupReport) -> list[str]:
    if not mount_point or not os.path.isdir(mount_point):
        return []
    src_dir = os.path.join(mount_point, "VIDEO_TS")
    if not os.path.isdir(src_dir):
        src_dir = mount_point
    os.makedirs(video_ts_dir, exist_ok=True)
    rescued: list[str] = []
    try:
        entries = sorted(os.listdir(src_dir))
    except OSError:
        return []
    for name in entries:
        upper = name.upper()
        if upper != "VIDEO_TS.BUP" and not re.fullmatch(r"VTS_\d{2}_0\.BUP", upper):
            continue
        ifo_name = upper[:-4] + ".IFO"
        magic = _expected_ifo_magic(ifo_name)
        dst_ifo = os.path.join(video_ts_dir, ifo_name)
        dst_bup = os.path.join(video_ts_dir, upper)
        if _is_valid_ifo_file(dst_ifo, magic):
            continue
        src_bup = os.path.join(src_dir, name)
        if not _is_valid_ifo_file(src_bup, magic):
            continue
        try:
            with open(src_bup, "rb") as fin:
                data = fin.read()
            if len(data) < DVD_SECTOR_SIZE or data[:12] != magic:
                continue
            with open(dst_ifo, "wb") as fout:
                fout.write(data)
            if not _is_valid_ifo_file(dst_bup, magic):
                with open(dst_bup, "wb") as fout:
                    fout.write(data)
        except OSError:
            continue
        if ifo_name not in report.rescued_ifos:
            report.rescued_ifos.append(ifo_name)
        rescued.append(ifo_name)
    return rescued


def _cleanup_bad_vts_ifo(video_ts_dir: str, vts: int) -> None:
    magic = b"DVDVIDEO-VTS"
    for ext in ("IFO", "BUP"):
        name = f"VTS_{vts:02d}_0.{ext}"
        path = _find_case_insensitive_file(video_ts_dir, name)
        if path and not _is_valid_ifo_file(path, magic):
            try:
                os.unlink(path)
            except OSError:
                pass


def _vts_already_ripped(video_ts_dir: str, vts: int) -> bool:
    ifo_path = _find_case_insensitive_file(video_ts_dir, f"VTS_{vts:02d}_0.IFO")
    if not ifo_path or not _is_valid_ifo_file(ifo_path, b"DVDVIDEO-VTS"):
        return False
    prefix = f"vts_{vts:02d}_"
    try:
        for entry in os.listdir(video_ts_dir):
            low = entry.lower()
            if low.startswith(prefix) and low.endswith(".vob"):
                if os.path.getsize(os.path.join(video_ts_dir, entry)) > 0:
                    return True
    except OSError:
        pass
    return False


def _has_viable_rip(video_ts_dir: str) -> bool:
    if not os.path.isdir(video_ts_dir):
        return False
    has_vmg = any(
        _is_valid_ifo_file(_find_case_insensitive_file(video_ts_dir, name), b"DVDVIDEO-VMG")
        for name in ("VIDEO_TS.IFO", "VIDEO_TS.BUP")
        if _find_case_insensitive_file(video_ts_dir, name)
    )
    if not has_vmg:
        return False
    try:
        for entry in os.listdir(video_ts_dir):
            if entry.lower().endswith(".vob"):
                if os.path.getsize(os.path.join(video_ts_dir, entry)) > 0:
                    return True
    except OSError:
        pass
    return False


def parse_convert_progress(line: str) -> tuple[int, str] | None:
    """
    Parse a `[progress] NN% | ...` (or `- | ...`) status line from
    convert-to-tinydvd.py, returning (clamped_pct_or_neg1, message) or None.
    """
    m = CONVERT_PROGRESS_RE.match(line)
    if not m:
        return None
    pct = min(99, int(m.group(1))) if m.group(1) is not None else -1
    return pct, m.group(2).strip()[:200]


def _tree_size(path: str) -> int:
    if not os.path.isdir(path) or os.path.islink(path):
        return os.lstat(path).st_size
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _disc_size(device: str) -> int:
    """Size of the disc in a drive, or DVD9_BYTES if it can't be read"""
    try:
        fd = os.open(device, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            size = os.lseek(fd, 0, os.SEEK_END)
        finally:
            os.close(fd)
        if size > 0:
            return size
    except OSError:
        pass
    if sys.platform == "darwin":
        # Raw disk devices don't report a size by seeking; ask diskutil
        try:
            import plistlib
            out = subprocess.run(["diskutil", "info", "-plist", device.replace("/dev/rdisk", "/dev/disk")],
                                 capture_output=True, timeout=10).stdout
            size = int(plistlib.loads(out).get("TotalSize") or 0)
            if size > 0:
                return size
        except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
            pass
    return DVD9_BYTES


def import_space_needed(src: str, is_device: bool) -> int:
    """
    Roughly how many bytes an import needs free in the library folder.

    With D the source's size and T the finished archive's: the converter
    writes the converted files (T) to a staging folder, then copies them into
    the archive, briefly holding 2T. Archives are usually 20-35% of the DVD;
    allowing for up to half covers grainy films and many audio tracks.

    - A folder or ISO: peak 2T, at most D.
    - A drive (or, on Linux, an ISO, which is extracted first): the rip or
      extraction (D) plus the staged files (T) while converting. The rip is
      deleted before packaging, so the peak is D + T, at most 1.5 x D.
    """
    if is_device:
        return _disc_size(src) * 3 // 2
    size = _tree_size(src)
    if os.path.isfile(src) and sys.platform.startswith("linux"):
        return size * 3 // 2
    return size


def _nearly_full(directory: str) -> bool:
    try:
        return shutil.disk_usage(directory).free < 64 * 1024 * 1024
    except OSError:
        return False


def is_device_path(src: str) -> bool:
    if src.startswith("/dev/"):
        return True
    try:
        st = os.stat(src)
    except OSError:
        return False
    return stat.S_ISBLK(st.st_mode) or stat.S_ISCHR(st.st_mode)


def _unescape_mount_field(field: str) -> str:
    """/proc/self/mounts writes spaces and the like as octal escapes (\\040)"""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _parse_darwin_mounts(text: str) -> list[dict]:
    """Parse macOS `mount` output lines for /dev/* mounts."""
    entries: list[dict] = []
    for line in text.splitlines():
        m = re.match(r"^(/dev/\S+)\s+on\s+(.+)\s+\(([^()]+)\)\s*$", line.strip())
        if not m:
            continue
        opts_raw = [o.strip().lower() for o in m.group(3).split(",") if o.strip()]
        entries.append({
            "device": m.group(1),
            "mount_point": m.group(2),
            "fstype": opts_raw[0] if opts_raw else "",
            "opts": set(opts_raw[1:]),
        })
    return entries


def _read_darwin_mounts(mounts_text: str | None = None) -> list[dict]:
    """Return parsed macOS mounts, using synthetic text when given."""
    if mounts_text is not None:
        return _parse_darwin_mounts(mounts_text)
    import subprocess
    mount_cmd = "/sbin/mount" if os.path.exists("/sbin/mount") else "mount"
    try:
        res = subprocess.run([mount_cmd], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return _parse_darwin_mounts(res.stdout)


def _normalize_darwin_dev(device: str) -> str:
    """Resolve symlinks and map /dev/rdiskN -> /dev/diskN."""
    resolved = os.path.realpath(device)
    return re.sub(r"^/dev/r(disk[0-9]+(?:s[0-9]+)?)$", r"/dev/\1", resolved)


def _raw_darwin_dev(device: str) -> str:
    """Map /dev/diskN (or /dev/diskNs1) to whole raw device /dev/rdiskN."""
    return re.sub(r"^/dev/r?(disk[0-9]+)(?:s[0-9]+)?$", r"/dev/r\1", device)


def _darwin_diskutil_info(device: str) -> dict:
    """Query `diskutil info -plist` on macOS, or {} if unavailable."""
    import plistlib
    import subprocess
    diskutil_cmd = "/usr/sbin/diskutil" if os.path.exists("/usr/sbin/diskutil") else "diskutil"
    norm = _normalize_darwin_dev(device)
    try:
        res = subprocess.run([diskutil_cmd, "info", "-plist", norm], capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0 or not res.stdout:
        return {}
    try:
        data = plistlib.loads(res.stdout)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _darwin_is_optical_info(info: dict) -> bool:
    """True when diskutil metadata describes a physical optical drive, not a disk image."""
    if not info:
        return False
    if info.get("VirtualOrPhysical") == "Virtual":
        return False
    if info.get("BusProtocol") == "Disk Image":
        return False
    return bool(info.get("OpticalDeviceType") or info.get("OpticalMediaType"))


def _darwin_best_mount_for(path: str, entries: list[dict]) -> dict | None:
    """Longest-prefix macOS mount entry containing path."""
    real = os.path.realpath(path)
    best_mp = ""
    best_entry = None
    for entry in entries:
        mp_real = os.path.realpath(entry["mount_point"])
        if real == mp_real or mp_real == "/" or real.startswith(mp_real.rstrip("/") + "/"):
            if len(mp_real) > len(best_mp):
                best_mp = mp_real
                best_entry = entry
    return best_entry


def optical_device_for(
    path: str,
    mounts_file: str = "/proc/self/mounts",
    platform: str | None = None,
    darwin_mounts: str | None = None,
    darwin_diskinfo=None,
) -> str:
    """
    The optical drive (e.g. /dev/sr0 on Linux, /dev/rdiskN on macOS) whose disc
    is mounted at or above path, or "" if path isn't on a disc in a drive
    (Linux and macOS).

    A commercial DVD's video files are usually CSS-encrypted, and the drive
    refuses to read those sectors (Input/output error) until something
    authenticates with it. Reading the mounted files can't do that; dvdbackup,
    reading the drive through libdvdread, can when the system supports it, so
    imports rip mounted discs from their drive.
    """
    plat = platform or sys.platform
    if plat == "darwin":
        best_entry = _darwin_best_mount_for(path, _read_darwin_mounts(darwin_mounts))
        if not best_entry or not best_entry["device"].startswith("/dev/"):
            return ""
        if darwin_diskinfo is None and best_entry["fstype"] in ("apfs", "autofs", "devfs", "tmpfs"):
            return ""
        dev = best_entry["device"]
        info = darwin_diskinfo(dev) if darwin_diskinfo is not None else _darwin_diskutil_info(dev)
        if not _darwin_is_optical_info(info) and darwin_diskinfo is None and info.get("ParentWholeDisk"):
            info = _darwin_diskutil_info(f"/dev/{info['ParentWholeDisk']}")
        return _raw_darwin_dev(dev) if _darwin_is_optical_info(info) else ""
    if not plat.startswith("linux"):
        return ""
    if platform is None:
        # The device the folder's filesystem lives on, straight from the
        # kernel: works whatever the mount table looks like from here
        try:
            st = os.stat(path)
            name = os.path.basename(os.readlink(f"/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}"))
            if re.fullmatch(r"sr[0-9]+", name):
                return f"/dev/{name}"
        except OSError:
            pass
    try:
        target = os.path.realpath(path)
        with open(mounts_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    best_mount, best_device = "", ""
    for line in lines:
        parts = line.split()
        if len(parts) < 2:
            continue
        device, mount_point = _unescape_mount_field(parts[0]), _unescape_mount_field(parts[1])
        inside = target == mount_point or target.startswith(mount_point.rstrip("/") + "/")
        if inside and len(mount_point) > len(best_mount):
            best_mount, best_device = mount_point, device
    if not best_device.startswith("/dev/"):
        return ""
    real = os.path.realpath(best_device)
    return real if re.fullmatch(r"/dev/sr[0-9]+", real) else ""


def describe_source_device(path: str) -> str:
    """For the import log: which device the kernel says path is on"""
    try:
        st = os.stat(path)
    except OSError as e:
        return f"can't stat it: {e.strerror}"
    if stat.S_ISBLK(st.st_mode) or stat.S_ISCHR(st.st_mode):
        return "a device"
    dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    if sys.platform == "darwin":
        entry = _darwin_best_mount_for(path, _read_darwin_mounts())
        if entry is not None:
            return f"device {dev} = {entry['device']} ({entry['fstype']})"
        return f"device {dev}"
    try:
        return f"device {dev} = {os.path.basename(os.readlink('/sys/dev/block/' + dev))}"
    except OSError:
        return f"device {dev}, not a block device"


def check_import_space(src: str, out_dir: str) -> str:
    """An explanation if out_dir lacks room to import src, else an empty string"""
    try:
        free = shutil.disk_usage(out_dir).free
    except OSError:
        return ""
    needed = import_space_needed(src, is_device_path(src)) + SPACE_MARGIN_BYTES
    if free >= needed:
        return ""
    return (f"Not enough disk space to import this disc into {out_dir}: it needs about "
            f"{format_size(needed)} free while importing, and {format_size(free)} is free. "
            "Free up some space or import into a folder on another disk.")


def format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024 * 1024:
        return f"{size_bytes / (1024.0 * 1024.0 * 1024.0):.1f} GB"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024.0 * 1024.0):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024.0:.0f} KB"
    return f"{size_bytes} B"


def _flatten_meta_field(val) -> str:
    if isinstance(val, list):
        return ", ".join(str(x).strip() for x in val if str(x).strip())
    if val is None:
        return ""
    return str(val).strip()


@dataclass
class CatalogItem:
    id: str
    title: str
    path: str
    size_bytes: int
    size_str: str
    has_thumbnail: bool
    year: int = 0
    director: str = ""
    cast: str = ""
    genres: str = ""
    overview: str = ""
    auto_subtitles: list[dict] = field(default_factory=list)
    disc_subtitles: list[dict] = field(default_factory=list)

    def to_api_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "size_bytes": self.size_bytes,
            "size_str": self.size_str,
            "has_thumbnail": self.has_thumbnail,
            "year": self.year,
            "director": self.director,
            "cast": self.cast,
            "genres": self.genres,
            "overview": self.overview,
            "auto_subtitles": self.auto_subtitles,
            "disc_subtitles": self.disc_subtitles,
        }


def _clean_disc_label(raw_label: str) -> str:
    s = raw_label.replace("_", " ").strip()
    if not s:
        return ""
    if s.isupper():
        s = s.title()
    return s


def disc_volume_label(device: str) -> str:
    """The volume label of the disc in a drive (e.g. "DUNE"), or "" if it can't be read"""
    return tinydvd_archive.read_volume_info(device).label


def _is_generic_label(label: str) -> bool:
    """Labels that say nothing about the movie, like a drive's name"""
    return not label or re.fullmatch(r"(?i)(sr|cdrom|dvd|disc|disk|rdisk)\d*|DVD_?VIDEO|VIDEO_TS", label) is not None


def _label_title_hint(dev: str) -> str:
    """What an import from the drive would be named, if the disc's label says"""
    stem = import_output_stem(dev)
    return "" if stem == "DVD" else stem


def detect_default_source(
    platform: str | None = None,
    darwin_mounts: str | None = None,
    darwin_diskinfo=None,
    volumes_dir: str | None = None,
) -> tuple[str, str]:
    """
    A mounted DVD volume or optical drive, and the name an import of it would
    get (from the disc's label), or "" if there's no label to go by
    """
    plat = platform or sys.platform
    candidates: list[tuple[str, str]] = []
    if plat == "darwin":
        scored: list[tuple[int, str, str, str]] = []
        seen_mps: set[str] = set()
        for entry in _read_darwin_mounts(darwin_mounts):
            mp = entry["mount_point"]
            if not mp.startswith("/Volumes/") or entry["fstype"] == "cddafs":
                continue
            seen_mps.add(os.path.realpath(mp))
            has_dvd = is_dvd_dir(mp)
            perm_err = False
            if not has_dvd:
                try:
                    os.listdir(mp)
                except PermissionError:
                    perm_err = True
                except OSError:
                    pass
            info: dict = {}
            if entry["fstype"] in ("udf", "cd9660", "hfs") or darwin_diskinfo is not None:
                dev = entry["device"]
                info = darwin_diskinfo(dev) if darwin_diskinfo is not None else _darwin_diskutil_info(dev)
                if not _darwin_is_optical_info(info) and darwin_diskinfo is None and info.get("ParentWholeDisk"):
                    info = _darwin_diskutil_info(f"/dev/{info['ParentWholeDisk']}")
            is_opt = _darwin_is_optical_info(info)
            if is_opt and has_dvd:
                prio = 0
            elif is_opt and (perm_err or entry["fstype"] in ("udf", "cd9660")):
                prio = 1
            elif has_dvd:
                prio = 2
            elif entry["fstype"] == "udf" and "read-only" in entry["opts"] and not info and perm_err:
                # Sandboxed/TCC processes can be blocked from diskutil and /Volumes reads
                # simultaneously; a read-only UDF mount under /Volumes/ still marks a disc.
                prio = 3
            else:
                continue
            scored.append((prio, mp.lower(), mp, import_output_stem(mp)))

        vol_dir = volumes_dir if volumes_dir is not None else ("" if darwin_mounts is not None else "/Volumes")
        if vol_dir and os.path.isdir(vol_dir):
            try:
                for entry in sorted(os.listdir(vol_dir)):
                    if entry.startswith("."):
                        continue
                    vp = os.path.join(vol_dir, entry)
                    if os.path.realpath(vp) in seen_mps:
                        continue
                    if os.path.isdir(vp) and is_dvd_dir(vp):
                        scored.append((2, vp.lower(), vp, import_output_stem(vp)))
            except OSError:
                pass
        if scored:
            scored.sort(key=lambda item: (item[0], item[1]))
            return (scored[0][2], scored[0][3])
        return ("", "")
    else:
        for base_dir in ("/media", "/run/media", "/mnt"):
            if not os.path.isdir(base_dir):
                continue
            try:
                for root, dirs, _ in os.walk(base_dir):
                    depth = root[len(base_dir):].count(os.sep)
                    if depth > 2:
                        dirs[:] = []
                        continue
                    if is_dvd_dir(root):
                        candidates.append((root, import_output_stem(root)))
                        dirs[:] = []
            except OSError:
                pass
        for dev in ("/dev/sr0", "/dev/cdrom", "/dev/dvd"):
            if os.path.exists(dev):
                candidates.append((dev, _label_title_hint(dev)))

    if candidates:
        return candidates[0]
    return ("", "")


def _clean_output_stem(raw: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", (raw or "").strip())
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return stem or "Imported DVD"


def import_output_stem(src: str, title: str = "") -> str:
    """
    The name an import of src gets (before ".tdvd"). It's also the title the
    movie details are looked up by, unless the import is given one.
    """
    if title.strip():
        return _clean_output_stem(title.strip())
    if is_device_path(src):
        # A drive's name says nothing about the movie; the disc's label does.
        # Without one, "DVD", and the rip's folder name is used later (see
        # _import_worker)
        label = disc_volume_label(src)
        stem = _clean_output_stem(_clean_disc_label(label)) if not _is_generic_label(label) else ""
        return stem or "DVD"
    b = os.path.basename(src.rstrip("/"))
    for ext in (".iso", ".img", ".nrg", ".tdvd", ".tinydvd"):
        if b.lower().endswith(ext):
            b = b[: -len(ext)]
            break
    return _clean_output_stem(_clean_disc_label(b) if b.isupper() else b)


def mount_point_of(
    device: str,
    mounts_file: str = "/proc/self/mounts",
    platform: str | None = None,
    darwin_mounts: str | None = None,
) -> str:
    """Where the disc in a drive (e.g. /dev/sr0) is mounted, or "" if it isn't"""
    plat = platform or sys.platform
    if plat == "darwin" and (darwin_mounts is not None or mounts_file == "/proc/self/mounts"):
        target = _normalize_darwin_dev(device)
        entries = _read_darwin_mounts(darwin_mounts)
        for entry in entries:
            if _normalize_darwin_dev(entry["device"]) == target:
                return entry["mount_point"]
        if re.fullmatch(r"/dev/disk[0-9]+", target):
            for entry in entries:
                if _normalize_darwin_dev(entry["device"]).startswith(target + "s"):
                    return entry["mount_point"]
        return ""
    target = os.path.realpath(device)
    try:
        with open(mounts_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return ""
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and os.path.realpath(_unescape_mount_field(parts[0])) == target:
            return _unescape_mount_field(parts[1])
    return ""


def preview_import_metadata(src: str, title: str = "") -> dict:
    """
    The movie details an import of src (with this title, if any) would store,
    looked up the same way, but without ripping or converting anything: the
    disc's IFO files (which hold the running time and are never encrypted)
    are read where they are. Raises ValueError if src can't be previewed.
    """
    if not os.path.exists(src):
        raise ValueError(f"{src} doesn't exist")
    stem = import_output_stem(src, title)   # as start_import does
    rip_src = optical_device_for(src) or src
    is_image = os.path.isfile(src) and src.lower().endswith((".iso", ".img"))
    print(f"Source: {src}" + (f" (drive {rip_src})" if rip_src != src else ""))
    print(f"Import would be named: {stem}.tdvd")
    # Only a disc knows when it was mastered (a .tdvd keeps it in its
    # metadata, which the lookup reads itself). The import passes it on for a
    # drive; the converter reads it from an image itself
    mastered = (tinydvd_archive.read_volume_info(rip_src).mastered
                if is_device_path(rip_src) or is_image else "")

    def lookup(ifo_dir: str) -> dict:
        if not (tinydvd_archive.is_tdvd_path(ifo_dir)
                or any(n.upper() == "VIDEO_TS.IFO" for n in tinydvd_archive.list_members(ifo_dir))):
            raise ValueError(f"No DVD found at {src} (a drive, a mounted disc, a VIDEO_TS folder, "
                             "an .iso or a .tdvd)")
        return tinydvd_metadata.enrich_movie(
            ifo_dir, title_hint_path=f"{stem}.tdvd", write=False, mastered=mastered,
            tmdb_key=os.environ.get("TMDB_API_KEY", ""), omdb_key=os.environ.get("OMDB_API_KEY", ""))

    if is_device_path(src) or is_image:
        # Read the IFOs straight off the disc, as the import's rip would get
        # them; no need to mount it
        ifos = tinydvd_archive.read_disc_ifos(src)
        if not ifos and is_device_path(src) and mount_point_of(src):
            src = mount_point_of(src)
        else:
            with tempfile.TemporaryDirectory(prefix=".tdvd_lookup_") as tmp:
                for name, data in ifos.items():
                    with open(os.path.join(tmp, name), "wb") as f:
                        f.write(data)
                return lookup(tmp)
    ifo_dir = os.path.join(src, "VIDEO_TS") if os.path.isdir(os.path.join(src, "VIDEO_TS")) else src
    return lookup(ifo_dir)


def _compute_dir_signature(target_path: str, is_library: bool) -> int:
    if not target_path:
        return 0
    try:
        st = os.stat(target_path)
    except OSError:
        return 0xDEADBEEF00000001

    h = hashlib.blake2b(digest_size=8)
    h.update(struct.pack("<QQI", st.st_dev, st.st_ino, st.st_mode))
    if is_library and stat.S_ISDIR(st.st_mode):
        entry_hashes = []
        try:
            with os.scandir(target_path) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        est = entry.stat(follow_symlinks=True)
                    except OSError:
                        continue
                    eh = hashlib.blake2b(digest_size=8)
                    eh.update(entry.name.encode("utf-8", errors="surrogateescape"))
                    eh.update(
                        struct.pack(
                            "<IQQdd",
                            est.st_mode,
                            est.st_ino,
                            est.st_size,
                            est.st_mtime,
                            est.st_ctime,
                        )
                    )
                    entry_hashes.append(eh.digest())
        except OSError:
            pass
        entry_hashes.sort()
        h.update(struct.pack("<Q", len(entry_hashes)))
        for eh in entry_hashes:
            h.update(eh)
    return int.from_bytes(h.digest(), "little")


def _load_item(path: str) -> CatalogItem:
    base = os.path.basename(path.rstrip("/")) or path
    title = tinydvd_archive.strip_tdvd_extension(base)

    size_bytes = 0
    try:
        size_bytes = os.path.getsize(path)
    except OSError:
        pass

    thumb = tinydvd_archive.locate_member(path, tinydvd_archive.THUMBNAIL_NAME)
    meta = tinydvd_archive.read_metadata(path)

    year = 0
    try:
        year = max(0, int(meta.get("year") or 0))
    except (TypeError, ValueError):
        pass
    meta_title = str(meta.get("title") or "").strip()
    raw_subs = meta.get("auto_subtitles")
    auto_subtitles = (
        [dict(entry) for entry in raw_subs if isinstance(entry, dict)]
        if isinstance(raw_subs, list) else []
    )
    disc_subtitles = tinydvd_subtitles.detect_disc_subtitles(path)

    return CatalogItem(
        id=disc_id_for_path(path),
        title=(meta_title or title)[:255],
        path=path,
        size_bytes=size_bytes,
        size_str=format_size(size_bytes),
        has_thumbnail=bool(thumb and thumb.size > 0),
        year=year,
        director=_flatten_meta_field(meta.get("director"))[:127],
        cast=_flatten_meta_field(meta.get("cast"))[:1023],
        genres=_flatten_meta_field(meta.get("genres"))[:127],
        overview=_flatten_meta_field(meta.get("overview"))[:1023],
        auto_subtitles=auto_subtitles,
        disc_subtitles=disc_subtitles,
    )


class TinyDVDLibrary:
    """Thread-safe library catalog, archive reader, OS watcher, and import runner."""

    def __init__(self, target_path: str, on_catalog_change=None, on_import_change=None,
                 on_subtitle_change=None):
        self.catalog_lock = threading.Lock()
        self.catalog_cond = threading.Condition(self.catalog_lock)
        self.import_lock = threading.Lock()
        self.sub_lock = threading.Lock()

        self.on_catalog_change = on_catalog_change
        self.on_import_change = on_import_change
        self.on_subtitle_change = on_subtitle_change

        expanded = self._expand_path(target_path)
        self.target_path = expanded
        self.is_library = os.path.isdir(expanded) and not is_dvd_dir(expanded)

        self.catalog: list[CatalogItem] = []
        self.dir_signature: int = 0
        self.catalog_generation: int = 0
        self.default_disc_path: str = ""
        self.default_disc_id: str = ""
        self.default_disc_title: str = ""

        # Import state
        self.imp_state: int = IMPORT_IDLE
        self.imp_active: bool = False
        self.imp_cancel_requested: bool = False
        self.imp_proc: subprocess.Popen | None = None
        self.imp_thread: threading.Thread | None = None
        self.imp_start_time: int = 0
        self.imp_source: str = ""
        self.imp_title: str = ""
        self.imp_skip_enrichment: bool = False
        self.imp_stage_msg: str = ""
        self.imp_progress_pct: int = -1
        self.imp_error_msg: str = ""
        self.imp_warning_msg: str = ""
        self.imp_result_disc_id: str = ""
        self.imp_result_disc_path: str = ""
        self.imp_result_title: str = ""
        self.imp_logs: list[str] = []
        # Automatic subtitle job state
        self.sub_state: int = SUB_IDLE
        self.sub_active: bool = False
        self.sub_job_id: int = 0
        self.sub_cancel_requested: bool = False
        self.sub_proc: subprocess.Popen | None = None
        self.sub_thread: threading.Thread | None = None
        self.sub_start_time: int = 0
        self.sub_disc_id: str = ""
        self.sub_disc_path: str = ""
        self.sub_disc_title: str = ""
        self.sub_mode: str = tinydvd_subtitles.DEFAULT_MODE
        self.sub_model: str = tinydvd_subtitles.DEFAULT_MODEL
        self.sub_replace_id: str = ""
        self.sub_stage_msg: str = ""
        self.sub_progress_pct: int = -1
        self.sub_error_msg: str = ""
        self.sub_logs: list[str] = []
        self._detected_source: tuple[str, str] = ("", "")
        self._detected_at: float = 0.0

        self.rescan()

        # Reclaim space from imports a crash or power cut cut short
        if self.is_library:
            threading.Thread(target=sweep_stale_work, args=(self.target_path,),
                             name="tdvd-sweep", daemon=True).start()

        self._watch_stop = False
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._watch_thread = threading.Thread(
            target=self._watch_loop, name="tdvd-dir-watch", daemon=True
        )
        self._watch_thread.start()

    @staticmethod
    def _expand_path(path: str) -> str:
        p = os.path.expanduser(path or "")
        if len(p) > 1:
            p = p.rstrip("/")
        return p or "."

    def _wake_watcher(self, byte: bytes = b"w") -> None:
        if self._wake_w >= 0:
            try:
                os.write(self._wake_w, byte)
            except OSError:
                pass

    def wake_sse_clients(self) -> None:
        with self.catalog_cond:
            self.catalog_cond.notify_all()

    def get_generation(self) -> int:
        with self.catalog_lock:
            return self.catalog_generation

    def get_snapshot(self) -> tuple[bool, list[CatalogItem], str]:
        with self.catalog_lock:
            return self.is_library, list(self.catalog), self.target_path

    def find_by_id(self, disc_id: str) -> CatalogItem | None:
        with self.catalog_lock:
            if not disc_id:
                return self.catalog[0] if self.catalog else None
            for it in self.catalog:
                if it.id == disc_id:
                    return it
            return None

    def set_directory(self, dir_path: str) -> None:
        if not dir_path:
            return
        expanded = self._expand_path(dir_path)
        with self.catalog_lock:
            self.target_path = expanded
            self.is_library = True
        self.rescan()
        self._wake_watcher(b"w")

    def rescan(self) -> None:
        with self.catalog_lock:
            tpath = self.target_path
            is_lib = self.is_library

        items: list[CatalogItem] = []
        if os.path.isdir(tpath):
            if not is_lib and is_dvd_dir(tpath):
                items.append(_load_item(tpath))
            else:
                is_lib = True
                try:
                    with os.scandir(tpath) as it:
                        for entry in it:
                            if entry.name.startswith("."):
                                continue
                            full = entry.path
                            try:
                                if entry.is_file(follow_symlinks=True):
                                    if is_tdvd_file(entry.name):
                                        items.append(_load_item(full))
                                elif entry.is_dir(follow_symlinks=True):
                                    if is_dvd_dir(full):
                                        items.append(_load_item(full))
                            except OSError:
                                continue
                except OSError:
                    pass
        else:
            if not is_lib and os.path.exists(tpath):
                items.append(_load_item(tpath))

        items.sort(key=lambda c: (c.title.lower(), c.year, c.id))
        new_sig = _compute_dir_signature(tpath, is_lib)

        changed_cb = None
        with self.catalog_cond:
            self.is_library = is_lib
            self.catalog = items
            if items:
                self.default_disc_path = items[0].path
                self.default_disc_id = items[0].id
                self.default_disc_title = items[0].title
            else:
                self.default_disc_path = ""
                self.default_disc_id = ""
                self.default_disc_title = ""

            if new_sig != self.dir_signature or self.catalog_generation == 0:
                self.dir_signature = new_sig
                self.catalog_generation += 1
                self.catalog_cond.notify_all()
                changed_cb = self.on_catalog_change

        if changed_cb:
            try:
                changed_cb()
            except Exception:
                # A UI callback failing must not stop the watcher thread, but say so
                traceback.print_exc()

    def check_for_changes(self) -> bool:
        with self.catalog_lock:
            if not self.is_library:
                return False
            tpath = self.target_path
            prev_sig = self.dir_signature

        cur_sig = _compute_dir_signature(tpath, True)
        if cur_sig != prev_sig:
            self.rescan()
            return True
        return False

    def _drain_fd(self, fd: int) -> None:
        while True:
            try:
                data = os.read(fd, 1024)
                if not data:
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _coalesce(self, delay_sec: float = 0.10) -> bool:
        r, _, _ = select.select([self._wake_r], [], [], delay_sec)
        if r:
            self._drain_fd(self._wake_r)
        return not self._watch_stop

    def _watch_loop(self) -> None:
        if hasattr(select, "kqueue"):
            self._watch_loop_kqueue()
        elif sys.platform.startswith("linux"):
            self._watch_loop_linux()
        else:
            self._watch_loop_fallback()

    def _watch_loop_kqueue(self) -> None:
        kq = select.kqueue()
        kq.control(
            [
                select.kevent(
                    self._wake_r,
                    filter=select.KQ_FILTER_READ,
                    flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                )
            ],
            0,
            0,
        )

        watched_fd = -1
        watched_path = ""
        o_evtonly = getattr(os, "O_EVTONLY", os.O_RDONLY)
        vnode_mask = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_ATTRIB
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | getattr(select, "KQ_NOTE_LINK", 0)
        )

        try:
            while not self._watch_stop:
                with self.catalog_lock:
                    is_lib = self.is_library
                    tpath = self.target_path
                if self._watch_stop:
                    break

                if not is_lib or watched_fd < 0 or tpath != watched_path:
                    if watched_fd >= 0:
                        os.close(watched_fd)
                        watched_fd = -1
                        watched_path = ""
                    if is_lib and tpath:
                        try:
                            fd = os.open(tpath, o_evtonly)
                            try:
                                kq.control(
                                    [
                                        select.kevent(
                                            fd,
                                            filter=select.KQ_FILTER_VNODE,
                                            flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
                                            fflags=vnode_mask,
                                        )
                                    ],
                                    0,
                                    0,
                                )
                                watched_fd = fd
                                watched_path = tpath
                            except Exception:
                                os.close(fd)
                        except OSError:
                            pass

                try:
                    events = kq.control(None, 4, None)
                except InterruptedError:
                    continue
                except OSError:
                    break

                reopen = False
                fs_event = False
                for ev in events:
                    if ev.ident == self._wake_r:
                        self._drain_fd(self._wake_r)
                        reopen = True
                    elif watched_fd >= 0 and ev.ident == watched_fd:
                        fs_event = True
                        if ev.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME):
                            reopen = True

                if self._watch_stop:
                    break
                if reopen and watched_fd >= 0:
                    os.close(watched_fd)
                    watched_fd = -1
                    watched_path = ""
                if fs_event:
                    if not self._coalesce(0.10):
                        break
                    self.check_for_changes()
        finally:
            if watched_fd >= 0:
                os.close(watched_fd)
            kq.close()

    def _watch_loop_linux(self) -> None:
        libc_name = ctypes.util.find_library("c")
        libc = ctypes.CDLL(libc_name, use_errno=True) if libc_name else None
        in_fd = -1
        if libc and hasattr(libc, "inotify_init1") and hasattr(libc, "inotify_add_watch"):
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_init1.restype = ctypes.c_int
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            libc.inotify_add_watch.restype = ctypes.c_int
            libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
            libc.inotify_rm_watch.restype = ctypes.c_int
            in_fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)

        if in_fd < 0:
            self._watch_loop_fallback()
            return

        # IN_MODIFY(2)|IN_ATTRIB(4)|IN_CLOSE_WRITE(8)|IN_MOVED_FROM(64)|IN_MOVED_TO(128)|IN_CREATE(256)|IN_DELETE(512)|IN_DELETE_SELF(1024)|IN_MOVE_SELF(2048)
        in_mask = 2 | 4 | 8 | 64 | 128 | 256 | 512 | 1024 | 2048
        wd = -1
        watched_path = ""
        poller = select.poll()
        poller.register(self._wake_r, select.POLLIN)
        poller.register(in_fd, select.POLLIN)

        try:
            while not self._watch_stop:
                with self.catalog_lock:
                    is_lib = self.is_library
                    tpath = self.target_path
                if self._watch_stop:
                    break

                if not is_lib or wd < 0 or tpath != watched_path:
                    if wd >= 0:
                        libc.inotify_rm_watch(in_fd, wd)
                        wd = -1
                        watched_path = ""
                    if is_lib and tpath:
                        new_wd = libc.inotify_add_watch(
                            in_fd, tpath.encode("utf-8", errors="surrogateescape"), in_mask
                        )
                        if new_wd >= 0:
                            wd = new_wd
                            watched_path = tpath

                try:
                    ready = poller.poll(-1)
                except InterruptedError:
                    continue

                fs_event = False
                for fd, _ in ready:
                    if fd == self._wake_r:
                        self._drain_fd(self._wake_r)
                        if wd >= 0:
                            libc.inotify_rm_watch(in_fd, wd)
                            wd = -1
                            watched_path = ""
                    elif fd == in_fd:
                        self._drain_fd(in_fd)
                        fs_event = True

                if self._watch_stop:
                    break
                if fs_event:
                    if not self._coalesce(0.10):
                        break
                    self.check_for_changes()
        finally:
            if wd >= 0:
                libc.inotify_rm_watch(in_fd, wd)
            os.close(in_fd)

    def _watch_loop_fallback(self) -> None:
        while not self._watch_stop:
            r, _, _ = select.select([self._wake_r], [], [], 2.0)
            if r:
                self._drain_fd(self._wake_r)
                continue
            if self._watch_stop:
                break
            self.check_for_changes()

    def read_thumbnail(self, disc_path: str) -> bytes | None:
        return tinydvd_archive.read_thumbnail(disc_path) if disc_path else None

    def locate_video(self, disc_path: str, name: str) -> tinydvd_archive.MemberLocation | None:
        """Where a video or audio file's bytes are, inside an archive or a directory."""
        return tinydvd_archive.locate_member(disc_path, name)

    def _notify_import_change(self) -> None:
        if self.on_import_change:
            try:
                self.on_import_change()
            except Exception:
                traceback.print_exc()

    def _append_log(self, line: str) -> None:
        clean = (line or "").rstrip("\r\n")
        if not clean:
            return
        with self.import_lock:
            self.imp_logs.append(clean[:255])
            if len(self.imp_logs) > IMPORT_MAX_LOGS:
                self.imp_logs = self.imp_logs[-IMPORT_MAX_LOGS:]

    def _default_source(self) -> tuple[str, str]:
        """detect_default_source(), at most every few seconds: it walks /media."""
        now = time.monotonic()
        if now - self._detected_at > SOURCE_DETECT_TTL_SEC:
            self._detected_source = detect_default_source()
            self._detected_at = now
        return self._detected_source

    def get_import_status(self) -> dict:
        def_src, def_title = self._default_source()
        with self.import_lock:
            elapsed = int(time.time() - self.imp_start_time) if self.imp_start_time > 0 else 0
            return {
                "platform": sys.platform,
                "state_code": self.imp_state,
                "state": IMPORT_STATE_NAMES.get(self.imp_state, "idle"),
                "active": self.imp_active,
                "elapsed_sec": elapsed,
                "start_time": self.imp_start_time,
                "default_source": def_src,
                "default_title": def_title,
                "source": self.imp_source,
                "title": self.imp_title,
                "stage_msg": self.imp_stage_msg,
                "progress_pct": self.imp_progress_pct,
                "error_msg": self.imp_error_msg,
                "warning_msg": self.imp_warning_msg,
                "result_disc_id": self.imp_result_disc_id,
                "result_disc_path": self.imp_result_disc_path,
                "result_title": self.imp_result_title,
                "logs": list(self.imp_logs),
            }

    def _import_out_dir(self) -> str:
        with self.catalog_lock:
            return self.target_path if self.is_library else (os.path.dirname(self.target_path) or ".")

    def existing_import_target(self, source: str, title: str = "") -> str:
        """
        The file name an import of source would take, if a TinyDVD already
        has it (so the user must be asked before replacing it), else "".
        """
        src = os.path.expanduser((source or "").strip())
        if not src or not os.path.exists(src):
            return ""
        stem = import_output_stem(src, (title or "").strip())
        if stem == "DVD" and is_device_path(src) and not (title or "").strip():
            # No label: the name comes from the rip, so it isn't known yet
            # (and if it's taken then, the new one is kept beside it)
            return ""
        name = f"{stem}.tdvd"
        return name if os.path.exists(os.path.join(self._import_out_dir(), name)) else ""

    def _notify_subtitle_change(self) -> None:
        if self.on_subtitle_change:
            try:
                self.on_subtitle_change()
            except Exception:
                traceback.print_exc()

    def _append_sub_log(self, line: str) -> None:
        clean = (line or "").rstrip("\r\n")
        if not clean:
            return
        with self.sub_lock:
            self.sub_logs.append(clean[:255])
            if len(self.sub_logs) > IMPORT_MAX_LOGS:
                self.sub_logs = self.sub_logs[-IMPORT_MAX_LOGS:]

    def get_subtitle_status(self) -> dict:
        prefs = tinydvd_subtitles.load_preferences()
        with self.sub_lock:
            elapsed = int(time.time() - self.sub_start_time) if self.sub_start_time > 0 else 0
            return {
                "available": tinydvd_subtitles.is_available(),
                "hf_token_configured": tinydvd_subtitles.has_hf_token(),
                "models": list(tinydvd_subtitles.SUPPORTED_MODELS),
                "default_mode": prefs["mode"],
                "default_model": prefs["model"],
                "state_code": self.sub_state,
                "state": SUB_STATE_NAMES.get(self.sub_state, "idle"),
                "active": self.sub_active,
                "job_id": self.sub_job_id,
                "elapsed_sec": elapsed,
                "disc_id": self.sub_disc_id,
                "disc_title": self.sub_disc_title,
                "mode": self.sub_mode,
                "model": self.sub_model,
                "replace_id": self.sub_replace_id,
                "stage_msg": self.sub_stage_msg,
                "progress_pct": self.sub_progress_pct,
                "error_msg": self.sub_error_msg,
                "logs": list(self.sub_logs),
            }

    def start_subtitles(
        self,
        disc_id: str,
        mode: str = "",
        model: str = "",
        replace_id: str = "",
    ) -> tuple[bool, str]:
        if not tinydvd_subtitles.is_available():
            return False, "Automatic subtitling requires faster-whisper (reinstall with './install --with-subtitles')."
        prefs = tinydvd_subtitles.load_preferences()
        chosen_mode = (mode or prefs["mode"]).strip()
        chosen_model = (model or prefs["model"]).strip()
        if chosen_mode not in tinydvd_subtitles.SUPPORTED_MODES:
            return False, f"Invalid subtitle mode: {chosen_mode}"
        if chosen_model not in tinydvd_subtitles.SUPPORTED_MODELS:
            return False, f"Unsupported Whisper model: {chosen_model}"

        item = self.find_by_id(disc_id)
        if not item or (disc_id and item.id != disc_id):
            return False, "Movie not found."

        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        sub_script = os.path.join(scripts_dir, "tinydvd_subtitles.py")
        if not os.path.isfile(sub_script):
            return False, "tinydvd_subtitles.py not found."

        with self.import_lock:
            if self.imp_active:
                return False, "An import job is currently in progress."

        with self.sub_lock:
            if self.sub_active:
                return False, "A subtitle job is already in progress."
            self.sub_state = SUB_RUNNING
            self.sub_active = True
            self.sub_job_id += 1
            self.sub_cancel_requested = False
            self.sub_proc = None
            self.sub_start_time = int(time.time())
            self.sub_disc_id = item.id
            self.sub_disc_path = item.path
            self.sub_disc_title = item.title
            self.sub_mode = chosen_mode
            self.sub_model = chosen_model
            self.sub_replace_id = (replace_id or "").strip()
            self.sub_stage_msg = "Starting automatic subtitling..."
            self.sub_progress_pct = 0
            self.sub_error_msg = ""
            self.sub_logs = [f">>> Generating {chosen_mode} subtitles ({chosen_model}) for {item.title}"]

        tinydvd_subtitles.save_preferences(mode=chosen_mode, model=chosen_model)
        self._notify_subtitle_change()
        t = threading.Thread(
            target=self._subtitle_worker,
            args=(item.path, sub_script, chosen_mode, chosen_model, (replace_id or "").strip()),
            name="tdvd-sub-worker",
            daemon=True,
        )
        with self.sub_lock:
            self.sub_thread = t
        t.start()
        return True, ""

    def _run_sub_step(self, cmd: list[str], on_line) -> int:
        with self.sub_lock:
            if self.sub_cancel_requested:
                raise RuntimeError("Subtitle generation cancelled.")
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
            self.sub_proc = proc
        try:
            if proc.stdout:
                for line in proc.stdout:
                    on_line(line.rstrip("\r\n"))
            rc = proc.wait()
        finally:
            with self.sub_lock:
                self.sub_proc = None
                cancelled = self.sub_cancel_requested
        if cancelled:
            raise RuntimeError("Subtitle generation cancelled.")
        return rc

    def _subtitle_worker(
        self, disc_path: str, sub_script: str, mode: str, model: str, replace_id: str
    ) -> None:
        try:
            cmd = [sys.executable, "-u", sub_script, disc_path, "--mode", mode, "--model", model]
            if replace_id:
                cmd += ["--replace-id", replace_id]

            def on_line(s: str) -> None:
                prog = parse_convert_progress(s)
                if prog is not None:
                    pct, msg = prog
                    changed = False
                    with self.sub_lock:
                        if msg and self.sub_stage_msg != msg:
                            self.sub_stage_msg = msg
                            changed = True
                        if pct >= 0 and self.sub_progress_pct != pct:
                            self.sub_progress_pct = pct
                            changed = True
                    if changed:
                        self._notify_subtitle_change()
                    return
                self._append_sub_log(s)
                self._notify_subtitle_change()

            rc = self._run_sub_step(cmd, on_line)
            if rc != 0:
                raise RuntimeError(f"Subtitle generator exited with status {rc}.")

            self.rescan()
            with self.sub_lock:
                self.sub_state = SUB_DONE
                self.sub_active = False
                self.sub_stage_msg = "Automatic subtitles ready!"
                self.sub_progress_pct = 100
            self._notify_subtitle_change()
        except Exception as exc:
            with self.sub_lock:
                self.sub_proc = None
                self.sub_state = SUB_ERROR
                self.sub_active = False
                self.sub_stage_msg = "Subtitle generation cancelled" if self.sub_cancel_requested else "Subtitle generation failed"
                self.sub_progress_pct = -1
                self.sub_error_msg = str(exc)[:511]
            self._notify_subtitle_change()

    def cancel_subtitles(self) -> None:
        proc = None
        with self.sub_lock:
            self.sub_cancel_requested = True
            proc = self.sub_proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
        self._notify_subtitle_change()

    def start_import(self, source: str, title: str = "", skip_enrichment: bool = False,
                     replace: str = "") -> tuple[bool, str]:
        """
        Start importing source. If its name is taken, the new one is saved
        beside the old one ("<name> (2).tdvd"), unless replace is that file
        name: the user has confirmed replacing that very file.
        """
        src = os.path.expanduser((source or "").strip())
        if not src:
            return False, "Missing DVD source path."
        if not os.path.exists(src):
            return False, f"No such file, folder or drive: {src}"

        scripts_dir = os.path.dirname(os.path.abspath(__file__))
        convert_script = os.path.join(scripts_dir, "convert-to-tinydvd.py")
        if not os.path.isfile(convert_script):
            return False, "convert-to-tinydvd.py not found."

        out_dir = self._import_out_dir()

        if not os.path.isdir(out_dir):
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as e:
                return False, f"Cannot create library directory: {e}"

        # A disc mounted from a drive is ripped from the drive (see
        # optical_device_for); its folder name still makes the title
        rip_src = optical_device_for(src) or src

        with self.sub_lock:
            if self.sub_active:
                return False, "A subtitle job is currently in progress."

        with self.import_lock:
            busy = self.imp_active
        if not busy:
            sweep_stale_work(out_dir)
            space_problem = check_import_space(rip_src, out_dir)
            if space_problem:
                return False, space_problem

        title_clean = (title or "").strip()
        stem = import_output_stem(src, title_clean)
        desired_output = os.path.join(out_dir, f"{stem}.tdvd")
        # Only the very file the user agreed to replace
        replace_output = desired_output if replace and replace == os.path.basename(desired_output) else ""

        with self.import_lock:
            if self.imp_active:
                return False, "An import job is already in progress."
            self.imp_state = IMPORT_CONVERTING
            self.imp_active = True
            self.imp_cancel_requested = False
            self.imp_proc = None
            self.imp_start_time = int(time.time())
            self.imp_source = src
            self.imp_title = title_clean
            self.imp_skip_enrichment = bool(skip_enrichment)
            self.imp_stage_msg = "Starting import..."
            self.imp_progress_pct = -1
            self.imp_error_msg = ""
            self.imp_warning_msg = ""
            self.imp_result_disc_id = ""
            self.imp_result_disc_path = ""
            self.imp_result_title = ""
            self.imp_logs = []
            # Always say what drive detection found (and which import code this
            # is), so a log shows whether the drive was used and why
            self.imp_logs.append(f">>> Import (drive-check 3): source {src}")
            if is_device_path(src):
                self.imp_logs.append(">>> That's a drive; ripping the disc in it")
            elif rip_src != src:
                self.imp_logs.append(f">>> That's the disc in {rip_src}; ripping it from the drive "
                                     "(encrypted discs can't be read as files)")
            else:
                self.imp_logs.append(f">>> Not a disc in a drive ({describe_source_device(src)}); reading it as files")

        self._notify_import_change()
        t = threading.Thread(
            target=self._import_worker,
            args=(rip_src, desired_output, stem, convert_script, bool(skip_enrichment), replace_output),
            name="tdvd-import-worker",
            daemon=True,
        )
        with self.import_lock:
            self.imp_thread = t
        t.start()
        return True, ""

    def _run_import_step(self, cmd: list[str], on_line) -> int:
        """
        Run one import step, streaming its output to on_line. Registers the
        process under the lock, so a cancel can't slip in between starting it
        and being able to kill it. Returns its exit status.
        """
        with self.import_lock:
            if self.imp_cancel_requested:
                raise RuntimeError("Import cancelled.")
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
            self.imp_proc = proc
        try:
            if proc.stdout:
                for line in proc.stdout:
                    on_line(line.rstrip("\r\n"))
            rc = proc.wait()
        finally:
            with self.import_lock:
                self.imp_proc = None
                cancelled = self.imp_cancel_requested
        if cancelled:
            raise RuntimeError("Import cancelled.")
        return rc

    def _handle_convert_line(self, s: str) -> str | None:
        """
        Process one line of output from convert-to-tinydvd.py: update stage/pct
        on `[progress]` lines without flooding imp_logs, drop stray raw ffmpeg
        stats lines, and return a final archive path if reported.
        """
        prog = parse_convert_progress(s)
        if prog is not None:
            pct, msg = prog
            changed = False
            with self.import_lock:
                if msg and self.imp_stage_msg != msg:
                    self.imp_stage_msg = msg
                    changed = True
                if pct >= 0 and self.imp_progress_pct != pct:
                    self.imp_progress_pct = pct
                    changed = True
            if changed:
                self._notify_import_change()
            return None
        if FFMPEG_STATS_RE.match(s):
            return None
        self._append_log(s)
        final_archive = None
        if s.startswith("[output] Final archive: "):
            final_archive = s[len("[output] Final archive: "):].strip()
        elif s.startswith("[metadata]"):
            with self.import_lock:
                self.imp_stage_msg = "Looking up movie details..."
                if self.imp_progress_pct >= 0:
                    self.imp_progress_pct = max(self.imp_progress_pct, 99)
        elif s.startswith("[package]"):
            with self.import_lock:
                self.imp_stage_msg = "Packaging .tdvd archive..."
                self.imp_progress_pct = 99
        elif s.startswith("=== "):
            with self.import_lock:
                self.imp_stage_msg = s.strip("= ").strip()[:200]
        self._notify_import_change()
        return final_archive

    def _run_dvdbackup_with_recovery(
        self,
        dvdbackup_bin: str,
        src: str,
        rip_tmp_dir: str,
        stem: str,
        on_rip_line,
        report: DvdBackupReport,
    ) -> str:
        stdbuf = shutil.which("stdbuf")
        prefix = [stdbuf, "-o0"] if stdbuf else []
        cmd = prefix + [dvdbackup_bin, "-M", "-p", "-i", src, "-o", rip_tmp_dir]
        rc = self._run_import_step(cmd, on_rip_line)

        def existing_rip_dir() -> str:
            try:
                subdirs = [
                    os.path.join(rip_tmp_dir, d)
                    for d in sorted(os.listdir(rip_tmp_dir))
                    if os.path.isdir(os.path.join(rip_tmp_dir, d))
                ]
            except OSError:
                subdirs = []
            return subdirs[0] if subdirs else ""

        mp = mount_point_of(src)
        if rc == 0:
            rip_dir = existing_rip_dir() or rip_tmp_dir
            if mp:
                vts_dir = os.path.join(rip_dir, "VIDEO_TS")
                if os.path.isdir(vts_dir):
                    _rescue_ifos_from_mount(mp, vts_dir, report)
            return rip_dir

        with self.import_lock:
            cancelled = self.imp_cancel_requested
        if cancelled:
            raise RuntimeError("Import cancelled.")

        rip_dir = existing_rip_dir()
        if not rip_dir:
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", stem or "DVD").strip("._")[:32] or "DVD"
            rip_dir = os.path.join(rip_tmp_dir, safe_name)
            os.makedirs(os.path.join(rip_dir, "VIDEO_TS"), exist_ok=True)
        dvd_name = os.path.basename(rip_dir)
        video_ts_dir = os.path.join(rip_dir, "VIDEO_TS")
        os.makedirs(video_ts_dir, exist_ok=True)

        self._append_log(
            f">>> dvdbackup -M exited with status {rc}; attempting partial disc recovery..."
        )
        self._notify_import_change()

        if mp:
            _rescue_ifos_from_mount(mp, video_ts_dir, report)

        num_vts = _vmg_title_set_count(video_ts_dir)
        if num_vts == 0:
            self._append_log(">>> Recovering disc menu/VMG (title set 0)...")
            self._notify_import_change()
            cmd_vmg = prefix + [dvdbackup_bin, "-T", "0", "-p", "-n", dvd_name, "-i", src, "-o", rip_tmp_dir]
            rc_vmg = self._run_import_step(cmd_vmg, on_rip_line)
            if rc_vmg != 0 and 0 not in report.failed_title_sets:
                report.failed_title_sets.append(0)
            num_vts = _vmg_title_set_count(video_ts_dir)
            if num_vts == 0 and mp:
                for cand in (os.path.join(mp, "VIDEO_TS"), mp):
                    num_vts = _vmg_title_set_count(cand)
                    if num_vts > 0:
                        break

        if num_vts > 0:
            for vts in range(1, num_vts + 1):
                with self.import_lock:
                    if self.imp_cancel_requested:
                        raise RuntimeError("Import cancelled.")
                if vts in report.failed_title_sets:
                    _cleanup_bad_vts_ifo(video_ts_dir, vts)
                    continue
                if _vts_already_ripped(video_ts_dir, vts):
                    continue
                self._append_log(f">>> Recovering title set {vts}/{num_vts} individually...")
                self._notify_import_change()
                cmd_t = prefix + [
                    dvdbackup_bin, "-T", str(vts), "-p", "-n", dvd_name, "-i", src, "-o", rip_tmp_dir
                ]
                rc_t = self._run_import_step(cmd_t, on_rip_line)
                if rc_t != 0:
                    if vts not in report.failed_title_sets:
                        report.failed_title_sets.append(vts)
                    _cleanup_bad_vts_ifo(video_ts_dir, vts)

        if not _has_viable_rip(video_ts_dir):
            raise RuntimeError(
                f"dvdbackup exited with status {rc} and no playable video could be recovered. "
                "The disc may be scratched or unreadable."
            )
        self._append_log(">>> Partial rip recovered; continuing with available title sets.")
        self._notify_import_change()
        return rip_dir

    def _import_worker(
        self, src: str, desired_output: str, stem: str, convert_script: str, skip_enrichment: bool,
        replace_output: str = "",
    ) -> None:
        rip_tmp_dir = None
        conv_input = src
        final_archive = desired_output
        rip_report = DvdBackupReport()
        conv_warnings: list[str] = []

        try:
            is_dev = is_device_path(src)

            if is_dev:
                dvdbackup_bin = shutil.which("dvdbackup")
                if not dvdbackup_bin:
                    raise RuntimeError(
                        f"Importing a disc from a drive ({src}) needs dvdbackup, which isn't "
                        "installed. Previously ripped VIDEO_TS folders and .iso images import "
                        "without it."
                    )
                # Rip next to the library, not into the system temp folder,
                # which can be small (on many Linux systems it's in RAM)
                rip_tmp_dir = tempfile.mkdtemp(prefix=".tdvd_rip_", dir=os.path.dirname(desired_output) or ".")
                with self.import_lock:
                    self.imp_state = IMPORT_RIPPING
                    self.imp_stage_msg = "Ripping DVD disc..."
                self._append_log(f">>> Running dvdbackup -M -p -i {src} -o {rip_tmp_dir}")
                self._notify_import_change()

                # Progress: dvdbackup's --progress line covers one file at a
                # time, so the overall figure comes from how much of the disc
                # has been copied, checked every couple of seconds (its output
                # may arrive in bursts through the pipe)
                disc_bytes = _disc_size(src)
                rip_detail = [""]
                rip_done = threading.Event()

                def show_rip_progress() -> None:
                    copied = _tree_size(rip_tmp_dir)
                    pct = min(99, int(100 * copied / disc_bytes)) if disc_bytes else 0
                    msg = f"Ripping DVD disc: {pct}% ({format_size(copied)} of about {format_size(disc_bytes)})"
                    if rip_detail[0]:
                        msg += f" - {rip_detail[0]}"
                    with self.import_lock:
                        if self.imp_state != IMPORT_RIPPING or (self.imp_stage_msg == msg and self.imp_progress_pct == pct):
                            return
                        self.imp_stage_msg = msg[:200]
                        self.imp_progress_pct = pct
                    self._notify_import_change()

                def tick() -> None:
                    while not rip_done.wait(2.0):
                        show_rip_progress()

                def on_rip_line(line: str) -> None:
                    m = DVDBACKUP_PROGRESS_RE.search(line)
                    if m:
                        # Into the status line, not the log: there are thousands
                        rip_detail[0] = m.group(1).strip()
                        return
                    rip_report.record_line(line)
                    self._append_log(line)
                    self._notify_import_change()

                ticker = threading.Thread(target=tick, name="tdvd-rip-progress", daemon=True)
                ticker.start()
                try:
                    conv_input = self._run_dvdbackup_with_recovery(
                        dvdbackup_bin, src, rip_tmp_dir, stem, on_rip_line, rip_report
                    )
                finally:
                    rip_done.set()

                if rip_report.has_warnings():
                    for wline in rip_report.warning_lines():
                        self._append_log(f">>> Warning: {wline}")
                    self._notify_import_change()

                # No title yet (the disc's label couldn't be read up front):
                # dvdbackup names its folder after the disc's title
                ripped_name = os.path.basename(conv_input)
                if conv_input != rip_tmp_dir and stem == "DVD" and not _is_generic_label(ripped_name):
                    stem = _clean_output_stem(_clean_disc_label(ripped_name)) or stem
                    desired_output = os.path.join(os.path.dirname(desired_output), f"{stem}.tdvd")
                    self._append_log(f">>> Disc title: {stem}")

            with self.import_lock:
                self.imp_state = IMPORT_CONVERTING
                self.imp_stage_msg = "Converting to TinyDVD (.tdvd)..."
                self.imp_progress_pct = 0
            self._append_log(f">>> Running convert-to-tinydvd {conv_input} -> {desired_output}")
            self._notify_import_change()

            cmd = [sys.executable, "-u", convert_script, conv_input, desired_output]
            # The rip is just files; when the disc was mastered (a ceiling on
            # the film's year, for the movie details lookup) is only on the disc
            if is_dev:
                mastered = tinydvd_archive.read_volume_info(src).mastered
                if mastered:
                    cmd += ["--disc-mastered", mastered]
            if rip_tmp_dir:
                cmd.append("--delete-rip-before-packaging")
            if skip_enrichment:
                cmd.append("--skip-enrichment")
            if replace_output and replace_output == desired_output:
                cmd.append("--replace")
                self._append_log(f">>> Replacing {os.path.basename(desired_output)}, as confirmed")
            for wline in rip_report.warning_lines():
                cmd += ["--rip-warning", wline]

            def on_convert_line(s: str) -> None:
                nonlocal final_archive
                if s.startswith("[recovery] "):
                    conv_warnings.append(s[len("[recovery] "):].strip())
                elif s.startswith("[warning] ") and not s.startswith("[warning] Metadata lookup failed:"):
                    conv_warnings.append(s[len("[warning] "):].strip())
                out_path = self._handle_convert_line(s)
                if out_path:
                    final_archive = out_path

            rc = self._run_import_step(cmd, on_convert_line)
            if rc != 0:
                raise RuntimeError(f"convert-to-tinydvd failed with exit status {rc}.")

            self.rescan()
            res_id = disc_id_for_path(final_archive)
            matched = self.find_by_id(res_id)
            res_title = matched.title if matched else stem
            warn_summary = (
                rip_report.short_summary(conv_warnings)
                if (rip_report.has_warnings() or conv_warnings)
                else ""
            )

            with self.import_lock:
                self.imp_state = IMPORT_DONE
                self.imp_active = False
                self.imp_warning_msg = warn_summary
                self.imp_stage_msg = (
                    "Import complete (with warnings)" if warn_summary else "Import complete!"
                )
                self.imp_progress_pct = 100
                self.imp_result_disc_id = res_id
                self.imp_result_disc_path = final_archive
                self.imp_result_title = res_title
            self._notify_import_change()
        except Exception as exc:
            with self.import_lock:
                self.imp_proc = None
                self.imp_state = IMPORT_ERROR
                self.imp_active = False
                self.imp_stage_msg = "Import cancelled" if self.imp_cancel_requested else "Import failed"
                self.imp_progress_pct = -1
                msg = str(exc)
                if not self.imp_cancel_requested and _nearly_full(os.path.dirname(desired_output) or "."):
                    msg += " The disk is full, which is the likely cause: free up some space and try again."
                self.imp_error_msg = msg[:511]
            self._notify_import_change()
        finally:
            if rip_tmp_dir and os.path.isdir(rip_tmp_dir):
                shutil.rmtree(rip_tmp_dir, ignore_errors=True)

    def cancel_import(self) -> None:
        proc = None
        with self.import_lock:
            self.imp_cancel_requested = True
            proc = self.imp_proc
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
        self._notify_import_change()

    def destroy(self) -> None:
        self.cancel_import()
        self.cancel_subtitles()
        self._watch_stop = True
        self._wake_watcher(b"q")
        with self.catalog_cond:
            self.catalog_cond.notify_all()
        if self._watch_thread and self._watch_thread.is_alive():
            self._watch_thread.join(timeout=2.0)
        with self.import_lock:
            t = self.imp_thread
        if t and t.is_alive():
            t.join(timeout=2.0)
        with self.sub_lock:
            st = self.sub_thread
        if st and st.is_alive():
            st.join(timeout=2.0)
        for fd_attr in ("_wake_r", "_wake_w"):
            fd = getattr(self, fd_attr, -1)
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, fd_attr, -1)
