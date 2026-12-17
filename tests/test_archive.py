#!/usr/bin/env python3
"""
Tests for scripts/tinydvd_archive.py, the package helpers every Python tool
shares, and for disc IDs.
"""

from __future__ import annotations

import importlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

import tinydvd_archive  # noqa: E402
import tinydvd_library  # noqa: E402
from tinydvd_library import default_library_path, disc_id_for_path, xdg_videos_dir  # noqa: E402


def make_archive(path: str, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)


def test_locate_and_read(tmp: str) -> None:
    arc = os.path.join(tmp, "Movie.TDVD")
    make_archive(arc, {"VIDEO_TS.IFO": b"ifo", "Thumbnail.PNG": b"\x89PNGdata", "VTS_01_VIDEO.mkv": b"mkvbytes"})
    assert tinydvd_archive.is_tdvd_path(arc)
    loc = tinydvd_archive.locate_member(arc, "vts_01_video.MKV")
    assert loc and loc.kind == "slice" and loc.size == 8
    with open(arc, "rb") as f:
        f.seek(loc.offset)
        assert f.read(loc.size) == b"mkvbytes"
    assert loc.ffmpeg_input().startswith("subfile,,start,")
    assert tinydvd_archive.read_thumbnail(arc) == b"\x89PNGdata"
    assert tinydvd_archive.read_member(arc, "VIDEO_TS.IFO", max_bytes=2) is None  # over the limit
    assert tinydvd_archive.locate_member(arc, "missing.mkv") is None
    print("  - Case-insensitive lookup, in-place byte ranges, size limits: OK")


def test_rewrite_keeps_original_on_failure(tmp: str) -> None:
    arc = os.path.join(tmp, "Keep.tdvd")
    make_archive(arc, {"a.mkv": b"A" * 1000, "Metadata.JSON": b'{"title": "Old"}'})
    tinydvd_archive.write_members(arc, {"metadata.json": b'{"title": "New"}', "thumbnail.png": b"png"})
    with zipfile.ZipFile(arc) as zf:
        names = zf.namelist()
        assert sorted(names) == ["a.mkv", "metadata.json", "thumbnail.png"], names
        assert zf.read("a.mkv") == b"A" * 1000
    assert tinydvd_archive.read_metadata(arc)["title"] == "New"

    # A failure part way through leaves the original untouched and no temp files
    before = open(arc, "rb").read()

    class Boom(Exception):
        pass

    real_copy = shutil.copyfileobj

    def failing_copy(*_args, **_kwargs):
        raise Boom()

    shutil.copyfileobj = failing_copy
    try:
        tinydvd_archive.rewrite_archive(arc, {"metadata.json": b"{}"})
        raise AssertionError("expected failure")
    except Boom:
        pass
    finally:
        shutil.copyfileobj = real_copy
    assert open(arc, "rb").read() == before
    assert [n for n in os.listdir(tmp) if n.endswith(".tmp")] == []
    print("  - Members replaced by atomic rewrite; original intact after a failure: OK")


def test_sidecar_metadata(tmp: str) -> None:
    arc = os.path.join(tmp, "Side.tdvd")
    make_archive(arc, {"a.mkv": b"x"})
    with open(os.path.join(tmp, "Side.json"), "w") as f:
        json.dump({"title": "From Sidecar"}, f)
    assert tinydvd_archive.read_metadata(arc)["title"] == "From Sidecar"
    print("  - Sidecar metadata fallback: OK")


def test_place_without_overwrite(tmp: str) -> None:
    dest = os.path.join(tmp, "Taken.tdvd")
    with open(dest, "wb") as f:
        f.write(b"original")
    src = os.path.join(tmp, ".new.tmp")
    with open(src, "wb") as f:
        f.write(b"new")
    assert not tinydvd_archive.place_without_overwrite(src, dest)
    assert open(dest, "rb").read() == b"original"
    free = os.path.join(tmp, "Free.tdvd")
    assert tinydvd_archive.place_without_overwrite(src, free)
    assert open(free, "rb").read() == b"new" and not os.path.exists(src)
    print("  - Never overwrites an existing archive: OK")


