#!/usr/bin/env python3
"""
Automatic subtitle generation for TinyDVD packages using faster-whisper.

Generates WebVTT (.vtt) subtitle tracks from a package's title audio and stores
them in the package (or unpacked directory) alongside metadata.json records,
without modifying existing video, audio, DVD subpictures, or line-21 captions.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import tinydvd_archive  # noqa: E402
import tinydvd_mp4  # noqa: E402

SUPPORTED_MODES = ("source", "english")
DEFAULT_MODE = "source"

SUPPORTED_MODELS = ("small", "medium", "large-v2", "large-v3")
DEFAULT_MODEL = "medium"

TITLE_VIDEO_RE = re.compile(r"^(VTS_\d{2})_VIDEO\.mp4$", re.IGNORECASE)
SUB_MEMBER_RE = re.compile(r"^(VTS_\d{2})_SUB_(auto_[a-z0-9_]+)\.vtt$", re.IGNORECASE)

LANGUAGE_NAMES = {
    "af": "Afrikaans",
    "am": "Amharic",
    "ar": "Arabic",
    "as": "Assamese",
    "az": "Azerbaijani",
    "ba": "Bashkir",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "bo": "Tibetan",
    "br": "Breton",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fo": "Faroese",
    "fr": "French",
    "gl": "Galician",
    "gu": "Gujarati",
    "ha": "Hausa",
    "haw": "Hawaiian",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "ht": "Haitian Creole",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "iw": "Hebrew",
    "ja": "Japanese",
    "jw": "Javanese",
    "ka": "Georgian",
    "kk": "Kazakh",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "la": "Latin",
    "lb": "Luxembourgish",
    "ln": "Lingala",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mg": "Malagasy",
    "mi": "Maori",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "my": "Myanmar",
    "ne": "Nepali",
    "nl": "Dutch",
    "nn": "Nynorsk",
    "no": "Norwegian",
    "oc": "Occitan",
    "pa": "Punjabi",
    "pl": "Polish",
    "ps": "Pashto",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sa": "Sanskrit",
    "sd": "Sindhi",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sn": "Shona",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "su": "Sundanese",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "tg": "Tajik",
    "th": "Thai",
    "tk": "Turkmen",
    "tl": "Tagalog",
    "tr": "Turkish",
    "tt": "Tatar",
    "uk": "Ukrainian",
    "und": "Unknown",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "yi": "Yiddish",
    "yo": "Yoruba",
    "yue": "Cantonese",
    "zh": "Chinese",
}


def sanitize_lang_code(code: str) -> str:
    clean = re.sub(r"[^a-z0-9]", "", (code or "").strip().lower())
    return clean[:12] or "und"


def language_display_name(code: str) -> str:
    clean = sanitize_lang_code(code)
    return LANGUAGE_NAMES.get(clean, clean.upper() if clean != "und" else "Unknown")


def config_dir() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/tinydvd")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "tinydvd")


def settings_path() -> str:
    return os.path.join(config_dir(), "settings.json")


def _load_settings() -> dict:
    try:
        with open(settings_path(), "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def load_preferences() -> dict:
    """Return remembered automatic subtitle preferences: {mode, model}."""
    raw = _load_settings()
    mode = raw.get("auto_subtitles_mode", DEFAULT_MODE)
    if mode not in SUPPORTED_MODES:
        mode = DEFAULT_MODE
    model = raw.get("auto_subtitles_model", DEFAULT_MODEL)
    if model not in SUPPORTED_MODELS:
        model = DEFAULT_MODEL
    return {"mode": mode, "model": model}


def save_preferences(mode: str | None = None, model: str | None = None) -> dict:
    """Persist automatic subtitle mode and model choices to settings.json."""
    cur = _load_settings()
    if mode in SUPPORTED_MODES:
        cur["auto_subtitles_mode"] = mode
    elif cur.get("auto_subtitles_mode") not in SUPPORTED_MODES:
        cur["auto_subtitles_mode"] = DEFAULT_MODE
    if model in SUPPORTED_MODELS:
        cur["auto_subtitles_model"] = model
    elif cur.get("auto_subtitles_model") not in SUPPORTED_MODELS:
        cur["auto_subtitles_model"] = DEFAULT_MODEL
    path = settings_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tinydvd_archive.write_file_atomically(
        path,
        json.dumps(cur, indent=2, ensure_ascii=False).encode("utf-8"),
    )
    return {
        "mode": cur["auto_subtitles_mode"],
        "model": cur["auto_subtitles_model"],
    }


def is_available() -> bool:
    """True when faster_whisper is importable in this Python environment."""
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except (ValueError, ImportError):
        return False


def installed_models_dir() -> str:
    """Where ./install --with-subtitles places the pre-downloaded model."""
    return os.path.join(os.path.dirname(SCRIPTS_DIR), "whisper-models")


def user_models_dir() -> str:
    """Per-user cache for models downloaded on demand."""
    return os.path.join(config_dir(), "whisper-models")


def _has_cached_model(cache_dir: str, model_name: str) -> bool:
    if not cache_dir or not os.path.isdir(cache_dir):
        return False
    needle = f"faster-whisper-{model_name}".lower()
    try:
        for entry in os.scandir(cache_dir):
            if not entry.is_dir():
                continue
            if needle in entry.name.lower():
                snap = os.path.join(entry.path, "snapshots")
                if os.path.isdir(snap):
                    for sdir in os.scandir(snap):
                        if os.path.isfile(os.path.join(sdir.path, "model.bin")):
                            return True
                if os.path.isfile(os.path.join(entry.path, "model.bin")):
                    return True
    except OSError:
        pass
    return False


def resolve_model_load_args(model_name: str) -> tuple[str, dict]:
    """
    Pick the cache directory and keyword arguments for WhisperModel:
    prefer TINYDVD_WHISPER_DIR, then the user cache, then the read-only
    installed cache, otherwise download into the user cache.
    """
    env_dir = os.environ.get("TINYDVD_WHISPER_DIR", "").strip()
    if env_dir:
        os.makedirs(env_dir, exist_ok=True)
        return model_name, {"download_root": env_dir}

    user_dir = user_models_dir()
    if _has_cached_model(user_dir, model_name):
        return model_name, {"download_root": user_dir, "local_files_only": True}

    inst_dir = installed_models_dir()
    if _has_cached_model(inst_dir, model_name):
        return model_name, {"download_root": inst_dir, "local_files_only": True}

    os.makedirs(user_dir, exist_ok=True)
    return model_name, {"download_root": user_dir}


def download_model(model_name: str = DEFAULT_MODEL, target_dir: str | None = None) -> None:
    """Download a faster-whisper model into target_dir (used by ./install)."""
    if model_name not in SUPPORTED_MODELS:
        raise ValueError(f"Unsupported model '{model_name}' (choose from {', '.join(SUPPORTED_MODELS)})")
    if not is_available():
        raise RuntimeError("faster-whisper is not installed in this Python environment.")
    from faster_whisper import WhisperModel

    dest = target_dir or installed_models_dir()
    os.makedirs(dest, exist_ok=True)
    WhisperModel(model_name, device="cpu", compute_type="int8", download_root=dest)


def format_vtt_timestamp(seconds: float) -> str:
    """Format seconds as a WebVTT timestamp HH:MM:SS.mmm."""
    total_ms = max(0, round(float(seconds) * 1000.0))
    ms = total_ms % 1000
    total_sec = total_ms // 1000
    s = total_sec % 60
    total_min = total_sec // 60
    m = total_min % 60
    h = total_min // 60
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def segments_to_vtt(segments) -> bytes:
    """Convert (start, end, text) items or faster-whisper segments to UTF-8 WebVTT."""
    lines = ["WEBVTT", ""]
    for seg in segments:
        if hasattr(seg, "start") and hasattr(seg, "end") and hasattr(seg, "text"):
            start, end, text = float(seg.start), float(seg.end), str(seg.text or "")
        else:
            start, end, text = float(seg[0]), float(seg[1]), str(seg[2] or "")
        cleaned = "\n".join(ln.strip() for ln in text.strip().replace("\r\n", "\n").splitlines() if ln.strip())
        if not cleaned:
            continue
        cleaned = cleaned.replace("-->", "--\u200b>")
        if end < start:
            end = start + 0.1
        lines.append(f"{format_vtt_timestamp(start)} --> {format_vtt_timestamp(end)}")
        lines.append(cleaned)
        lines.append("")
    return ("\n".join(lines)).encode("utf-8")


def title_video_bases(package: str) -> list[str]:
    """Sorted title bases (VTS_01, ...) in package that have video and audio; skips menus."""
    members = tinydvd_archive.list_members(package)
    lower_names = {name.lower() for name in members}
    bases: list[str] = []
    for name in members:
        m = TITLE_VIDEO_RE.match(name)
        if not m:
            continue
        base = m.group(1).upper()
        if f"{base}_audio_1.mp4".lower() in lower_names:
            bases.append(base)
    return sorted(set(bases))


def _find_member_ci(members: dict[str, int], target: str) -> str:
    tlow = target.lower()
    for name in members:
        if name.lower() == tlow:
            return name
    return ""


def _pick_audio_member(members: dict[str, int], base: str, audio_track: int) -> str:
    preferred = _find_member_ci(members, f"{base}_AUDIO_{audio_track}.mp4")
    if preferred:
        return preferred
    return _find_member_ci(members, f"{base}_AUDIO_1.mp4")


def _estimate_duration_sec(package: str, audio_member: str) -> float:
    loc = tinydvd_archive.locate_member(package, audio_member)
    if not loc or loc.kind == "zip":
        return 0.0
    try:
        info = tinydvd_mp4.read_mp4(loc.path, loc.offset, loc.size)
        return float(sum(frag[2] for frag in info.get("fragments") or ()))
    except (OSError, ValueError):
        return 0.0


def _extract_audio_wav(
    package: str,
    audio_member: str,
    wav_path: str,
    cancel_check: Callable[[], bool] | None = None,
) -> float:
    """Decode package's MP4 audio member to 16 kHz mono PCM WAV and return duration in seconds."""
    loc = tinydvd_archive.locate_member(package, audio_member)
    if not loc:
        raise RuntimeError(f"Audio track {audio_member} not found in {package}")

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required to extract audio for subtitling.")

    ff_input = loc.ffmpeg_input()
    if ff_input:
        cmd = [
            ffmpeg_bin, "-y", "-nostdin", "-loglevel", "error",
            "-i", ff_input, "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path,
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while proc.poll() is None:
            if cancel_check and cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError("Subtitle generation cancelled.")
            time.sleep(0.1)
        _, stderr = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed on {audio_member}: {(stderr or b'').decode('utf-8', 'replace').strip()}")
    else:
        cmd = [
            ffmpeg_bin, "-y", "-nostdin", "-loglevel", "error",
            "-i", "pipe:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav_path,
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            assert proc.stdin is not None
            loc.copy_to(proc.stdin)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        _, stderr = proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed on {audio_member}: {(stderr or b'').decode('utf-8', 'replace').strip()}")

    try:
        data_bytes = max(0, os.path.getsize(wav_path) - 44)
    except OSError:
        data_bytes = 0
    return float(data_bytes) / 32000.0


def generate_subtitles(
    package: str,
    mode: str = DEFAULT_MODE,
    model_name: str = DEFAULT_MODEL,
    audio_track: int = 1,
    replace_id: str = "",
    progress_cb: Callable[[int, str], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    transcribe_fn: Callable[[str, str, str], tuple] | None = None,
    save_prefs: bool = True,
) -> dict:
    """
    Generate automatic WebVTT subtitles for every title VTS in package and
    store them (plus updated metadata.json) back into package.

    mode: "source" (transcribe in detected source language) or "english"
          (translate to English).
    transcribe_fn: optional test hook (wav_path, task, vts_base) -> (segments, detected_lang).
    """
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Invalid subtitle mode '{mode}' (expected one of {', '.join(SUPPORTED_MODES)})")
    if model_name not in SUPPORTED_MODELS:
        raise ValueError(f"Unsupported Whisper model '{model_name}' (expected one of {', '.join(SUPPORTED_MODELS)})")

    def emit_progress(pct: int, msg: str) -> None:
        if progress_cb:
            progress_cb(max(0, min(99, int(pct))), msg)

    def emit_log(msg: str) -> None:
        if log_cb:
            log_cb(msg)

    def check_cancelled() -> None:
        if cancel_check and cancel_check():
            raise RuntimeError("Subtitle generation cancelled.")

    bases = title_video_bases(package)
    if not bases:
        raise RuntimeError("No title videos with audio found in this TinyDVD.")

    members = tinydvd_archive.list_members(package)
    audio_picks = {base: _pick_audio_member(members, base, audio_track) for base in bases}
    est_durations = {base: _estimate_duration_sec(package, audio_picks[base]) for base in bases}
    known_total = sum(est_durations.values())

    if transcribe_fn is None:
        if not is_available():
            raise RuntimeError(
                "Automatic subtitling requires faster-whisper. "
                "Reinstall with './install --with-subtitles' to add it."
            )
        emit_progress(2, f"Loading Whisper {model_name} model...")
        emit_log(f"[subtitles] Loading Whisper model '{model_name}'...")
        from faster_whisper import WhisperModel

        m_arg, m_kwargs = resolve_model_load_args(model_name)
        model = WhisperModel(m_arg, device="cpu", compute_type="int8", **m_kwargs)

        def transcribe_fn(wav_path: str, task: str, _base: str):
            seg_iter, info = model.transcribe(wav_path, task=task, vad_filter=True)
            detected = getattr(info, "language", "") or ""
            return ((float(s.start), float(s.end), str(s.text or "")) for s in seg_iter), detected

    task = "translate" if mode == "english" else "transcribe"
    vts_cues: dict[str, bytes] = {}
    detected_langs: list[tuple[float, str]] = []

    check_cancelled()

    with tempfile.TemporaryDirectory(prefix=".tdvd_sub_") as tmpdir:
        completed_dur = 0.0
        for idx, base in enumerate(bases):
            check_cancelled()
            audio_member = audio_picks[base]
            emit_log(f"[subtitles] Extracting audio from {audio_member}...")
            base_weight = (est_durations[base] / known_total) if known_total > 0 else (1.0 / len(bases))
            base_start_pct = 5 + int(85 * (completed_dur / known_total)) if known_total > 0 else (5 + int(85 * idx / len(bases)))
            emit_progress(base_start_pct, f"Extracting {base} audio...")

            wav_path = os.path.join(tmpdir, f"{base}.wav")
            wav_dur = _extract_audio_wav(package, audio_member, wav_path, cancel_check=cancel_check)
            effective_dur = wav_dur if wav_dur > 0 else (est_durations[base] or 1.0)

            emit_log(f"[subtitles] Transcribing {base} ({task}, model={model_name})...")
            emit_progress(base_start_pct, f"Generating subtitles for {base}...")
            seg_iter, det_lang = transcribe_fn(wav_path, task, base)

            collected: list[tuple[float, float, str]] = []
            last_pct = base_start_pct
            last_emit = time.monotonic()
            for seg in seg_iter:
                check_cancelled()
                if hasattr(seg, "start"):
                    st, en, txt = float(seg.start), float(seg.end), str(seg.text or "")
                else:
                    st, en, txt = float(seg[0]), float(seg[1]), str(seg[2] or "")
                collected.append((st, en, txt))

                frac = min(1.0, max(0.0, en / effective_dur)) if effective_dur > 0 else 0.0
                if known_total > 0:
                    overall_frac = (completed_dur + frac * est_durations[base]) / known_total
                else:
                    overall_frac = (idx + frac) / len(bases)
                pct = min(90, max(base_start_pct, 5 + int(85 * overall_frac)))
                now = time.monotonic()
                if pct > last_pct and (pct - last_pct >= 2 or now - last_emit >= 0.4):
                    last_pct = pct
                    last_emit = now
                    emit_progress(pct, f"Generating subtitles ({base}: {pct}%)...")

            vts_cues[base] = segments_to_vtt(collected)
            emit_log(f"[subtitles] {base}: {len(collected)} subtitle cues (detected: {det_lang or 'unknown'})")
            if det_lang:
                detected_langs.append((effective_dur, sanitize_lang_code(det_lang)))

            try:
                os.unlink(wav_path)
            except OSError:
                pass
            completed_dur += est_durations[base] if known_total > 0 else 0.0

    check_cancelled()

    source_lang = ""
    if detected_langs:
        detected_langs.sort(key=lambda item: item[0], reverse=True)
        source_lang = detected_langs[0][1]

    out_lang = "en" if mode == "english" else (source_lang or "und")
    track_id = f"auto_{out_lang}"

    emit_progress(92, "Writing subtitles to package...")
    existing_meta = tinydvd_archive.read_metadata(package)
    prev_list = existing_meta.get("auto_subtitles")
    if not isinstance(prev_list, list):
        prev_list = []

    replace_ids = {track_id}
    if replace_id:
        replace_ids.add(replace_id)

    removals: set[str] = set()
    kept_records: list[dict] = []
    insert_at: int | None = None

    for item in prev_list:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        if item_id in replace_ids:
            if insert_at is None:
                insert_at = len(kept_records)
            files_map = item.get("files")
            if isinstance(files_map, dict):
                for fname in files_map.values():
                    if isinstance(fname, str) and fname:
                        removals.add(fname)
        else:
            kept_records.append(item)

    # Also catch any leftover VTTs for replaced track IDs that aren't in metadata
    for mname in members:
        m = SUB_MEMBER_RE.match(mname)
        if m and m.group(2).lower() in {rid.lower() for rid in replace_ids}:
            removals.add(mname)

    files_map = {base: f"{base}_SUB_{track_id}.vtt" for base in bases}
    new_members: dict[str, bytes] = {
        files_map[base]: vts_cues[base] for base in bases
    }
    removals.difference_update(new_members.keys())

    src_code = source_lang or out_lang
    record = {
        "id": track_id,
        "language": out_lang,
        "language_name": language_display_name(out_lang),
        "source_language": src_code,
        "source_language_name": language_display_name(src_code),
        "mode": mode,
        "task": task,
        "model": model_name,
        "audio_track": int(audio_track),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": files_map,
    }

    if insert_at is None:
        kept_records.append(record)
    else:
        kept_records.insert(insert_at, record)

    updated_meta = dict(existing_meta)
    updated_meta["auto_subtitles"] = kept_records
    meta_bytes = json.dumps(updated_meta, indent=2, ensure_ascii=False).encode("utf-8")
    new_members[tinydvd_archive.METADATA_NAME] = meta_bytes

    emit_log(f"[subtitles] Saving {track_id} ({record['language_name']}) to {package}...")
    tinydvd_archive.write_members(package, new_members, removals=removals)
    if os.path.isfile(package):
        sidecar = tinydvd_archive.sidecar_metadata_path(package)
        if os.path.isfile(sidecar):
            tinydvd_archive.write_file_atomically(sidecar, meta_bytes)

    if save_prefs:
        save_preferences(mode=mode, model=model_name)

    emit_progress(99, f"Added {record['language_name']} automatic subtitles")
    return record


def _exit_on_sigterm(signum, _frame):
    raise SystemExit(128 + signum)


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGTERM, _exit_on_sigterm)
    parser = argparse.ArgumentParser(
        prog="tinydvd-subtitles",
        description="Generate automatic WebVTT subtitles inside a .tdvd archive or TinyDVD directory using faster-whisper.",
    )
    parser.add_argument("target", nargs="?", help="A .tdvd archive or TinyDVD directory")
    parser.add_argument("--mode", choices=SUPPORTED_MODES, default=DEFAULT_MODE,
                        help="Transcribe in detected source language ('source') or translate to English ('english')")
    parser.add_argument("--model", choices=SUPPORTED_MODELS, default=DEFAULT_MODEL,
                        help=f"Whisper model size (default: {DEFAULT_MODEL})")
    parser.add_argument("--audio-track", type=int, default=1,
                        help="1-based DVD audio track number to transcribe (default: 1)")
    parser.add_argument("--replace-id", default="",
                        help="Existing automatic subtitle track ID to replace (e.g. auto_en)")
    parser.add_argument("--download-model", metavar="NAME", default="",
                        help="Pre-download a Whisper model and exit (for installer setup)")
    parser.add_argument("--model-dir", default="",
                        help="Target cache directory for --download-model")

    args = parser.parse_args(argv)

    if args.download_model:
        download_model(args.download_model, args.model_dir or None)
        print(f"Downloaded Whisper model '{args.download_model}'", flush=True)
        return 0

    if not args.target:
        parser.error("target is required unless --download-model is passed")

    def on_progress(pct: int, msg: str) -> None:
        print(f"[progress] {pct}% | {msg}", flush=True)

    def on_log(msg: str) -> None:
        print(msg, flush=True)

    try:
        record = generate_subtitles(
            args.target,
            mode=args.mode,
            model_name=args.model,
            audio_track=args.audio_track,
            replace_id=args.replace_id,
            progress_cb=on_progress,
            log_cb=on_log,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        return 1

    print(
        f"[subtitles] Complete: {record['id']} ({record['language_name']}, model={record['model']})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
