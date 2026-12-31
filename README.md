# TinyDVD

*A [boutell](https://boutell.dev) jawn*

**TinyDVD shrinks DVDs to roughly 2GB, preserving quality without losing the original menus, special features and director commentaries.**

Each DVD becomes a `tdvd` file. The TinyDVD application provides both native and web-based players. The web player is a simple standalone webserver. You can stream DVDs from your home server over Tailscale, menus, special features and all. I've tried it successfully from hotel rooms.

![TinyDVD desktop library](docs/screenshots/desktop-library.png)

![Interactive DVD menu playback with controls and virtual remote](docs/screenshots/player-menu.png)

## Requirements

**MacOS or Linux.** The Linux install script was tested on Debian and should also work on Ubuntu. There is untested support for other distributions as well. Let me know your findings and, hopefully, send PRs.

**Homebrew, for MacOS.** Homebrew's installer also installs the Xcode command line tools if you don't have them yet.

## Quick install guide

```bash
./install
```

The script will ask for `sudo` permission to install missing dependencies and put the binary in place. If you're concerned, see below for manual installation instructions or review the script. To install without `sudo`, use `./install --prefix ~/.local`. To also pre-install optional automatic subtitling (`faster-whisper` + ~1.5 GB `medium` model, requires Python >= 3.9), pass `./install --with-subtitles` (or answer `y` when prompted; TinyDVD works normally without it with `--without-subtitles`). To remove TinyDVD (but not your movies), use `./install --uninstall`.

## Quick usage guide

* Launch the `tinydvd` application, which should appear normally in your Linux desktop (and your `PATH`), and in `Applications` on MacOS.
* Click the Import button.
* Put a DVD in the drive.
* Import it. (Much time passes. You'll need up to 1.5x the disc's size free while it works, at most about 13GB.)
* The TinyDVD appears in the application's film library.

By convention, `.tdvd` files are kept in `~/Movies` (on a Mac) or `~/Videos` (on Linux). The `tinydvd` app lists them for you, with a nice search interface. `tinydvd` also arranges things so that you can double-click these from the desktop to launch the player.

## Web player usage guide

1. **Start the server:**

```bash
# Serve your videos folder to this computer only (http://localhost:8080):
tinydvd --serve

# Let other devices on your network connect too:
tinydvd --serve --bind 0.0.0.0

# Serve a different folder, not ~/Movies or ~/Videos
tinydvd --serve /path/to/movies
```

The web player asks for a password. On first run, `tinydvd --serve` makes a random one, prints it, and saves it in `~/.config/tinydvd/web-password` (Linux) or `~/Library/Application Support/tinydvd/web-password` (Mac). Edit that file to choose your own.

Add `--allow-web-import` to get an Import button in the web player too, handy on a headless server. It's off by default because it lets anyone with the password run the ripping tools on any path the server can read.

Want to use it from somewhere else? The web player doesn't support HTTPS, and I don't really recommend exposing it to the Internet directly. Instead, access it via Tailscale.

### Running the web player in the background

**To keep it running all the time (Linux with systemd: Ubuntu, Debian, ...)**, `./install` adds a `tinydvd-web-service` command:
```bash
tinydvd-web-service enable                      # your videos folder, every network, port 8080
tinydvd-web-service enable --port 9000 --library /srv/movies --bind 127.0.0.1
tinydvd-web-service status
tinydvd-web-service disable
```

It installs a system service, `tinydvd-web`, that starts at boot. The service runs as you, never as root, with your files and your web password. Installing it needs administrator rights, so `enable` and `disable` ask for your password through `sudo` (from a root shell, use `--user <name>`). Unlike `tinydvd --serve`, the service listens on every network by default (`--bind 0.0.0.0`), because a server only this computer can reach isn't much use. Settings you leave out keep their current values. They're saved in `~/.config/tinydvd/web-service.conf`; if you edit that file by hand, run `sudo systemctl restart tinydvd-web` afterwards.

To view the logs: `journalctl -u tinydvd-web`

`tinydvd-web-service enable` prints the password, but the service doesn't write it to the log. 

`./install --uninstall` both stops and removes the service.

Use `enable` again after upgrades.

## Player Controls

It should be intuitive, but here's the stuff that will speed you up:

| Key / Input | Action |
| --- | --- |
| **Arrow Keys** (`↑` `↓` `←` `→`) *(in Menu)* | Navigate interactive DVD menu buttons |
| **Enter** / **Space** *(in Menu)* | Activate ("click") highlighted menu button |
| **Mouse Move / Left Click** | Hover and click DVD menu buttons directly (the cursor hides after 2 seconds without mouse activity) |
| **Left / Right Arrow** (`←` `→`) *(in Clip)* | Seek **-10s / +10s** along the clip timeline |
| **Shift + Left / Right** (`⇧←` `⇧→`) | Seek **-60s / +60s** (-1 min / +1 min) along the clip timeline |
| **Down / Up Arrow** (`↓` `↑`) *(in Clip)* | Seek **-60s / +60s** (-1 min / +1 min) along the clip timeline |
| **`,` / `.`** *(Comma / Period)* | Seek **-10s / +10s** along the clip timeline |
| **`0` – `9`** | Jump directly to **0% – 90%** of the current clip's timeline |
| **`[` / `]`** or **PageUp / PageDown** | Jump to **Previous / Next Chapter** |
| **`N`** | **Next** track (skip to the end of the current video — handy for ads and warnings) |
| **`C`** or **`S`** | Cycle **subtitles and closed captions**: `Off` → each subtitle track the disc offers → the line-21 `Closed Captions`, when the video has them → any generated automatic subtitle tracks (`Auto — …`) → `Off` |
| **`A`** | Cycle **Audio** tracks (`Track 1` → `Track 2` → …) |
| **Space** *(in Clip / BOV title)* | Toggle playback pause (in a DVD menu, activates highlighted button) |
| **M** | Return to DVD Root Menu |
| **Escape** | Go up a menu level (or back to the library if at root menu) |
| **R** | Toggle on-screen virtual remote (`▲ ▼ ◄ ►`, `OK`, `Menu`, `Esc`) |
| **`?`** | Toggle keyboard shortcuts help overlay |
| **F** | Toggle Fullscreen |
| **Q** / **Ctrl-C** | Quit |

`tinydvd --help` prints the same list. Both the desktop player HUD and the web player also provide on-screen playback controls, mute, a seek bar, a virtual remote, and the `?` shortcuts modal.

## You can stop reading now

That's what you most likely need to know. Read on if you want to know more.

## But why did you build this in 2026?

My household has taken a renewed interest in owning our own media. But we don't want a stack of easily scratched physical media in the living room. So I blew the dust off Handbrake and started ripping the DVDs we legally own.

This went great until my household discovered we only had the movie. No special features, no commentaries, et cetera. I had underrated the value of DVDs *as an experience.*

So I looked at my options. I could back up an entire DVD image and play that, but that takes ~6GB due to inefficient MPEG2 compression. I could convert all of the tracks, not just the main film, but that doesn't give you track titles or a menu. I could throw AI at every DVD and create a menu by asking it to read the subtitles... and that's a cool idea someone might build... but I wanted the original DVD experience.

So I asked myself: why hasn't this already been done?

Because a DVD is not what you think it is. There is no XML file announcing the track titles and calling out all the buttons and what they do. There is no map. It is all territory.

A DVD is a program written for a virtual machine. Think "Atari 2600 with video duct-taped to it." Every half-second of that DVD can have code associated with it. The audio, video, and code are married to one another. The menu buttons are painted and their interactions handled on the fly by the VM code.

The creators of Handbrake and similar rippers saw this mess and said: that's a mess. But we can still spot the movie. It's the biggest track.

So that's how Handbrake and similar tools find the movie and start converting it to something more svelte, like H.264. And that's where their quest ends.

Sensible people would be happy with that. But I wanted those damn menus, special features and commentaries in a smaller format. So I came up with an alternative solution.

## Yeah but... 2026?

To point out the obvious: AI made this project practical. That's why 2026. But it still ate plenty of spare time. Software projects are 90% debugging, testing and refining and only 10% "main battle operations."

## What about Blu-Ray?

I don't have a Blu-Ray player. But at first glance they are structured quite differently, and they mostly use H.264 already, so you wouldn't gain much by giving them a similar treatment.

## How it works

TinyDVD converts a DVD's `VOB` files to a slimmed-down `mvob` format. Each half-second of an `mvob` file contains all of the same metadata as before, plus a *pointer* into an `mp4` video file in sleek, (relatively) modern H.264 format. Each audio track, commentaries included, gets its own AAC `mp4` file.

To keep playback smooth, the TinyDVD player app pays attention to whether a seek is actually required between half-second intervals. If there is no jump needed, TinyDVD lets the video keep playing smoothly. If a seek is needed, the player seeks.

So a `tdvd` file is just an uncompressed `zip` file laid out like a DVD's `VIDEO_TS` folder, except with `mvob` rather than `VOB` files, plus the `mp4` files that go with them. Problem solved.

`tdvd` files also contain a JSON manifest file for metadata like the film title, year, director and cast members. This allows for convenient search.

## Why H.264? Why not compress it even more?

Even though it is lossy, H.264 is a good match for preserving the original quality of MPEG2 nearly intact while saving enough space to be a big help. And since DVDs are pretty low-resolution to start with, I hate to throw out even more information. But I'm curious to hear about any experiments you might try with other formats, especially with regard to quality.

## Advanced Stuff

### Manual Installation and Development

For working on TinyDVD itself, install the dependencies and build in place:

```bash
./scripts/install-deps.sh
cmake -B build -S .
cmake --build build
```

<details>
<summary>Or install dependencies manually (macOS / Debian / Ubuntu / Fedora / Arch)</summary>

#### macOS (Homebrew)
```bash
brew install cmake pkg-config mpv sdl2 cairo pango zlib ffmpeg python@3.12
```

#### Linux (Debian / Ubuntu)
```bash
sudo apt-get update
sudo apt-get install -y \
    build-essential cmake pkg-config \
    libdvdread8 \
    libmpv-dev libsdl2-dev libgl1-mesa-dev \
    libcairo2-dev libpango1.0-dev zlib1g-dev \
    ffmpeg python3 python3-venv
```

#### Linux (Fedora / RHEL)
```bash
sudo dnf install -y \
    gcc gcc-c++ cmake pkgconf-pkg-config \
    libdvdread \
    mpv-libs-devel SDL2-devel mesa-libGL-devel \
    cairo-devel pango-devel zlib-devel \
    ffmpeg python3
```

#### Linux (Arch Linux)
```bash
sudo pacman -S --needed cmake base-devel pkgconf libdvdread mpv sdl2 cairo pango zlib ffmpeg python
```

#### Optional: ripping from a drive (`libdvdread`)
Importing a disc straight from an optical drive runs [`scripts/tinydvd_rip.py`](scripts/tinydvd_rip.py) using `libdvdread` (with automatic `.IFO` → `.BUP` fallback, per-title-set error survival, and live progress). The Linux commands above include it (`libdvdread8t64` on Ubuntu 24.04+); on macOS, `brew install libdvdread`. It isn't needed to build TinyDVD, play `.tdvd` files, or import ripped `VIDEO_TS` folders or `.iso` images (mounted automatically with `hdiutil` on macOS; mounted first or extracted with `7z` on Linux).
</details>

This builds the player at `./build/tinydvd`, which runs straight from the source tree.

### Step-by-Step Manual Workflow

#### Step 1: Rip a DVD (If Starting from a Physical Disc)

If you are starting from a disc in an optical drive, use `dvdbackup` to rip it to disk first (if you already have a ripped DVD folder or `.iso`, skip to Step 2):

```bash
# macOS (find your DVD drive with `diskutil list`, e.g., /dev/rdisk4):
./scripts/tinydvd_rip.py /dev/rdisk4 ./rips/MY_MOVIE

# Linux (default optical drive /dev/sr0):
./scripts/tinydvd_rip.py /dev/sr0 ./rips/MY_MOVIE
```

#### Step 2: Convert with `convert-to-tinydvd`

Run [`scripts/convert-to-tinydvd`](scripts/convert-to-tinydvd.py) on your ripped DVD folder or `.iso` image to produce a single `.tdvd` file (or an unpacked folder):

```bash
# Produce a single-file .tdvd archive (metadata enrichment is enabled by default):
./scripts/convert-to-tinydvd ./rips/MY_MOVIE ~/Videos/MY_MOVIE.tdvd

# Skip online metadata enrichment if offline or desired:
./scripts/convert-to-tinydvd ./rips/MY_MOVIE ~/Videos/MY_MOVIE.tdvd --skip-enrichment

# Also look the movie up on TMDb or OMDb, with your own API keys:
./scripts/convert-to-tinydvd ./rips/MY_MOVIE ~/Videos/MY_MOVIE.tdvd --tmdb-key "your_tmdb_key" --omdb-key "your_omdb_key"

# Or from an ISO image:
./scripts/convert-to-tinydvd /path/to/movie.iso ~/Videos/MY_MOVIE.tdvd

# Or package an already-converted tinydvd directory into a single .tdvd file without re-encoding:
./scripts/convert-to-tinydvd ./tinydvds/MY_MOVIE ~/Videos/MY_MOVIE.tdvd

# Custom H.264 CRF quality and preset:
./scripts/convert-to-tinydvd ./rips/MY_MOVIE ~/Videos/MY_MOVIE.tdvd --crf 18 --preset slow

# Add or regenerate automatic subtitles on an existing TinyDVD after import (requires --with-subtitles):
tinydvd-subtitles ~/Videos/MY_MOVIE.tdvd --mode english --model medium
```

After importing, both the desktop library (`Subs` button on each movie card) and the web UI (`Subtitles` button, when `--allow-web-import` is enabled) show any built-in subtitle tracks and languages already present on the disc's main program so you can decide whether to generate automatic subtitles in the source language or English (`source` / `english`), choose a Whisper model (`small`, `medium`, `large-v2`, `large-v3`), optionally save a HuggingFace token (also accepted via `--hf-token` / `HF_TOKEN`) for faster model downloads, remember your last-used choices, and replace previously generated automatic tracks cleanly via `metadata.json` without modifying existing DVD subpicture or line-21 closed caption tracks.

#### Step 3: Play with `tinydvd`

Launch the player with no arguments to open the native **Library Browser & DVD Importer UI** (defaulting to `~/Movies` on macOS, or your desktop's Videos folder on Linux, usually `~/Videos`), point it at a library folder, or pass a `.tdvd` file / converted directory directly to start playback (or map `.tdvd` / `.tinydvd` to `tinydvd` in your file manager):

```bash
# Launch the native Library Browser & DVD Importer UI:
./build/tinydvd
./build/tinydvd ~/Movies

# Or launch playback directly on a movie:
./build/tinydvd ~/Videos/MY_MOVIE.tdvd

# Or start directly in fullscreen:
./build/tinydvd --fullscreen ~/Videos/MY_MOVIE.tdvd

# Unpacked tinydvd directories are also supported:
./build/tinydvd ./tinydvds/MY_MOVIE
```

#### Step 4: Web Player & Library Catalog (`--serve`)

You can stream any `.tdvd` movie or an entire folder of movies to modern web browsers over HTTP/WebSocket with **full interactive DVD menu navigation, seeking, chapter stepping, and subtitle controls**:

```bash
# Play a single movie in direct web cinema mode:
./build/tinydvd --serve ./tinydvds/MY_MOVIE.tdvd

# Or serve an entire collection with catalog browsing and search:
./build/tinydvd --serve ./tinydvds/

# Custom port, reachable from other devices on your network:
./build/tinydvd --serve ./tinydvds/ --port 8080 --bind 0.0.0.0

# Also allow importing DVDs from the browser:
./build/tinydvd --serve ./tinydvds/ --allow-web-import
```

* **Login**: one shared password (see [Web player usage guide](#web-player-usage-guide)). Logins last 30 days; changing the password signs everyone out.
* **Built-in DVD Importer** (with `--allow-web-import`): Click **"+ Import DVD"** in the library header to rip an optical disc (`libdvdread` via `tinydvd_rip.py`), convert it to `.tdvd`, and refresh the catalog without leaving the browser.
* **Multi-Session Isolation**: Every browser tab and device gets its own independent DVD VM and playback timeline—different family members can watch or browse different movies at the same time without interfering with each other.
* **Streaming straight from your files**: the web player reads the same video and audio files as the desktop player, in place inside each `.tdvd`, with no copies, conversion or cache. Videos stream as HLS in segments of a few seconds, so starting, seeking and skipping chapters download only what's needed, which keeps things quick over slower connections too. Only the audio track you're listening to is downloaded. Safari plays HLS itself; other browsers use the bundled [hls.js](https://github.com/video-dev/hls.js). While a video loads, the player shows a spinner and the disc waits for it.
* **Live Catalog Search**: Search your collection instantly by **actor, director, genre, title, year**, or plot summary.

![TinyDVD web player streaming in a browser](docs/screenshots/web-player.png)

### Movie Metadata (`tinydvd_metadata.py`)

To add refreshed cast, directors, release years and plot summaries to `.tdvd` files you already have:

```bash
# Look up one movie:
./scripts/tinydvd_metadata.py ./tinydvds/MY_MOVIE.tdvd

# Look up every movie in a folder:
./scripts/tinydvd_metadata.py ./tinydvds/

# Also use TMDb and/or OMDb, with your own free API keys:
export TMDB_API_KEY="your_tmdb_key"
export OMDB_API_KEY="your_omdb_key"
./scripts/tinydvd_metadata.py ./tinydvds/Dune.tdvd

# Or manually supply/override metadata fields:
./scripts/tinydvd_metadata.py ./tinydvds/Dune.tdvd --director "Denis Villeneuve" --year 2021 --cast "Timothée Chalamet, Zendaya"
```

Where the details come from, in this order:
- **[TMDb](https://www.themoviedb.org/settings/api)**, if you have set a key. This product uses the TMDB API but is not endorsed or certified by TMDB.
- **[OMDb](https://www.omdbapi.com/apikey.aspx)**, if you have set a key.
- **[Wikidata](https://www.wikidata.org/)**, with no key needed. Its data is CC0. The plot summary comes from the movie's English Wikipedia article (CC BY-SA 4.0); its source and link are saved in the metadata next to it.

Only the title, and the year if known, is sent. When several films share a title, a film newer than the disc (by the date it was mastered, read from the disc when importing from a drive) is passed over, then the one whose running time is closest to the disc's main feature wins. If nothing matches, the last word or two of the title are dropped, since disc labels often end in leftovers (`DUNE_PART_TWO_OK`), as long as the film then found fits the disc.

To see what an import would find for a disc, without importing it:

```bash
tinydvd --lookup                 # the disc in the drive
tinydvd --lookup /dev/sr0 --title "Dune: Part Two"
```

It looks the disc up exactly as the import dialog's "Fetch movie metadata" option does and prints the `metadata.json` the import would store. It reads only the disc's small IFO files (where its running time is), so it takes seconds. It also works on a mounted disc, a `VIDEO_TS` folder, an `.iso`, or a `.tdvd`.

Changing a `.tdvd` file (metadata or thumbnail) writes a new copy next to it and swaps it in, so an interrupted update never damages the original. It needs enough free space for a second copy while it runs.

### Thumbnails & Cover Art (`tinydvd-set-thumbnail`)

New `.tdvd` files get a thumbnail during conversion. It looks for a frame from an interactive menu whose `.mvob` defines menu buttons (skipping copyright warnings and single-button intro loops), checking the main feature's title-set menu first and then disc-level or other title-set menus, falling back to 30 seconds into the largest title.

You can embed or update thumbnails in existing `.tdvd` archives at any time, without re-encoding:

```bash
# Automatically extract and embed a menu/movie frame in an existing .tdvd:
./scripts/tinydvd-set-thumbnail ./tinydvds/MY_MOVIE.tdvd

# Embed a custom movie poster or cover image:
./scripts/tinydvd-set-thumbnail ./tinydvds/MY_MOVIE.tdvd ./posters/cover.jpg

# Batch-add thumbnails to an entire folder of .tdvd files:
./scripts/tinydvd-set-thumbnail ./tinydvds/*.tdvd

# Check which .tdvd archives already have embedded thumbnails:
./scripts/tinydvd-set-thumbnail --check ./tinydvds/*.tdvd

# Overwrite existing thumbnails with --force:
./scripts/tinydvd-set-thumbnail --force ./tinydvds/MY_MOVIE.tdvd

# Use a frame 10 minutes into the main feature instead:
./scripts/tinydvd-set-thumbnail --force --time 00:10:00 ./tinydvds/MY_MOVIE.tdvd
```

## More Technical Details (Under the Hood)

### System Architecture

Each DVD title set and menu domain is decomposed into two paired assets:

1. **Compact Meta-VOB (`VIDEO_TS.mvob`, `VTS_xx_0.mvob`, `VTS_xx_1..N.mvob`):**
   - Preserves original 2048-byte Navigation Packs (`NV_PCK`) with PCI button highlight tables and DSI metadata.
   - Collapses **all** MPEG-2 video sectors in each VOBU into a **single** 2048-byte sector containing the 40-byte [`mvob_video_ref_t`](src/mvob_parser.h#L16-L27) pointer descriptor.
   - Preserves Subpicture (`SPU`) 2-bit RLE overlay sectors (`0x20..0x3F`) for interactive menu buttons, Closed Captions (SDH), and subtitles.
   - Reduces `.mvob` container size by **~98.8%** compared to original `.VOB` files (e.g., ~96 MB total across a 7.8 GB dual-layer DVD).

2. **Companion Video and Audio (`VIDEO_TS_VIDEO.mp4`, `VTS_xx_0_VIDEO.mp4`, `VTS_xx_VIDEO.mp4`, plus `…_AUDIO_1.mp4`, `…_AUDIO_2.mp4`, … per audio track):**
   - Encodes video with `libx264` (`-crf 18 -preset slow -tune film`) and every audio track with stereo AAC (`-c:a aac -b:a 192k`), in the disc's own audio stream order, so the DVD's audio choices pick the right track.
   - Stores each as a fragmented MP4 with an index of its fragments at the start ([`scripts/tinydvd_mp4.py`](scripts/tinydvd_mp4.py)). The desktop player (mpv) plays the video file with its audio files as tracks; the web player streams the very same files as HLS. Nothing is stored twice.
   - An edit list hides the encoder's frame reordering delay, so both players see every frame at its exact original time.
   - Preserves still-frame menu timelines (`tpad`) so every menu `VOB_ID` maps 1:1 to its `NV_PCK` presentation timestamps.
   - Uses byte-level `concat:` protocol on multi-file title VOBs (`VTS_xx_1..N.VOB`) to preserve continuous MPEG-PS timestamps across 1 GB VOB splits.
   - Keeps each video's frame size (720x480 NTSC or 720x576 PAL), frame rate (29.97 or 25, read from the disc's IFO files) and aspect ratio (4:3 or 16:9), so menu button and subtitle coordinates match the video 1:1.
   - Keeps film at its exact timing, including soft-telecined NTSC film's 3:2 cadence, and deinterlaces only the frames the disc marks as interlaced (one frame per field, 59.94 or 50 per second), so mixed film and video titles play like they do on a DVD player.
   - Keeps the disc's line-21 closed captions (CEA-608), byte for byte, each on the frame it came with, inside the H.264 video, where mpv and other players find them ([`scripts/tinydvd_captions.py`](scripts/tinydvd_captions.py)). They're read from the source and put back after encoding, because ffmpeg's deinterlacer would otherwise garble them.

3. **Custom DVD Virtual Machine & Smooth Playback Engine ([`src/dvd_vm_bridge.c`](src/dvd_vm_bridge.c)):**
   - Replaces `libdvdnav` and `libdvdread` with a dedicated DVD VM instruction evaluator (`Groups 0..6`, `GPRM[0..15]`, `SPRM[0..23]`, `RSM` resume slots), a compact `.mvob` indexer, and a clean-room, bounds-checked `.IFO`/`.BUP` & PCI/HLI parser ([`src/dvd_ifo.c`](src/dvd_ifo.c)).
   - Tracks expected presentation timestamps across VOBUs: when consecutive VOBUs have contiguous timestamps, `libmpv` ([`src/mpv_controller.c`](src/mpv_controller.c)) continues playing smoothly without issuing redundant seeks.
   - Composites 2-bit RLE DVD subpictures and menu button highlights over the `libmpv` OpenGL video frame via [`src/spu_compositor.c`](src/spu_compositor.c), including timed DCSQ `STP_DSP` expiration for movie Closed Captions and subtitles.

4. **Single-File `.tdvd` / `.tinydvd` Container ([`src/tdvd_archive.c`](src/tdvd_archive.c)):**
   - Uses a standard uncompressed ZIP (`ZIP_STORED`, with `ZIP64` for files over 4 GB). The ZIP index at the end of the file gives the byte range of every `.IFO`, `.mvob` and `.mp4` inside it.
   - Because the video and audio are already compressed, `ZIP_STORED` adds zero CPU overhead and allows `.IFO`/`.BUP` tables to be loaded directly into memory while `.mvob` navigation sectors (`fseeko`), the desktop player's video and audio (`mpv_stream_cb_add_ro` custom `tdvd://` protocol in [`src/mpv_controller.c`](src/mpv_controller.c) using `pread`) and the web player's HLS segments (byte ranges) are all read **directly in place from the `.tdvd` file without unpacking**.
   - Any `.tdvd` file can also be inspected with standard tools (`unzip -l MY_MOVIE.tdvd`).

### Binary Descriptor (`mvob_video_ref_t`)

```c
#pragma pack(push, 1)
typedef struct {
    uint32_t magic;           // 0x4D564F42 ("MVOB")
    uint16_t version;         // 0x0001
    uint16_t vts_id;          // Video Title Set index (e.g., 1 for VTS_01)
    uint32_t vobu_index;      // VOBU index within cell
    uint64_t pts_nanos;       // Target presentation timestamp in the companion video
    uint32_t duration_nanos;  // VOBU duration in nanoseconds
    uint8_t  is_idr;          // 1 if VOBU start boundary (IDR frame)
    uint8_t  reserved[15];    // Zero padding
} mvob_video_ref_t;
#pragma pack(pop)
```

### Transcoded Output Directory Layout

An unpacked directory and a `.tdvd` archive hold the same files:

```text
tinydvds/MY_MOVIE/
├── VIDEO_TS.IFO                  # Original Video Manager navigation metadata
├── VIDEO_TS.BUP                  # VMG backup
├── VIDEO_TS.mvob                 # Compact VMGM menu Meta-VOB (NV_PCK + 1 video ref/VOBU + SPU)
├── VIDEO_TS_VIDEO.mp4            # Companion VMGM menu H.264 video
├── VIDEO_TS_AUDIO_1.mp4          # ...and its AAC audio
├── VTS_01_0.IFO                  # Title set 1 navigation metadata
├── VTS_01_0.BUP                  # Title set 1 backup
├── VTS_01_0.mvob                 # Compact VTSM menu Meta-VOB (NV_PCK + 1 video ref/VOBU + SPU)
├── VTS_01_0_VIDEO.mp4            # Companion VTSM menu H.264 video
├── VTS_01_0_AUDIO_1.mp4          # ...and its AAC audio
├── VTS_01_1.mvob                 # Compact title Meta-VOB (~99% smaller than original VOB)
├── VTS_01_VIDEO.mp4              # Companion title H.264 video
├── VTS_01_AUDIO_1.mp4            # AAC audio, one file per DVD audio stream
├── VTS_01_AUDIO_2.mp4
├── vts_01_keyframes.txt          # Generated x264 keyframe table
├── thumbnail.png                 # Embedded menu/feature thumbnail for library UI and file managers
└── metadata.json                 # Movie details (title, year, director, cast, genres, overview)
```

### Running Tests

```bash
cmake --build build
ctest --test-dir build --output-on-failure
```

This runs the C tests (MVOB parser, subtitle compositor, DVD VM, desktop playback through mpv) and the Python tests (web server and HLS streaming, archive helpers, converter). The playback tests use `tests/fixtures/TestDisc.tdvd`, a half-megabyte synthetic disc (test patterns, a two-button menu, chapters, two audio tracks and a subtitle track). `tests/fixtures/make-test-disc.sh` rebuilds it; that needs `dvdauthor`, which the tests themselves don't.

---

## Frequently Asked Questions

### "Why no Windows support?"

Right now releasing this as source makes the most sense for me. When things settle down I might do binary builds, at which point a Windows executable could make sense.

### "How is this different from handbrake?"

Handbrake doesn't keep the menus. Typically with Handbrake you save just the main movie, or you can save the individual tracks and figure out which ones are special features by hand, etc. TinyDVD keeps the menus, and produces a single file that functionally behaves like the original DVD when you launch it. Which one you prefer depends on how you feel about DVD menus (I enjoy them, in a retro way) and how much time you want to put into manually preserving special features.

### "How is this different from dvdshrink?"

dvdshrink's big advantage is that it produces an actual DVD. To do that and still save space, you have to either discard parts you don't need, or reencode at a lower MPEG2 quality level. So either you give up content, or you give up significant quality, or both. Handbrake and TinyDVD both use H.264, which preserves **most** of the original quality while saving \~50% of the space or more.

### "Why no Blu-Ray support?"

It's quite a different format to start with, I don't personally have a Blu-Ray drive, and a lot of Blu-Rays are already using H.264 compression natively (not all apparently, but in general I can't assume there would be much of an improvement in disk space).

### "What if I prefer zero quality loss over saving disk space?"

If that's your preference, I suggest that you use `dvdbackup` and then use `vlc` to play the resulting folder.

### "Why did you choose H.264 compression?"

It's well-optimized for low-resolution video (DVD is considered quite low resolution these days), and people usually trust it as a next step after DVD (it's the default in Handbrake). A lot of newer codecs are mostly optimized for high resolution. But I could make the video codec configurable if there's interest. That would also make a nice open source contribution.

### "How can I help?"

Import your DVDs. Play them, watch them, give me feedback on the outcome as compared to the actual DVD. Send me the import logs if there are failures. Send me pull requests with improvements and fixes.

### "How do I contribute to the code?"

Please only do this if you are actually using TinyDVD. Contributions should come from a place like:

**"I hit a bug and I fixed it and I've verified the fix with my actual DVD,"** or

**"I added a feature based on a real need and I've verified that it works with my actual DVD."**

This cuts down on low-effort AI contributions (AI is allowed).

Thanks!

---

## License & Third-Party Dependencies

TinyDVD's own source code is licensed under the **MIT License** (see [`LICENSE.md`](LICENSE.md)).

When built and linked into binaries (`libtinydvd_core` / `tinydvd`), TinyDVD relies on system-provided third-party libraries (and does **not** link against `libdvdread`, `libdvdnav`, or `libdvdcss`):

- **`libmpv`**: **LGPL-2.1-or-later** core (commonly built as **GPL-2.0-or-later** / **GPL-3.0** by OS distributions and Homebrew when GPL features/FFmpeg are enabled)
- **`cairo`**: **LGPL-2.1** or **MPL-1.1**
- **`pango` / `pangocairo`**: **LGPL-2.0-or-later** / **LGPL-2.1-or-later**
- **`SDL2`** & **`zlib`**: **zlib License**
- **Python 3**: **PSF-2.0 License**

The web player bundles **hls.js** (**Apache-2.0**) in `web/vendor/`, with its license; see `web/vendor/README`.

When compiled against a typical distribution or Homebrew GPL-enabled build of `libmpv`, **any distributed compiled binary packages are combined works subject to the GPL** (requiring corresponding source availability and GPL license notices if you redistribute binaries). If built against an LGPL-only `libmpv` (e.g., `-Dgpl=false`), no GPL-licensed library is linked into `libtinydvd_core`.

External tools invoked only as separate subprocesses (`ffmpeg`, optional `libdvdread` loaded only inside `scripts/tinydvd_rip.py`, and optional `zenity`/`kdialog`) are governed by their respective licenses and are not bundled with TinyDVD.