def test_disc_ids() -> None:
    a = disc_id_for_path("/lib/Alien: X.tdvd")
    b = disc_id_for_path("/lib/Alien_ X.tdvd")
    assert a != b, (a, b)
    assert a == disc_id_for_path("/elsewhere/Alien: X.tdvd")
    assert all(c.isalnum() or c in "-_" for c in a)
    print("  - Distinct, URL-safe disc IDs for similar names: OK")


def test_default_library_path(tmp: str) -> None:
    # The tests below give each config folder explicitly; a real
    # XDG_CONFIG_HOME (GitHub's Ubuntu runners set one) would override them
    saved = os.environ.pop("XDG_CONFIG_HOME", None)
    try:
        _test_default_library_path(tmp)
    finally:
        if saved is not None:
            os.environ["XDG_CONFIG_HOME"] = saved


def _test_default_library_path(tmp: str) -> None:
    home = os.path.join(tmp, "home")
    cfg = os.path.join(home, ".config")
    os.makedirs(cfg)
    # Nothing exists: each platform's convention
    assert default_library_path(home, "darwin") == os.path.join(home, "Movies")
    assert default_library_path(home, "linux") == os.path.join(home, "Videos")
    # A translated Videos folder from user-dirs.dirs wins on Linux
    with open(os.path.join(cfg, "user-dirs.dirs"), "w", encoding="utf-8") as f:
        f.write('# comment\nXDG_DESKTOP_DIR="$HOME/Bureau"\nXDG_VIDEOS_DIR="$HOME/Vid\u00e9os"\n')
    vids = os.path.join(home, "Vid\u00e9os")
    assert xdg_videos_dir(home) == vids
    assert default_library_path(home, "linux") == vids  # configured, even before it exists
    os.makedirs(os.path.join(home, "Videos"))
    assert default_library_path(home, "linux") == os.path.join(home, "Videos")  # configured one missing
    os.makedirs(vids)
    assert default_library_path(home, "linux") == vids
    # macOS ignores the XDG file; Movies falls back to Videos
    assert default_library_path(home, "darwin") == os.path.join(home, "Videos")
    # Absolute paths, "disabled" ($HOME itself) and a custom XDG_CONFIG_HOME
    other = os.path.join(tmp, "other")
    os.makedirs(other)
    with open(os.path.join(other, "user-dirs.dirs"), "w", encoding="utf-8") as f:
        f.write('XDG_VIDEOS_DIR="/srv/media"\n')
    assert xdg_videos_dir(home, other) == "/srv/media"
    with open(os.path.join(other, "user-dirs.dirs"), "w", encoding="utf-8") as f:
        f.write('XDG_VIDEOS_DIR="$HOME/"\n')
    assert xdg_videos_dir(home, other) is None
    print("  - Default library folder, including translated XDG Videos: OK")


