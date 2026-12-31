# TinyDVD

*A [boutell](https://boutell.dev) jawn*

**TinyDVD shrinks DVDs to roughly 2GB, preserving quality without losing the original menus, special features and director commentaries.**

Each DVD becomes a `tdvd` file. The TinyDVD application provides both native and web-based players. The web player is a simple standalone webserver. You can stream DVDs from your home server over Tailscale, menus, special features and all. I've tried it successfully from hotel rooms. There is also desktop integration, so you can launch `tdvd` files from your desktop and view previews.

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

## If your DVD contains errors

`tinydvd` will recover as best it can during the import. Areas that are not corrupted in the original DVD should play correctly. At the end of the import, `tinydvd` will tell you what time ranges are damaged and how long those tracks are, to give you an idea as to whether the damage is actually in the main movie or not.

## Advanced Stuff

See [advanced stuff](./advanced-stuff.md) for manual installation, development, command line operation, etc.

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

### "How does it work?"

TinyDVD converts a DVD's `VOB` files to a slimmed-down `mvob` format. Each half-second of an `mvob` file contains all of the same metadata as before, plus a *pointer* into an `mp4` video file in sleek, (relatively) modern H.264 format. Each audio track, commentaries included, gets its own AAC `mp4` file.

To keep playback smooth, the TinyDVD player app pays attention to whether a seek is actually required between half-second intervals. If there is no jump needed, TinyDVD lets the video keep playing smoothly. If a seek is needed, the player seeks.

So a `tdvd` file is just an uncompressed `zip` file laid out like a DVD's `VIDEO_TS` folder, except with `mvob` rather than `VOB` files, plus the `mp4` files that go with them. Problem solved.

`tdvd` files also contain a JSON manifest file for metadata like the film title, year, director and cast members. This allows for convenient search.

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

TinyDVD is licensed under the **GNU General Public License v2.0 or later** (`GPL-2.0-or-later`; see [`LICENSE`](LICENSE)).

Third-party libraries and tools used by TinyDVD:

- **`libmpv`**: **LGPL-2.1-or-later** core (commonly built as **GPL-2.0-or-later** / **GPL-3.0** by OS distributions and Homebrew when GPL features/FFmpeg are enabled)
- **`libdvdread`** *(optional, loaded at runtime via `ctypes` by `scripts/tinydvd_rip.py` when ripping from an optical drive)*: **GPL-2.0-or-later**
- **`cairo`**: **LGPL-2.1** or **MPL-1.1**
- **`pango` / `pangocairo`**: **LGPL-2.0-or-later** / **LGPL-2.1-or-later**
- **`SDL2`** & **`zlib`**: **zlib License**
- **Python 3**: **PSF-2.0 License**
- **`faster-whisper`** *(optional, for automatic subtitles)*: **MIT License**

The web player bundles **hls.js** (**Apache-2.0**) in `web/vendor/`, with its license; see `web/vendor/README`.

External tools invoked only as separate subprocesses (`ffmpeg`, and optional `zenity`/`kdialog`) are governed by their respective licenses and are not bundled with TinyDVD.

