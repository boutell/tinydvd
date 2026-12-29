#!/usr/bin/env bash
# tinydvd dependency installer script
# Supports macOS (Homebrew) and Linux (Debian/Ubuntu, Fedora, Arch)
#
# Usage:
#   ./scripts/install-deps.sh [options]
#
# Options:
#   -h, --help           Show this help text

set -euo pipefail

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
    SUDO="sudo"
fi

# Say why the package manager needs sudo before it asks for a password
explain_package_sudo() {
    if [ "$(id -u)" -ne 0 ]; then
        echo ""
        echo "=== Administrator rights needed ==="
        echo "The build tools and libraries TinyDVD needs are installed with your system"
        echo "package manager ($1), which needs administrator rights, so sudo may ask"
        echo "for your password. It installs a C compiler, CMake, pkg-config, ffmpeg, Python,"
        echo "the development files for mpv, SDL2, OpenGL, Cairo, Pango and zlib, and"
        echo "libdvdread where your distribution has it. To install packages yourself"
        echo "instead, press Ctrl-C now (the README lists the exact commands)."
        echo ""
    fi
}

main() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help)
                sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
                exit 0
                ;;
            *)
                echo "Unknown option: $1 (try --help)" >&2
                exit 1
                ;;
        esac
    done

    echo "=== tinydvd Dependency Installer ==="

    OS="$(uname -s)"
    case "$OS" in
        Darwin)
            echo "Detected operating system: macOS"
            if ! command -v brew >/dev/null 2>&1; then
                echo "Error: Homebrew is required on macOS. Install it from https://brew.sh/"
                exit 1
            fi
            echo "Installing core dependencies via Homebrew (pinning python@3.12 without altering default python3)..."
            brew install \
                cmake \
                pkg-config \
                mpv \
                sdl2 \
                cairo \
                pango \
                ffmpeg \
                python@3.12
            ;;
        Linux)
            echo "Detected operating system: Linux"
            if [ -f /etc/debian_version ]; then
                echo "Detected Debian/Ubuntu-based distribution."
                echo "Refreshing apt package lists and installing packages (may require sudo)..."
                explain_package_sudo apt-get
                $SUDO apt-get update
                DVDREAD_PKG="libdvdread8"
                if apt-cache show libdvdread8t64 >/dev/null 2>&1; then
                    DVDREAD_PKG="libdvdread8t64"
                fi
                $SUDO apt-get install -y \
                    build-essential \
                    cmake \
                    pkg-config \
                    "$DVDREAD_PKG" \
                    libmpv-dev \
                    libsdl2-dev \
                    libgl1-mesa-dev \
                    libcairo2-dev \
                    libpango1.0-dev \
                    zlib1g-dev \
                    ffmpeg \
                    python3 \
                    python3-venv
            elif [ -f /etc/fedora-release ] || [ -f /etc/redhat-release ]; then
                echo "Detected Fedora/RHEL-based distribution."
                explain_package_sudo dnf
                $SUDO dnf install -y \
                    gcc \
                    gcc-c++ \
                    cmake \
                    pkgconf-pkg-config \
                    libdvdread \
                    mpv-libs-devel \
                    SDL2-devel \
                    mesa-libGL-devel \
                    cairo-devel \
                    pango-devel \
                    zlib-devel \
                    ffmpeg \
                    python3
            elif [ -f /etc/arch-release ]; then
                echo "Detected Arch Linux."
                explain_package_sudo pacman
                $SUDO pacman -S --needed --noconfirm \
                    base-devel \
                    cmake \
                    pkgconf \
                    libdvdread \
                    mpv \
                    sdl2 \
                    cairo \
                    pango \
                    zlib \
                    ffmpeg \
                    python
            else
                echo "Unknown Linux distribution. Please manually install:"
                echo "  - cmake, pkg-config, C11 compiler, zlib dev headers"
                echo "  - libmpv (mpv dev headers and library)"
                echo "  - SDL2, cairo, pango (development headers and libraries)"
                echo "  - ffmpeg with libx264 support"
                echo "  - python3 (>= 3.8)"
                echo "  - Optional (for physical optical drive ripping): libdvdread"
                exit 1
            fi
            ;;
        *)
            echo "Unsupported operating system: $OS"
            exit 1
            ;;
    esac

    echo ""
    echo "=== Verifying Installed Dependencies ==="
    if [ "$OS" = "Darwin" ]; then
        export PKG_CONFIG_PATH="/opt/homebrew/lib/pkgconfig:/usr/local/lib/pkgconfig${PKG_CONFIG_PATH:+:${PKG_CONFIG_PATH}}"
    fi
    pkg-config --modversion mpv || echo "Warning: mpv pkg-config not found"
    pkg-config --modversion sdl2 || echo "Warning: sdl2 pkg-config not found"
    pkg-config --modversion cairo || echo "Warning: cairo pkg-config not found"
    pkg-config --modversion pangocairo || echo "Warning: pangocairo pkg-config not found"
    if python3 -c 'import ctypes.util, sys; sys.exit(0 if ctypes.util.find_library("dvdread") else 1)' >/dev/null 2>&1 \
        || [ -e /opt/homebrew/lib/libdvdread.dylib ] || [ -e /usr/local/lib/libdvdread.dylib ]; then
        echo "libdvdread (optional): found"
    else
        echo "Optional libdvdread not found (only needed to import a disc from a drive; .tdvd playback, VIDEO_TS folders and .iso images work without it)."
    fi
    ffmpeg -version | head -n 1 || echo "Warning: ffmpeg not found"
    cmake --version | head -n 1 || echo "Warning: cmake not found"

    PINNED_PYTHON=""
    if [ "$OS" = "Darwin" ]; then
        PY312_PREFIX="$(brew --prefix python@3.12 2>/dev/null || true)"
        if [ -n "$PY312_PREFIX" ] && [ -x "${PY312_PREFIX}/bin/python3.12" ]; then
            PINNED_PYTHON="${PY312_PREFIX}/bin/python3.12"
        fi
    elif [ -x /usr/bin/python3 ]; then
        PINNED_PYTHON="/usr/bin/python3"
    fi
    if [ -z "$PINNED_PYTHON" ] && command -v python3 >/dev/null 2>&1; then
        PINNED_PYTHON="$(command -v python3)"
    fi

    if [ -n "$PINNED_PYTHON" ]; then
        HOST_ARCH="$(uname -m)"
        echo "Pinned Python: $PINNED_PYTHON ($("$PINNED_PYTHON" --version 2>&1))"
        "$PINNED_PYTHON" - "$HOST_ARCH" <<'PYEOF'
import ctypes, http.server, platform, select, sys, urllib.request, zipfile, zlib

host_arch = sys.argv[1]
if sys.version_info < (3, 8):
    raise SystemExit(f"Error: Python >= 3.8 required, found {sys.version.split()[0]}")
py_arch = platform.machine()
if host_arch and py_arch and py_arch != host_arch:
    raise SystemExit(f"Error: Python architecture {py_arch} does not match host {host_arch}")
print(f"Verified Python {sys.version.split()[0]} ({py_arch}) with required stdlib modules.")
PYEOF
    else
        echo "Warning: compatible python3 not found"
    fi

    echo ""
    echo "Dependencies installed successfully!"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