def test_import_housekeeping(tmp: str) -> None:
    lib = os.path.join(tmp, "lib")
    os.makedirs(lib)
    old_stage = os.path.join(lib, ".tdvd_stage_abc")
    os.makedirs(os.path.join(old_stage, "VIDEO_TS"))
    with open(os.path.join(old_stage, "VIDEO_TS", "VTS_01_VIDEO.mkv"), "wb") as f:
        f.write(b"x" * 1000)
    old_tmp = os.path.join(lib, ".tdvd_tmp_xyz.tdvd")
    with open(old_tmp, "wb") as f:
        f.write(b"y" * 10)
    live_rip = os.path.join(lib, ".tdvd_rip_live")
    os.makedirs(live_rip)
    keep = os.path.join(lib, ".hidden_user_file")
    with open(keep, "wb") as f:
        f.write(b"z")
    long_ago = 1_000_000_000
    for root, dirs, files in os.walk(old_stage):
        for n in dirs + files:
            os.utime(os.path.join(root, n), (long_ago, long_ago))
    for p in (old_stage, old_tmp, keep):
        os.utime(p, (long_ago, long_ago))
    freed = tinydvd_library.sweep_stale_work(lib)
    assert freed == 1010, freed
    assert not os.path.exists(old_stage) and not os.path.exists(old_tmp)
    assert os.path.isdir(live_rip)  # recently written: an import in progress
    assert os.path.exists(keep)  # not ours
    print("  - Stale import leftovers removed, live ones and others kept: OK")

    # Space check: a 1000-byte source needs its size plus the safety margin
    src = os.path.join(tmp, "src")
    os.makedirs(os.path.join(src, "VIDEO_TS"))
    with open(os.path.join(src, "VIDEO_TS", "VTS_01_1.VOB"), "wb") as f:
        f.write(b"v" * 1000)
    assert tinydvd_library.import_space_needed(src, False) == 1000
    real = tinydvd_library.shutil.disk_usage
    try:
        tinydvd_library.shutil.disk_usage = lambda _p: shutil._ntuple_diskusage(10**12, 10**12 - 100, 100)
        msg = tinydvd_library.check_import_space(src, lib)
        assert "Not enough disk space" in msg and "free up" in msg.lower(), msg
        tinydvd_library.shutil.disk_usage = lambda _p: shutil._ntuple_diskusage(10**12, 0, 10**12)
        assert tinydvd_library.check_import_space(src, lib) == ""
    finally:
        tinydvd_library.shutil.disk_usage = real
    assert tinydvd_library.import_space_needed("/dev/nonexistent-drive", True) == tinydvd_library.DVD9_BYTES * 3 // 2
    print("  - Import disk-space estimate and warning: OK")


def test_mounted_disc_drive(tmp: str) -> None:
    # A mounted DVD is ripped from its drive (encrypted discs can't be read as
    # files); everything else is read where it is
    mounts = os.path.join(tmp, "mounts")
    with open(mounts, "w") as f:
        f.write("/dev/nvme0n1p2 / ext4 rw 0 0\n"
                "/dev/sr0 /media/trox/A\\040Disc udf ro,nosuid 0 0\n"
                "/dev/loop3 /media/trox/IMAGE iso9660 ro 0 0\n"
                "tmpfs /run tmpfs rw 0 0\n")
    find = lambda p: tinydvd_library.optical_device_for(p, mounts, platform="linux")  # noqa: E731
    assert find("/media/trox/A Disc") == "/dev/sr0"
    assert find("/media/trox/A Disc/VIDEO_TS") == "/dev/sr0"
    assert find("/media/trox/A Disc2") == ""  # a different folder, not inside the mount
    assert find("/media/trox/IMAGE") == ""  # a mounted image file: read as files
    assert find("/home/trox/rips/MOVIE") == ""
    assert tinydvd_library.optical_device_for("/media/trox/A Disc", mounts, platform="darwin") == ""

    darwin_mounts = (
        "/dev/disk3s5 on / (apfs, local, journaled, nobrowse, root data)\n"
        "/dev/disk4 on /Volumes/MY_DVD (udf, local, nodev, nosuid, read-only, noowners)\n"
        "/dev/disk5 on /Volumes/MY_ISO (udf, local, nodev, nosuid, read-only)\n"
        "/dev/disk6 on /Volumes/FLASH (exfat, local, nodev, nosuid)\n"
        "/dev/disk7s1 on /Volumes/SLICE_DVD (udf, local, nodev, nosuid, read-only)\n"
    )
    diskinfo = {
        "/dev/disk4": {
            "OpticalDeviceType": "DVD-ROM",
            "OpticalMediaType": "DVD-ROM",
            "BusProtocol": "USB",
            "VirtualOrPhysical": "Physical",
        },
        "/dev/disk5": {
            "OpticalDeviceType": "DVD-ROM",
            "BusProtocol": "Disk Image",
            "VirtualOrPhysical": "Virtual",
        },
        "/dev/disk6": {"BusProtocol": "USB", "VirtualOrPhysical": "Physical"},
        "/dev/disk7s1": {"OpticalMediaType": "DVD-R", "BusProtocol": "USB", "VirtualOrPhysical": "Physical"},
    }
    info_cb = lambda d: diskinfo.get(d, {})  # noqa: E731
    find_mac = lambda p: tinydvd_library.optical_device_for(  # noqa: E731
        p, platform="darwin", darwin_mounts=darwin_mounts, darwin_diskinfo=info_cb
    )
    assert find_mac("/Volumes/MY_DVD") == "/dev/rdisk4"
    assert find_mac("/Volumes/MY_DVD/VIDEO_TS") == "/dev/rdisk4"
    assert find_mac("/Volumes/MY_DVD2") == ""
    assert find_mac("/Volumes/MY_ISO") == ""  # mounted .iso disk image must be ignored
    assert find_mac("/Volumes/FLASH") == ""
    assert find_mac("/Volumes/SLICE_DVD") == "/dev/rdisk7"
    assert tinydvd_library.mount_point_of("/dev/disk4", platform="darwin", darwin_mounts=darwin_mounts) == "/Volumes/MY_DVD"
    assert tinydvd_library.mount_point_of("/dev/rdisk4", platform="darwin", darwin_mounts=darwin_mounts) == "/Volumes/MY_DVD"
    assert tinydvd_library.mount_point_of("/dev/rdisk7", platform="darwin", darwin_mounts=darwin_mounts) == "/Volumes/SLICE_DVD"
    assert tinydvd_library.mount_point_of("/dev/rdisk9", platform="darwin", darwin_mounts=darwin_mounts) == ""

    def_src, def_title = tinydvd_library.detect_default_source(
        platform="darwin",
        darwin_mounts=darwin_mounts,
        darwin_diskinfo=info_cb,
        volumes_dir="",
    )
    assert def_src == "/Volumes/MY_DVD" and def_title == tinydvd_library.import_output_stem("/Volumes/MY_DVD")

    synth_vols = os.path.join(tmp, "Volumes")
    os.makedirs(os.path.join(synth_vols, "DISC_FOLDER", "VIDEO_TS"), exist_ok=True)
    with open(os.path.join(synth_vols, "DISC_FOLDER", "VIDEO_TS", "VIDEO_TS.IFO"), "wb") as f:
        f.write(b"DVDVIDEO-VMG")
    assert tinydvd_library.detect_default_source(
        platform="darwin",
        darwin_mounts="/dev/disk3s5 on / (apfs, local)\n",
        darwin_diskinfo=lambda _d: {},
        volumes_dir=synth_vols,
    ) == (
        os.path.join(synth_vols, "DISC_FOLDER"),
        tinydvd_library.import_output_stem(os.path.join(synth_vols, "DISC_FOLDER")),
    )
    assert tinydvd_library.detect_default_source(
        platform="darwin",
        darwin_mounts="/dev/disk3s5 on / (apfs, local)\n",
        darwin_diskinfo=lambda _d: {},
        volumes_dir="",
    ) == ("", "")
    print("  - Mounted discs are ripped from their drive: OK")

    # A drive is named after its disc's label, not the drive ("sr0")
    image = os.path.join(tmp, "disc.img")
    pvd = bytearray(2048)
    pvd[0], pvd[1:6] = 1, b"CD001"
    pvd[40:72] = b"DUNE_PART_ONE".ljust(32)
    with open(image, "wb") as f:
        f.write(b"\0" * 16 * 2048 + bytes(pvd))
    assert tinydvd_library.disc_volume_label(image) == "DUNE_PART_ONE"
    assert tinydvd_library._clean_disc_label("DUNE_PART_ONE") == "Dune Part One"
    with open(image, "wb") as f:
        f.write(b"\0" * 17 * 2048)
    assert tinydvd_library.disc_volume_label(image) == ""
    assert tinydvd_library.disc_volume_label(os.path.join(tmp, "missing")) == ""
    for generic in ("", "sr0", "DVD_VIDEO", "cdrom", "VIDEO_TS"):
        assert tinydvd_library._is_generic_label(generic), generic
    assert not tinydvd_library._is_generic_label("DUNE")
    print("  - Discs in a drive are named by their volume label: OK")


def test_replace_needs_confirmation(tmp: str) -> None:
    """The converter replaces an existing TinyDVD only when told to"""
    converter = importlib.import_module("convert-to-tinydvd")
    lib = os.path.join(tmp, "replace_lib")
    os.makedirs(lib)
    src = os.path.join(tmp, "replace_src")
    os.makedirs(src)
    with open(os.path.join(src, "VIDEO_TS.IFO"), "wb") as f:
        f.write(b"new")
    old = os.path.join(lib, "Movie.tdvd")
    with open(old, "wb") as f:
        f.write(b"the old one")

    real_stdin = sys.stdin
    sys.stdin = io.StringIO("y\n")   # not a terminal: nobody to ask, so no
    try:
        assert converter.confirm_replace(old, True, False) is False
        assert converter.confirm_replace(old, True, True) is True
        assert converter.confirm_replace(os.path.join(lib, "Other.tdvd"), True, False) is False
        try:  # a TinyDVD folder isn't written into without the say-so
            converter.confirm_replace(src, False, False)
            raise AssertionError("wrote into an existing folder")
        except SystemExit:
            pass
    finally:
        sys.stdin = real_stdin

    kept = converter.build_archive(src, old, {"title": "Movie"}, replace=False)
    assert kept == os.path.join(lib, "Movie (2).tdvd"), kept
    with open(old, "rb") as f:
        assert f.read() == b"the old one"
    assert converter.build_archive(src, old, {"title": "Movie"}, replace=True) == old
    assert tinydvd_archive.read_member(old, "VIDEO_TS.IFO", 100) == b"new"
    assert tinydvd_archive.read_metadata(old)["title"] == "Movie"
    assert sorted(os.listdir(lib)) == ["Movie (2).tdvd", "Movie.tdvd"]   # no temporary files left
    print("  - Replacing an existing TinyDVD only when confirmed: OK")


def _make_vobu(hli_ss: int, btn_ns: int, pts_sec: float, dur_sec: float) -> bytes:
    nv = bytearray(2048)
    nv[0:4] = b"\x00\x00\x01\xba"
    nv[14:18] = b"\x00\x00\x01\xbb"
    nv[38:42] = b"\x00\x00\x01\xbf"
    nv[44] = 0x00
    struct.pack_into(">H", nv, 45 + 0x60, hli_ss & 3)
    nv[45 + 0x71] = btn_ns & 0x3F
    nv[45 + 0x72] = 0

    ref = bytearray(2048)
    ref[0:4] = b"\x00\x00\x01\xba"
    ref[14:18] = b"\x00\x00\x01\xe0"
    struct.pack_into(
        "<4sHHIQIB",
        ref,
        23,
        b"BOVM",
        1,
        1,
        0,
        int(round(pts_sec * 1e9)),
        int(round(dur_sec * 1e9)),
        1,
    )
    return bytes(nv + ref)


def _make_run(hli_ss: int, btn_ns: int, pts_sec: float, total_sec: float) -> bytes:
    chunks = bytearray()
    cur = 0.0
    while cur < total_sec - 1e-6:
        step = min(2.0, total_sec - cur)
        chunks.extend(_make_vobu(hli_ss, btn_ns, pts_sec + cur, step))
        cur += step
    return bytes(chunks)


def _write_files(folder: str, files: dict[str, bytes]) -> None:
    os.makedirs(folder, exist_ok=True)
    for name, data in files.items():
        with open(os.path.join(folder, name), "wb") as f:
            f.write(data)


def test_thumbnailer_menu_selection(tmp: str) -> None:
    """Thumbnailer inspects .mvob button tables to find the real interactive menu."""
    thumb = importlib.import_module("tinydvd-thumbnailer")

    # 1. Dragon's Lair layout: main feature VTS_06 has empty VTS_06_0, tiny 1-frame VTS_05_0,
    #    and real 4-button main menu in VIDEO_TS after single-button attract + 0-button logo.
    dl_dir = os.path.join(tmp, "dl_pkg")
    _write_files(dl_dir, {
        "VTS_06_VIDEO.mp4": b"\0" * (200 * 1024),
        "VTS_06_0_VIDEO.mp4": b"\0" * 2048,
        "VTS_05_0_VIDEO.mp4": b"\0" * (96 * 1024),
        "VTS_05_0.mvob": _make_run(1, 6, 0.0, 0.5),
        "VIDEO_TS_VIDEO.mp4": b"\0" * (150 * 1024),
        "VIDEO_TS.mvob": (
            _make_run(1, 1, 0.0, 43.0)
            + _make_run(1, 0, 43.0, 13.0)
            + _make_run(1, 4, 56.5, 5.0)
            + _make_run(2, 0, 61.5, 10.0)  # hli_ss=2 preserves the 4 buttons from VOBU 3
        ),
    })
    assert thumb.frame_candidates(thumb.list_videos(dl_dir), package=dl_dir)[0] == ("VIDEO_TS_VIDEO.mp4", 61.5)

    # 2. Warning-only VIDEO_TS (0 buttons) must be ignored in favor of main feature fallback
    warn_dir = os.path.join(tmp, "warn_pkg")
    _write_files(warn_dir, {
        "VTS_01_VIDEO.mp4": b"\0" * (200 * 1024),
        "VIDEO_TS_VIDEO.mp4": b"\0" * (150 * 1024),
        "VIDEO_TS.mvob": _make_run(1, 0, 0.0, 10.0),
    })
    warn_cands = thumb.frame_candidates(thumb.list_videos(warn_dir), package=warn_dir)
    assert all(name != "VIDEO_TS_VIDEO.mp4" for name, _sec in warn_cands), warn_cands
    assert warn_cands[0] == ("VTS_01_VIDEO.mp4", 30)

    # 3. Main feature's own multi-button VTS_04_0 menu beats VIDEO_TS menu
    main_dir = os.path.join(tmp, "main_pkg")
    _write_files(main_dir, {
        "VTS_04_VIDEO.mp4": b"\0" * (200 * 1024),
        "VTS_04_0_VIDEO.mp4": b"\0" * (120 * 1024),
        "VTS_04_0.mvob": _make_run(1, 4, 0.0, 60.0),
        "VIDEO_TS_VIDEO.mp4": b"\0" * (150 * 1024),
        "VIDEO_TS.mvob": _make_run(1, 4, 0.0, 30.0),
    })
    assert thumb.frame_candidates(thumb.list_videos(main_dir), package=main_dir)[0] == ("VTS_04_0_VIDEO.mp4", 5.0)

    # 4. Real synthetic fixture TestDisc.tdvd selects its 2-button VTS_01_0 menu
    fixture = os.path.join(REPO_ROOT, "tests", "fixtures", "TestDisc.tdvd")
    assert thumb.frame_candidates(thumb.list_videos(fixture), package=fixture)[0] == ("VTS_01_0_VIDEO.mp4", 0.51)
    out_png = os.path.join(tmp, "testdisc_thumb.png")
    assert thumb.pick_frame(fixture, out_png) == ("VTS_01_0_VIDEO.mp4", 0.51)
    assert os.path.isfile(out_png) and os.path.getsize(out_png) > 0
    print("  - Thumbnailer selects multi-button interactive menus: OK")


def main() -> int:
    print("=== Running TinyDVD archive helper tests ===")
    tmp = tempfile.mkdtemp(prefix="tinydvd_test_archive_")
    try:
        test_locate_and_read(tmp)
        test_rewrite_keeps_original_on_failure(tmp)
        test_sidecar_metadata(tmp)
        test_place_without_overwrite(tmp)
        test_disc_ids()
        test_default_library_path(tmp)
        test_import_housekeeping(tmp)
        test_mounted_disc_drive(tmp)
        test_replace_needs_confirmation(tmp)
        test_thumbnailer_menu_selection(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("All archive helper tests passed!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
