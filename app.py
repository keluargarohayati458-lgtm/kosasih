from collections import deque
import json
from pathlib import Path
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import wave

import streamlit as st

APP_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = APP_DIR / "uploads"
PREP_DIR = UPLOAD_DIR / "prepared"
UPLOAD_DIR.mkdir(exist_ok=True)
PREP_DIR.mkdir(exist_ok=True)

VIDEO_EXTENSIONS = ["mp4", "flv", "mov", "mkv", "webm"]
DEFAULT_RTMP_URL = "rtmp://a.rtmp.youtube.com/live2"
PINGPONG_MAX_SECONDS = 60
PINGPONG_CHUNK_FRAMES = 90

CAPTION_STYLE_HIGHLIGHT = "Highlight Kata Aktif (TikTok/Reels)"
CAPTION_STYLE_RAINBOW = "Warna-Warni Per Kata (Rainbow Pop)"
CAPTION_STYLE_KARAOKE = "Karaoke Fill (Mengisi Warna Halus)"
CAPTION_STYLE_SOLID = "Warna Tunggal (Klasik Berwarna)"

RAINBOW_PALETTE = ["#FFE600", "#00F5D4", "#FF4D8D", "#7CFF00", "#FF9E00", "#B388FF"]

CAPTION_LANGUAGES = {
    "Otomatis (Auto Detect)": None,
    "Indonesia (id)": "id",
    "English (en)": "en",
    "Melayu (ms)": "ms",
    "Jepang (ja)": "ja",
    "Korea (ko)": "ko",
    "Arab (ar)": "ar",
}

CAPTION_MODELS = {
    "tiny (Paling Cepat & Hemat RAM)": "tiny",
    "base (Seimbang - Disarankan)": "base",
    "small (Lebih Akurat, Lebih Berat)": "small",
}

_WHISPER_LOCK = threading.Lock()
_WHISPER_MODELS: dict[str, object] = {}


def safe_filename(name: str, fallback: str = "media.mp4") -> str:
    """Sanitize a filename so it is safe to store on disk."""
    base = Path(name).name
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._- ()"
    cleaned = "".join(c if c in allowed else "_" for c in base).strip()
    return cleaned or fallback


def clear_slot_files(pattern: str) -> None:
    """Remove previously saved files matching a slot pattern to save disk space."""
    for old_file in UPLOAD_DIR.glob(pattern):
        if old_file.is_file():
            try:
                old_file.unlink()
            except OSError:
                pass


def is_html_file(path: Path) -> bool:
    """Detect HTML error/login pages masquerading as downloaded media."""
    try:
        with open(path, "rb") as f:
            head = f.read(512).lstrip().lower()
        return head.startswith(b"<!doctype html") or head.startswith(b"<html")
    except OSError:
        return False


def save_uploaded_media(uploaded_file, prefix: str, slot: int, default_ext: str) -> str:
    """Save an uploaded video or audio file to a slot, replacing older files in that slot."""
    original = safe_filename(uploaded_file.name, f"{prefix}_{slot}{default_ext}")
    stem = Path(original).stem
    suffix = Path(original).suffix.lower() or default_ext
    clear_slot_files(f"{prefix}_{slot}_*")

    target = UPLOAD_DIR / f"{prefix}_{slot}_{stem}{suffix}"
    with open(target, "wb") as f:
        f.write(uploaded_file.getbuffer())
    return str(target)


def download_video_from_url(url: str, slot: int, filename_hint: str = "") -> str:
    """Download a video from a direct HTTP(S) URL or Google Drive share link."""
    url = url.strip()
    if not url:
        raise ValueError("Link video kosong.")

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Link harus diawali http:// atau https://")

    hint = filename_hint.strip()
    if not hint:
        hint = Path(urllib.parse.unquote(parsed.path)).name or f"video_{slot}.mp4"
    hint = safe_filename(hint, f"video_{slot}.mp4")
    if not Path(hint).suffix:
        hint += ".mp4"

    clear_slot_files(f"video_{slot}_*")

    if "drive.google.com" in parsed.netloc or "docs.google.com" in parsed.netloc:
        try:
            import gdown
        except ImportError as exc:
            raise RuntimeError("Library gdown belum terpasang. Pastikan gdown ada di requirements.txt.") from exc

        target = UPLOAD_DIR / f"video_{slot}_drive_{hint}"
        result = gdown.download(url=url, output=str(target), quiet=True, fuzzy=True)
        if not result or not target.exists() or target.stat().st_size == 0 or is_html_file(target):
            clear_slot_files(f"video_{slot}_*")
            raise RuntimeError("Google Drive gagal diunduh. Pastikan akses disetel 'Anyone with the link'.")
        return str(target)

    target = UPLOAD_DIR / f"video_{slot}_link_{hint}"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)

    if not target.exists() or target.stat().st_size == 0 or is_html_file(target):
        clear_slot_files(f"video_{slot}_*")
        raise RuntimeError("Link tidak menghasilkan file video yang valid.")
    return str(target)


def make_concat_playlist(paths: list[str], playlist_name: str, repeat_count: int = 1) -> str:
    """Create an FFmpeg concat demuxer playlist file."""
    playlist = UPLOAD_DIR / playlist_name
    repeats = max(1, int(repeat_count))
    with open(playlist, "w", encoding="utf-8") as f:
        for _ in range(repeats):
            for path in paths:
                escaped = Path(path).resolve().as_posix().replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
    return str(playlist)


def probe_media_info(path: str) -> dict:
    """Inspect duration, stream presence, and frame count using ffprobe."""
    info = {"duration": 0.0, "has_video": False, "has_audio": False, "nb_frames": 0}
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,nb_frames",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return info
        data = json.loads(res.stdout)
        dur = float(data.get("format", {}).get("duration") or 0.0)
        streams = data.get("streams", [])
        info["duration"] = max(0.0, dur)
        info["has_video"] = any(s.get("codec_type") == "video" for s in streams)
        info["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
        for s in streams:
            if s.get("codec_type") == "video" and s.get("nb_frames"):
                try:
                    info["nb_frames"] = int(s["nb_frames"])
                except ValueError:
                    pass
                break
    except Exception:
        pass
    return info


def count_video_frames(path: str) -> int:
    """Count exact video frames in a file via ffprobe."""
    info = probe_media_info(path)
    if info["nb_frames"] > 0:
        return info["nb_frames"]
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-count_frames",
                "-select_streams", "v:0",
                "-show_entries", "stream=nb_read_frames",
                "-of", "csv=p=0",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.strip())
    except Exception:
        pass
    return 0


def get_video_dimensions(is_shorts: bool, resolution: str) -> tuple[int, int, str, str]:
    """Return target (width, height, bitrate, bufsize) for encoding."""
    if is_shorts:
        return 720, 1280, "3000k", "4500k"
    if resolution == "1080p":
        return 1920, 1080, "4000k", "6000k"
    return 1280, 720, "2800k", "4200k"


def get_video_filter(is_shorts: bool, resolution: str, fps: int) -> str:
    """Build FFmpeg scale/pad/fps video filter for uniform CFR frames."""
    w, h, _, _ = get_video_dimensions(is_shorts, resolution)
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p"
    )


def hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """Convert #RRGGBB hex color to ASS &HAABBGGRR format (alpha 0=opaque, 255=transparent)."""
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        cleaned = "FFFFFF"
    r, g, b = cleaned[0:2], cleaned[2:4], cleaned[4:6]
    return f"&H{alpha:02X}{b.upper()}{g.upper()}{r.upper()}"


def format_ass_time(seconds: float) -> str:
    """Format seconds into ASS H:MM:SS.cc timestamp."""
    total_cs = max(0, int(round(seconds * 100)))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    """Escape characters that carry special meaning inside ASS override blocks."""
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def escape_ffmpeg_filter_path(path: str) -> str:
    """Escape a filesystem path for safe embedding inside an FFmpeg filter argument."""
    return Path(path).resolve().as_posix().replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def build_caption_vf_segment(ass_path: str, fps: int, loop_duration: float = 0.0) -> str:
    """Build FFmpeg video filter segment that renders looping or linear ASS subtitles."""
    escaped = escape_ffmpeg_filter_path(ass_path)
    if loop_duration > 0.2:
        return (
            f"setpts='mod(N/{fps},{loop_duration:.6f})/TB',"
            f"ass='{escaped}',"
            f"setpts='N/{fps}/TB',format=yuv420p"
        )
    return f"ass='{escaped}',format=yuv420p"


def extract_audio_for_transcription(media_paths: list[str], output_wav: str) -> float:
    """Extract a combined 16kHz mono WAV from one or more media files; return duration in seconds."""
    if not media_paths:
        return 0.0

    infos = [probe_media_info(p) for p in media_paths]
    if not any(info["has_audio"] for info in infos):
        return 0.0

    if len(media_paths) == 1:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", media_paths[0],
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            output_wav,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not Path(output_wav).exists():
            return 0.0
        return probe_media_info(output_wav)["duration"]

    part_wavs: list[Path] = []
    out_dir = Path(output_wav).parent
    for idx, (path, info) in enumerate(zip(media_paths, infos)):
        part_path = out_dir / f"_cap_part_{idx}.wav"
        if info["has_audio"]:
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-i", path,
                "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                str(part_path),
            ]
        else:
            dur = max(0.5, info["duration"] or 5.0)
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=16000:d={dur:.3f}",
                "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
                str(part_path),
            ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode == 0 and part_path.exists():
            part_wavs.append(part_path)

    if not part_wavs:
        return 0.0

    concat_list = out_dir / "_cap_wav_concat.txt"
    with open(concat_list, "w", encoding="utf-8") as f:
        for p in part_wavs:
            escaped = p.resolve().as_posix().replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")

    cat_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-f", "concat", "-safe", "0", "-i", str(concat_list),
        "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        output_wav,
    ]
    res = subprocess.run(cat_cmd, capture_output=True, text=True, timeout=180)
    for p in part_wavs:
        p.unlink(missing_ok=True)
    concat_list.unlink(missing_ok=True)
    if res.returncode != 0 or not Path(output_wav).exists():
        return 0.0
    return probe_media_info(output_wav)["duration"]


def get_whisper_model(model_size: str):
    """Thread-safe cached loader for faster-whisper CPU model."""
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "Library faster-whisper belum terpasang. Pastikan faster-whisper ada di requirements.txt."
        ) from exc

    with _WHISPER_LOCK:
        if model_size not in _WHISPER_MODELS:
            _WHISPER_MODELS[model_size] = WhisperModel(model_size, device="cpu", compute_type="int8")
        return _WHISPER_MODELS[model_size]


def load_wav_as_float32_mono_16k(wav_path: str):
    """Read a 16kHz mono 16-bit PCM WAV into a normalized float32 numpy array, bypassing PyAV."""
    import numpy as np

    with wave.open(wav_path, "rb") as wf:
        n_channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sample_width != 2 or sample_rate != 16000:
        raise RuntimeError(
            f"Format WAV tidak sesuai untuk Whisper (rate={sample_rate}, width={sample_width})."
        )
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if n_channels > 1:
        pcm = pcm.reshape(-1, n_channels).mean(axis=1)
    return pcm


def transcribe_audio_words(
    wav_path: str,
    model_size: str = "base",
    language: str | None = None,
) -> tuple[list[dict], str]:
    """Transcribe a WAV file and return word-level timestamps plus detected language."""
    audio_array = load_wav_as_float32_mono_16k(wav_path)
    if audio_array.size == 0:
        return [], (language or "auto")

    model = get_whisper_model(model_size)

    def _collect(use_vad: bool) -> tuple[list[dict], str]:
        segments, info = model.transcribe(
            audio_array,
            language=language,
            word_timestamps=True,
            vad_filter=use_vad,
        )
        words_out: list[dict] = []
        for seg in segments:
            seg_words = getattr(seg, "words", None) or []
            if seg_words:
                for w in seg_words:
                    txt = (w.word or "").strip()
                    if not txt:
                        continue
                    start_t = max(0.0, float(w.start))
                    end_t = max(start_t + 0.08, float(w.end))
                    words_out.append({"word": txt, "start": start_t, "end": end_t})
            else:
                tokens = (seg.text or "").strip().split()
                if tokens:
                    seg_start = max(0.0, float(seg.start))
                    seg_end = max(seg_start + 0.12 * len(tokens), float(seg.end))
                    step = (seg_end - seg_start) / len(tokens)
                    for idx, tok in enumerate(tokens):
                        words_out.append({
                            "word": tok,
                            "start": seg_start + idx * step,
                            "end": seg_start + (idx + 1) * step,
                        })
        lang = getattr(info, "language", "") or (language or "auto")
        return words_out, lang

    words, detected_lang = _collect(use_vad=True)
    if not words:
        words, detected_lang = _collect(use_vad=False)
    return words, detected_lang


def group_words_into_chunks(
    words: list[dict],
    max_words: int = 4,
    max_chars: int = 28,
    max_gap: float = 0.65,
) -> list[list[dict]]:
    """Group word timestamps into short punchy phrases suitable for on-screen captions."""
    chunks: list[list[dict]] = []
    current: list[dict] = []
    char_len = 0

    for word_item in words:
        w_text = word_item["word"]
        if current:
            prev = current[-1]
            gap = word_item["start"] - prev["end"]
            ends_sentence = prev["word"].endswith((".", "!", "?"))
            if (
                len(current) >= max_words
                or char_len + 1 + len(w_text) > max_chars
                or gap > max_gap
                or ends_sentence
            ):
                chunks.append(current)
                current = []
                char_len = 0
        current.append(word_item)
        char_len += len(w_text) + (1 if len(current) > 1 else 0)

    if current:
        chunks.append(current)
    return chunks


def build_ass_subtitles(
    words: list[dict],
    output_ass: str,
    play_res_x: int,
    play_res_y: int,
    caption_cfg: dict,
) -> str:
    """Generate a styled ASS subtitle file with colored word-by-word or karaoke highlights."""
    style_name = caption_cfg.get("style", CAPTION_STYLE_HIGHLIGHT)
    font_size = int(caption_cfg.get("font_size", 54))
    primary_hex = caption_cfg.get("primary_color", "#FFFFFF")
    highlight_hex = caption_cfg.get("highlight_color", "#FFE600")
    outline_hex = caption_cfg.get("outline_color", "#000000")
    bg_box = bool(caption_cfg.get("bg_box", False))
    position = caption_cfg.get("position", "Bawah")
    words_per_line = int(caption_cfg.get("words_per_line", 4))
    uppercase = bool(caption_cfg.get("uppercase", True))
    is_shorts = bool(caption_cfg.get("is_shorts", False))

    primary_ass = hex_to_ass_color(primary_hex, 0)
    highlight_ass = hex_to_ass_color(highlight_hex, 0)
    outline_ass = hex_to_ass_color(outline_hex, 0)
    back_ass = hex_to_ass_color("#000000", 110 if bg_box else 160)

    alignment = 2 if position == "Bawah" else (5 if position == "Tengah" else 8)
    if position == "Bawah":
        margin_v = int(play_res_y * (0.14 if is_shorts else 0.07))
    elif position == "Atas":
        margin_v = int(play_res_y * 0.08)
    else:
        margin_v = 0
    margin_lr = int(play_res_x * 0.06)

    border_style = 3 if bg_box else 1
    outline_px = max(2, round(font_size * 0.07))
    shadow_px = 0 if bg_box else max(1, round(font_size * 0.04))

    style_primary = highlight_ass if style_name == CAPTION_STYLE_KARAOKE else primary_ass
    style_secondary = primary_ass if style_name == CAPTION_STYLE_KARAOKE else highlight_ass

    # Build deduplicated vivid rainbow palette starting with the user's highlight color.
    palette_hexes = [highlight_hex] + [c for c in RAINBOW_PALETTE if c.upper() != highlight_hex.upper()]
    palette_ass = [hex_to_ass_color(c, 0) for c in palette_hexes]

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {play_res_x}\n"
        f"PlayResY: {play_res_y}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,Arial,{font_size},{style_primary},{style_secondary},{outline_ass},{back_ass},"
        f"-1,0,0,0,100,100,0,0,{border_style},{outline_px},{shadow_px},{alignment},"
        f"{margin_lr},{margin_lr},{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    chunks = group_words_into_chunks(words, max_words=words_per_line)
    events: list[str] = []
    word_counter = 0

    for chunk in chunks:
        chunk_tokens = []
        for w in chunk:
            tok = escape_ass_text(w["word"])
            if uppercase:
                tok = tok.upper()
            if tok:
                chunk_tokens.append({"text": tok, "start": w["start"], "end": w["end"]})
        if not chunk_tokens:
            continue

        if style_name == CAPTION_STYLE_SOLID:
            t0 = format_ass_time(chunk_tokens[0]["start"])
            t1 = format_ass_time(max(chunk_tokens[-1]["end"], chunk_tokens[0]["start"] + 0.15))
            line = " ".join(t["text"] for t in chunk_tokens)
            events.append(f"Dialogue: 0,{t0},{t1},Default,,0,0,0,,{line}")

        elif style_name == CAPTION_STYLE_KARAOKE:
            t0 = format_ass_time(chunk_tokens[0]["start"])
            t1 = format_ass_time(max(chunk_tokens[-1]["end"], chunk_tokens[0]["start"] + 0.15))
            parts: list[str] = []
            prev_end = chunk_tokens[0]["start"]
            for idx, tok in enumerate(chunk_tokens):
                gap_cs = max(0, int(round((tok["start"] - prev_end) * 100)))
                if idx > 0:
                    parts.append(f"{{\\kf{gap_cs}}} " if gap_cs > 0 else " ")
                dur_cs = max(5, int(round((tok["end"] - tok["start"]) * 100)))
                parts.append(f"{{\\kf{dur_cs}}}{tok['text']}")
                prev_end = tok["end"]
            events.append(f"Dialogue: 0,{t0},{t1},Default,,0,0,0,,{''.join(parts)}")

        else:
            # Word-by-word active highlight or rainbow multi-color pop.
            last_ev_end = 0.0
            chunk_base_idx = word_counter
            for active_idx, active_tok in enumerate(chunk_tokens):
                ev_start = max(last_ev_end, active_tok["start"])
                if active_idx + 1 < len(chunk_tokens):
                    ev_end = max(ev_start + 0.04, chunk_tokens[active_idx + 1]["start"])
                else:
                    ev_end = max(ev_start + 0.12, active_tok["end"])
                last_ev_end = ev_end

                rendered_words: list[str] = []
                for j, tok in enumerate(chunk_tokens):
                    if style_name == CAPTION_STYLE_RAINBOW:
                        w_color = palette_ass[(chunk_base_idx + j) % len(palette_ass)]
                        if j == active_idx:
                            rendered_words.append(
                                f"{{\\c{w_color}\\fscx118\\fscy118\\bord{outline_px + 2}}}{tok['text']}"
                                f"{{\\fscx100\\fscy100\\bord{outline_px}}}"
                            )
                        else:
                            rendered_words.append(f"{{\\c{w_color}}}{tok['text']}")
                    else:
                        if j == active_idx:
                            rendered_words.append(
                                f"{{\\c{highlight_ass}\\fscx114\\fscy114}}{tok['text']}"
                                f"{{\\c{primary_ass}\\fscx100\\fscy100}}"
                            )
                        else:
                            rendered_words.append(tok["text"])

                events.append(
                    f"Dialogue: 0,{format_ass_time(ev_start)},{format_ass_time(ev_end)},Default,,0,0,0,,"
                    + " ".join(rendered_words)
                )

        word_counter += len(chunk_tokens)

    with open(output_ass, "w", encoding="utf-8") as f:
        f.write(header)
        if events:
            f.write("\n".join(events) + "\n")
    return output_ass


def generate_caption_ass_for_sources(
    source_paths: list[str],
    out_ass_path: str,
    is_shorts: bool,
    resolution: str,
    caption_cfg: dict,
    log_fn=None,
) -> tuple[str | None, float]:
    """Extract audio, transcribe with Whisper, and write colored ASS subtitles."""
    def _log(msg: str) -> None:
        if log_fn:
            log_fn(msg)

    wav_path = str(PREP_DIR / "transcribe_16k.wav")
    _log("Mengekstrak audio untuk Auto Caption...")
    audio_dur = extract_audio_for_transcription(source_paths, wav_path)
    if audio_dur <= 0.1:
        _log("Tidak ditemukan trek audio untuk ditranskrip; Auto Caption dilewati.")
        return None, 0.0

    model_size = caption_cfg.get("model_size", "base")
    language = caption_cfg.get("language")
    _log(f"Menjalankan Auto Caption (Whisper '{model_size}')...")
    words, detected_lang = transcribe_audio_words(wav_path, model_size=model_size, language=language)
    Path(wav_path).unlink(missing_ok=True)

    if not words:
        _log("Tidak ada ucapan terdeteksi pada audio; Auto Caption dilewati.")
        return None, audio_dur

    w, h, _, _ = get_video_dimensions(is_shorts, resolution)
    cfg_with_orient = dict(caption_cfg)
    cfg_with_orient["is_shorts"] = is_shorts
    build_ass_subtitles(words, out_ass_path, w, h, cfg_with_orient)
    _log(f"Auto Caption siap: {len(words)} kata (bahasa terdeteksi: {detected_lang}).")
    return out_ass_path, audio_dur


def build_seamless_video_prep_command(
    video_paths: list[str],
    output_mp4: str,
    is_shorts: bool,
    resolution: str,
    fps: int,
    fade_seconds: float,
    loop_seam: bool,
    include_audio: bool,
) -> list[str]:
    """Normalize and optionally crossfade videos into a zero-jitter, B-frame-free MP4."""
    _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
    vf_base = get_video_filter(is_shorts, resolution, fps)
    infos = [probe_media_info(p) for p in video_paths]
    durations = [info["duration"] for info in infos]
    all_known = all(d > 0.2 for d in durations)

    effective_fade = max(0.0, float(fade_seconds))
    if not all_known:
        effective_fade = 0.0
    elif len(video_paths) == 1:
        effective_fade = min(effective_fade, round(durations[0] / 3.2, 2)) if loop_seam and durations[0] >= 1.5 else 0.0
    else:
        min_dur = min(durations)
        effective_fade = min(effective_fade, round(min_dur / 3.2, 2)) if min_dur >= 1.5 else 0.0

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    for p in video_paths:
        cmd += ["-i", p]

    use_loop_seam = bool(loop_seam and effective_fade > 0.05 and all_known and sum(durations) > effective_fade * 2.8)
    if use_loop_seam:
        cmd += ["-t", f"{effective_fade:.3f}", "-i", video_paths[0]]

    filter_parts: list[str] = []
    v_labels: list[str] = []
    a_labels: list[str] = []

    for idx, info in enumerate(infos):
        v_lbl = f"v{idx}"
        trim_expr = f"trim=start={effective_fade:.3f}," if (idx == 0 and use_loop_seam) else ""
        filter_parts.append(f"[{idx}:v]{vf_base},{trim_expr}setpts=PTS-STARTPTS,fps={fps}[{v_lbl}]")
        v_labels.append(f"[{v_lbl}]")

        if include_audio:
            a_lbl = f"a{idx}"
            atrim_expr = f"atrim=start={effective_fade:.3f}," if (idx == 0 and use_loop_seam) else ""
            if info["has_audio"]:
                filter_parts.append(
                    f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,{atrim_expr}asetpts=PTS-STARTPTS[{a_lbl}]"
                )
            else:
                dur = max(0.5, (info["duration"] or 5.0) - (effective_fade if (idx == 0 and use_loop_seam) else 0.0))
                filter_parts.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={dur:.3f},asetpts=PTS-STARTPTS[{a_lbl}]"
                )
            a_labels.append(f"[{a_lbl}]")

    eff_durations = [
        (durations[i] - effective_fade if (i == 0 and use_loop_seam) else durations[i])
        for i in range(len(video_paths))
    ]

    if len(video_paths) == 1:
        curr_v = "v0"
        curr_a = "a0" if include_audio else ""
        acc_dur = eff_durations[0]
    elif effective_fade > 0.05:
        curr_v = "v0"
        curr_a = "a0" if include_audio else ""
        acc_dur = eff_durations[0]
        for idx in range(1, len(video_paths)):
            offset = max(0.05, acc_dur - effective_fade)
            next_v = f"vx{idx}"
            filter_parts.append(
                f"[{curr_v}][v{idx}]xfade=transition=fade:duration={effective_fade:.3f}:offset={offset:.3f},fps={fps}[{next_v}]"
            )
            curr_v = next_v
            if include_audio:
                next_a = f"ax{idx}"
                filter_parts.append(f"[{curr_a}][a{idx}]acrossfade=d={effective_fade:.3f}[{next_a}]")
                curr_a = next_a
            acc_dur = offset + eff_durations[idx]
    else:
        if include_audio:
            interleaved = "".join(f"{v_labels[i]}{a_labels[i]}" for i in range(len(video_paths)))
            filter_parts.append(f"{interleaved}concat=n={len(video_paths)}:v=1:a=1[vc_raw][ac]")
            filter_parts.append(f"[vc_raw]fps={fps}[vc]")
            curr_v, curr_a = "vc", "ac"
        else:
            joined = "".join(v_labels)
            filter_parts.append(f"{joined}concat=n={len(video_paths)}:v=1:a=0,fps={fps}[vc]")
            curr_v, curr_a = "vc", ""
        acc_dur = sum(eff_durations) if all_known else 0.0

    if use_loop_seam:
        head_idx = len(video_paths)
        filter_parts.append(f"[{head_idx}:v]{vf_base},setpts=PTS-STARTPTS,fps={fps}[vhead]")
        seam_offset = max(0.05, acc_dur - effective_fade)
        filter_parts.append(
            f"[{curr_v}][vhead]xfade=transition=fade:duration={effective_fade:.3f}:offset={seam_offset:.3f},fps={fps}[vout]"
        )
        out_v = "[vout]"
        final_dur = seam_offset + effective_fade
        if include_audio:
            if infos[0]["has_audio"]:
                filter_parts.append(
                    f"[{head_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[ahead]"
                )
            else:
                filter_parts.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={effective_fade:.3f},asetpts=PTS-STARTPTS[ahead]"
                )
            filter_parts.append(f"[{curr_a}][ahead]acrossfade=d={effective_fade:.3f}[a_pre]")
            # Trim audio slightly under final video duration so AAC priming frames never stretch the loop seam.
            if final_dur > 0.2:
                filter_parts.append(f"[a_pre]atrim=duration={max(0.1, final_dur - 0.045):.3f},asetpts=PTS-STARTPTS[aout]")
                out_a = "[aout]"
            else:
                out_a = "[a_pre]"
        else:
            out_a = ""
    else:
        out_v = f"[{curr_v}]"
        if include_audio and all_known and acc_dur > 0.2:
            filter_parts.append(f"[{curr_a}]atrim=duration={max(0.1, acc_dur - 0.045):.3f},asetpts=PTS-STARTPTS[aout]")
            out_a = "[aout]"
        else:
            out_a = f"[{curr_a}]" if include_audio else ""

    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", out_v,
    ]
    if include_audio and out_a:
        cmd += ["-map", out_a]
    else:
        cmd += ["-an"]

    cmd += [
        "-map_metadata", "-1",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-bf", "0",
        "-pix_fmt", "yuv420p",
        "-profile:v", "main",
        "-threads", "2",
        "-b:v", bitrate,
        "-maxrate", bitrate,
        "-bufsize", bufsize,
        "-g", str(fps * 2),
        "-keyint_min", str(fps * 2),
        "-sc_threshold", "0",
        "-video_track_timescale", str(fps * 1000),
    ]
    if include_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", output_mp4]
    return cmd


def build_seamless_audio_prep_command(
    audio_paths: list[str],
    output_m4a: str,
    fade_seconds: float,
    loop_seam: bool,
    fallback_duration: float = 0.0,
) -> list[str]:
    """Build an FFmpeg command that merges audio tracks into a seamless M4A (MP4 faststart) AAC stream."""
    infos = [probe_media_info(p) for p in audio_paths]
    audio_inputs = [p for p, info in zip(audio_paths, infos) if info["has_audio"]]

    if not audio_inputs:
        dur = max(1.0, fallback_duration or 5.0)
        return [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=48000:d={dur:.3f}",
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", "-f", "mp4", output_m4a,
        ]

    durations = [probe_media_info(p)["duration"] for p in audio_inputs]
    all_known = all(d > 0.2 for d in durations)

    effective_fade = max(0.0, float(fade_seconds))
    if not all_known:
        effective_fade = 0.0
    elif len(audio_inputs) == 1:
        effective_fade = min(effective_fade, round(durations[0] / 3.2, 2)) if loop_seam and durations[0] >= 1.5 else 0.0
    else:
        min_dur = min(durations)
        effective_fade = min(effective_fade, round(min_dur / 3.2, 2)) if min_dur >= 1.5 else 0.0

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    for p in audio_inputs:
        cmd += ["-i", p]

    use_loop_seam = bool(loop_seam and effective_fade > 0.05 and all_known and sum(durations) > effective_fade * 2.8)
    if use_loop_seam:
        cmd += ["-t", f"{effective_fade:.3f}", "-i", audio_inputs[0]]

    filter_parts: list[str] = []
    for idx in range(len(audio_inputs)):
        atrim_expr = f"atrim=start={effective_fade:.3f}," if (idx == 0 and use_loop_seam) else ""
        filter_parts.append(
            f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,{atrim_expr}asetpts=PTS-STARTPTS[a{idx}]"
        )

    if len(audio_inputs) == 1:
        curr_a = "a0"
    elif effective_fade > 0.05:
        curr_a = "a0"
        for idx in range(1, len(audio_inputs)):
            next_a = f"ax{idx}"
            filter_parts.append(f"[{curr_a}][a{idx}]acrossfade=d={effective_fade:.3f}[{next_a}]")
            curr_a = next_a
    else:
        joined = "".join(f"[a{i}]" for i in range(len(audio_inputs)))
        filter_parts.append(f"{joined}concat=n={len(audio_inputs)}:v=0:a=1[ac]")
        curr_a = "ac"

    if use_loop_seam:
        head_idx = len(audio_inputs)
        filter_parts.append(
            f"[{head_idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[ahead]"
        )
        filter_parts.append(f"[{curr_a}][ahead]acrossfade=d={effective_fade:.3f}[aout]")
        out_a = "[aout]"
    else:
        out_a = f"[{curr_a}]"

    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", out_a,
        "-map_metadata", "-1",
        "-vn", "-sn", "-dn",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-movflags", "+faststart",
        "-f", "mp4",
        output_m4a,
    ]
    return cmd


def get_live_video_encode_args(
    is_shorts: bool,
    resolution: str,
    fps: int,
    vf_filter: str,
) -> list[str]:
    """Return low-latency x264 video encoding flags for live RTMP streaming."""
    _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
    return [
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-bf", "0",
        "-r", str(fps),
        "-pix_fmt", "yuv420p",
        "-profile:v", "main",
        "-threads", "2",
        "-b:v", bitrate,
        "-maxrate", bitrate,
        "-bufsize", bufsize,
        "-g", str(fps * 2),
        "-keyint_min", str(fps * 2),
        "-sc_threshold", "0",
        "-vf", vf_filter,
        "-fps_mode", "cfr",
    ]


def build_stream_from_prepared(
    prepared_video_mp4: str,
    prepared_audio_m4a: str | None,
    rtmp_base_url: str,
    stream_key: str,
    playback_mode: str,
    repeat_count: int,
    duration_hours: float | None,
    separate_audio_infinite: bool = False,
    caption_ass_path: str | None = None,
    caption_loop_dur: float = 0.0,
    is_shorts: bool = False,
    resolution: str = "720p",
    fps: int = 30,
) -> list[str]:
    """Build FFmpeg RTMP command from pre-rendered MP4/M4A files (copy mode, or live overlay if captioned)."""
    base_url = rtmp_base_url.strip().rstrip("/") or DEFAULT_RTMP_URL
    output_url = f"{base_url}/{stream_key.strip()}"
    duration_seconds = int(duration_hours * 3600) if playback_mode == "Durasi streaming" and duration_hours else None

    if caption_ass_path:
        vf_cap = f"fps={fps},{build_caption_vf_segment(caption_ass_path, fps, caption_loop_dur)}"
        codec_args = [
            *get_live_video_encode_args(is_shorts, resolution, fps, vf_cap),
            "-c:a", "copy",
            "-max_interleave_delta", "0",
        ]
    else:
        codec_args = [
            "-c", "copy",
            "-bsf:v", "setts=pts=N*1000:dts=N*1000",
        ]

    if prepared_audio_m4a:
        if separate_audio_infinite:
            video_loop = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
            audio_loop = "-1"
        else:
            video_loop = "-1"
            audio_loop = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", video_loop,
            "-i", prepared_video_mp4,
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", audio_loop,
            "-i", prepared_audio_m4a,
            "-map", "0:v:0",
            "-map", "1:a:0",
            *codec_args,
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]
        elif playback_mode == "Jumlah pengulangan":
            cmd += ["-shortest"]
    else:
        loop_count = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", loop_count,
            "-i", prepared_video_mp4,
            *codec_args,
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]

    cmd += [
        "-flvflags", "no_duration_filesize",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-f", "flv",
        output_url,
    ]
    return cmd


def build_direct_ffmpeg_command(
    mode: str,
    video_paths: list[str],
    audio_paths: list[str],
    rtmp_base_url: str,
    stream_key: str,
    is_shorts: bool,
    resolution: str,
    fps: int,
    playback_mode: str,
    repeat_count: int,
    duration_hours: float | None,
    caption_ass_path: str | None = None,
    caption_loop_dur: float = 0.0,
) -> list[str]:
    """Build direct live-transcode FFmpeg command without pre-rendering."""
    base_url = rtmp_base_url.strip().rstrip("/") or DEFAULT_RTMP_URL
    output_url = f"{base_url}/{stream_key.strip()}"
    duration_seconds = int(duration_hours * 3600) if playback_mode == "Durasi streaming" and duration_hours else None
    vf_filter = get_video_filter(is_shorts, resolution, fps)
    if caption_ass_path:
        vf_filter = f"{vf_filter},{build_caption_vf_segment(caption_ass_path, fps, caption_loop_dur)}"

    encode_args = [
        *get_live_video_encode_args(is_shorts, resolution, fps, vf_filter),
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-af", "aresample=async=1:first_pts=0",
        "-max_interleave_delta", "0",
        "-avoid_negative_ts", "make_zero",
    ]

    if mode == "Video + MP3":
        if len(audio_paths) == 1:
            audio_loop = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
            audio_input_args = ["-stream_loop", audio_loop, "-i", audio_paths[0]]
        elif playback_mode == "Jumlah pengulangan":
            audio_playlist = make_concat_playlist(audio_paths, "audio_playlist.txt", repeat_count)
            audio_input_args = ["-f", "concat", "-safe", "0", "-i", audio_playlist]
        else:
            audio_playlist = make_concat_playlist(audio_paths, "audio_playlist.txt", 1)
            audio_input_args = ["-stream_loop", "-1", "-f", "concat", "-safe", "0", "-i", audio_playlist]

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", "-1",
            "-i", video_paths[0],
            "-fflags", "+genpts",
            "-re",
            *audio_input_args,
            "-map", "0:v:0",
            "-map", "1:a:0",
            *encode_args,
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]
        elif playback_mode == "Jumlah pengulangan":
            cmd += ["-shortest"]
    else:
        repeats = repeat_count if playback_mode == "Jumlah pengulangan" else 1
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-fflags", "+genpts", "-re"]

        if len(video_paths) == 1:
            loop_val = str(max(0, repeats - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
            cmd += ["-stream_loop", loop_val, "-i", video_paths[0]]
        else:
            playlist = make_concat_playlist(video_paths, "playlist.txt", repeats)
            if playback_mode != "Jumlah pengulangan":
                cmd += ["-stream_loop", "-1"]
            cmd += ["-f", "concat", "-safe", "0", "-i", playlist]

        cmd += encode_args
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]

    cmd += [
        "-flvflags", "no_duration_filesize",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-f", "flv",
        output_url,
    ]
    return cmd


class StreamManager:
    """Thread-safe FFmpeg process and log manager persisted across Streamlit reruns."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.active: bool = False
        self.stop_requested: bool = False
        self.logs: deque[str] = deque(maxlen=200)

    def is_running(self) -> bool:
        with self.lock:
            return self.active or (self.process is not None and self.process.poll() is None)

    def append_log(self, msg: str, secret: str = "") -> None:
        clean = msg.replace(secret, "***") if secret else msg
        with self.lock:
            self.logs.append(clean)

    def get_logs(self) -> list[str]:
        with self.lock:
            return list(self.logs)

    def _run_subprocess(self, cmd: list[str], secret: str = "") -> int:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        with self.lock:
            self.process = proc

        if proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line:
                    self.append_log(line, secret)
        code = proc.wait()
        with self.lock:
            self.process = None
        return code

    def _prepare_pingpong_video(
        self,
        fwd_mp4: str,
        out_mp4: str,
        fps: int,
        is_shorts: bool,
        resolution: str,
        stream_key: str,
    ) -> bool:
        """Create a forward+reverse Ping-Pong MP4 in RAM-capped 90-frame chunks without duplicate turnaround frames."""
        _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
        n_frames = count_video_frames(fwd_mp4)
        if n_frames < 4 or n_frames > fps * PINGPONG_MAX_SECONDS:
            if n_frames > fps * PINGPONG_MAX_SECONDS:
                self.append_log(
                    f"Video lebih dari {PINGPONG_MAX_SECONDS} detik ({n_frames // fps} dtk); memakai mode Crossfade Panjang."
                )
            return False

        rev_chunks: list[Path] = []
        start = 1
        end_limit = n_frames - 1
        idx = 0
        total_chunks = max(1, (end_limit - start + PINGPONG_CHUNK_FRAMES - 1) // PINGPONG_CHUNK_FRAMES)

        while start < end_limit:
            if self.stop_requested:
                return False
            stop = min(start + PINGPONG_CHUNK_FRAMES, end_limit)
            chunk_path = PREP_DIR / f"pp_rev_{idx}.mp4"
            t_start = start / float(fps)
            t_dur = (stop - start) / float(fps)
            self.append_log(f"Menyusun segmen balik Ping-Pong ({idx + 1}/{total_chunks})...")
            rev_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                "-ss", f"{t_start:.6f}", "-t", f"{t_dur:.6f}", "-i", fwd_mp4,
                "-vf", f"reverse,fps={fps},setpts=PTS-STARTPTS",
                "-an", "-c:v", "libx264", "-preset", "veryfast", "-bf", "0",
                "-pix_fmt", "yuv420p", "-profile:v", "main", "-threads", "2",
                "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize,
                "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
                "-video_track_timescale", str(fps * 1000),
                "-f", "mp4", str(chunk_path),
            ]
            rc = self._run_subprocess(rev_cmd, stream_key)
            if self.stop_requested or rc != 0:
                return False
            rev_chunks.append(chunk_path)
            start = stop
            idx += 1

        pp_list = PREP_DIR / "pingpong_concat.txt"
        with open(pp_list, "w", encoding="utf-8") as f:
            f.write(f"file '{Path(fwd_mp4).resolve().as_posix()}'\n")
            for rc_path in reversed(rev_chunks):
                f.write(f"file '{rc_path.resolve().as_posix()}'\n")

        concat_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(pp_list),
            "-c", "copy", "-bsf:v", "setts=pts=N*1000:dts=N*1000",
            "-movflags", "+faststart", "-f", "mp4", out_mp4,
        ]
        rc_cat = self._run_subprocess(concat_cmd, stream_key)
        return rc_cat == 0 and probe_media_info(out_mp4)["has_video"]

    def start(
        self,
        mode: str,
        video_paths: list[str],
        audio_paths: list[str],
        rtmp_base_url: str,
        stream_key: str,
        is_shorts: bool,
        resolution: str,
        fps: int,
        playback_mode: str,
        repeat_count: int,
        duration_hours: float | None,
        seamless_mode: str,
        fade_seconds: float,
        caption_cfg: dict | None = None,
    ) -> None:
        with self.lock:
            if self.active or (self.process is not None and self.process.poll() is None):
                return
            self.active = True
            self.stop_requested = False
            self.logs.clear()

        def worker() -> None:
            try:
                is_pingpong = seamless_mode.startswith("Ping-Pong")
                is_crossfade_prep = seamless_mode.startswith("Crossfade Panjang")
                use_prep = is_pingpong or is_crossfade_prep
                loop_seam = playback_mode != "Jumlah pengulangan" or repeat_count > 1

                self.append_log(f"Mode: {mode} ({'Shorts 720x1280' if is_shorts else resolution}, {fps} fps)")
                self.append_log(f"Gaya Looping: {seamless_mode}")

                if use_prep:
                    PREP_DIR.mkdir(exist_ok=True)
                    for old_prep in PREP_DIR.glob("*"):
                        if old_prep.is_file():
                            try:
                                old_prep.unlink()
                            except OSError:
                                pass

                    prep_fwd_mp4 = str(PREP_DIR / "seamless_fwd.mp4")
                    prep_video_mp4 = str(PREP_DIR / "seamless_video.mp4")
                    prep_audio_m4a = str(PREP_DIR / "seamless_audio.m4a")

                    separate_audio_infinite = False
                    audio_path_arg: str | None = None

                    if is_pingpong:
                        self.append_log("Menyiapkan video maju untuk Ping-Pong Halus...")
                        fwd_cmd = build_seamless_video_prep_command(
                            video_paths=video_paths,
                            output_mp4=prep_fwd_mp4,
                            is_shorts=is_shorts,
                            resolution=resolution,
                            fps=fps,
                            fade_seconds=fade_seconds if len(video_paths) > 1 else 0.0,
                            loop_seam=False,
                            include_audio=False,
                        )
                        rc_fwd = self._run_subprocess(fwd_cmd, stream_key)
                        if self.stop_requested:
                            self.append_log("Persiapan dibatalkan oleh pengguna.")
                            return

                        pingpong_ok = False
                        if rc_fwd == 0 and probe_media_info(prep_fwd_mp4)["has_video"]:
                            pingpong_ok = self._prepare_pingpong_video(
                                fwd_mp4=prep_fwd_mp4,
                                out_mp4=prep_video_mp4,
                                fps=fps,
                                is_shorts=is_shorts,
                                resolution=resolution,
                                stream_key=stream_key,
                            )
                        if self.stop_requested:
                            self.append_log("Persiapan dibatalkan oleh pengguna.")
                            return

                        if pingpong_ok:
                            self.append_log("Ping-Pong Halus siap (0 potongan, gerakan menyambung terus).")
                            if mode == "Video + MP3":
                                self.append_log("Menyiapkan playlist MP3 bebas-jeda...")
                                prep_a_cmd = build_seamless_audio_prep_command(
                                    audio_paths=audio_paths,
                                    output_m4a=prep_audio_m4a,
                                    fade_seconds=fade_seconds,
                                    loop_seam=loop_seam,
                                )
                                rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                                if self.stop_requested:
                                    self.append_log("Persiapan dibatalkan oleh pengguna.")
                                    return
                                aud_info = probe_media_info(prep_audio_m4a)
                                if (rc_a != 0 or not aud_info["has_audio"]) and fade_seconds > 0:
                                    prep_a_cmd = build_seamless_audio_prep_command(
                                        audio_paths=audio_paths,
                                        output_m4a=prep_audio_m4a,
                                        fade_seconds=0.0,
                                        loop_seam=loop_seam,
                                    )
                                    rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                                    aud_info = probe_media_info(prep_audio_m4a)
                                if rc_a != 0 or not aud_info["has_audio"]:
                                    self.append_log(f"ERROR: Gagal menyiapkan audio seamless (kode {rc_a}).")
                                    return
                                audio_path_arg = prep_audio_m4a
                            else:
                                vid_dur = probe_media_info(prep_video_mp4)["duration"]
                                self.append_log("Menyiapkan audio video maju secara terpisah...")
                                prep_a_cmd = build_seamless_audio_prep_command(
                                    audio_paths=video_paths,
                                    output_m4a=prep_audio_m4a,
                                    fade_seconds=min(fade_seconds, 1.5),
                                    loop_seam=True,
                                    fallback_duration=vid_dur,
                                )
                                rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                                if self.stop_requested:
                                    self.append_log("Persiapan dibatalkan oleh pengguna.")
                                    return
                                aud_info = probe_media_info(prep_audio_m4a)
                                if rc_a != 0 or not aud_info["has_audio"]:
                                    prep_a_cmd = build_seamless_audio_prep_command(
                                        audio_paths=[],
                                        output_m4a=prep_audio_m4a,
                                        fade_seconds=0.0,
                                        loop_seam=True,
                                        fallback_duration=vid_dur,
                                    )
                                    self._run_subprocess(prep_a_cmd, stream_key)
                                audio_path_arg = prep_audio_m4a
                                separate_audio_infinite = True
                        else:
                            is_crossfade_prep = True

                    if is_crossfade_prep and not (is_pingpong and probe_media_info(prep_video_mp4)["has_video"]):
                        self.append_log(
                            f"Menyiapkan video seamless (crossfade {fade_seconds:.1f} dtk, {fps} fps)..."
                            if fade_seconds > 0
                            else f"Menyiapkan video seamless ({fps} fps)..."
                        )
                        prep_v_cmd = build_seamless_video_prep_command(
                            video_paths=video_paths,
                            output_mp4=prep_video_mp4,
                            is_shorts=is_shorts,
                            resolution=resolution,
                            fps=fps,
                            fade_seconds=fade_seconds,
                            loop_seam=loop_seam,
                            include_audio=(mode != "Video + MP3"),
                        )
                        rc_v = self._run_subprocess(prep_v_cmd, stream_key)
                        if self.stop_requested:
                            self.append_log("Persiapan dibatalkan oleh pengguna.")
                            return
                        vid_info = probe_media_info(prep_video_mp4)
                        if (rc_v != 0 or not vid_info["has_video"]) and fade_seconds > 0:
                            self.append_log("Crossfade gagal diterapkan, mencoba ulang mode seamless tanpa fade...")
                            prep_v_cmd = build_seamless_video_prep_command(
                                video_paths=video_paths,
                                output_mp4=prep_video_mp4,
                                is_shorts=is_shorts,
                                resolution=resolution,
                                fps=fps,
                                fade_seconds=0.0,
                                loop_seam=loop_seam,
                                include_audio=(mode != "Video + MP3"),
                            )
                            rc_v = self._run_subprocess(prep_v_cmd, stream_key)
                            if self.stop_requested:
                                self.append_log("Persiapan dibatalkan oleh pengguna.")
                                return
                            vid_info = probe_media_info(prep_video_mp4)
                        if rc_v != 0 or not vid_info["has_video"]:
                            self.append_log(f"ERROR: Gagal menyiapkan video seamless (kode {rc_v}).")
                            return

                        if mode == "Video + MP3":
                            self.append_log("Menyiapkan playlist MP3 bebas-jeda...")
                            prep_a_cmd = build_seamless_audio_prep_command(
                                audio_paths=audio_paths,
                                output_m4a=prep_audio_m4a,
                                fade_seconds=fade_seconds,
                                loop_seam=loop_seam,
                            )
                            rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                            if self.stop_requested:
                                self.append_log("Persiapan dibatalkan oleh pengguna.")
                                return
                            aud_info = probe_media_info(prep_audio_m4a)
                            if (rc_a != 0 or not aud_info["has_audio"]) and fade_seconds > 0:
                                self.append_log("Crossfade audio gagal, mencoba ulang tanpa fade...")
                                prep_a_cmd = build_seamless_audio_prep_command(
                                    audio_paths=audio_paths,
                                    output_m4a=prep_audio_m4a,
                                    fade_seconds=0.0,
                                    loop_seam=loop_seam,
                                )
                                rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                                if self.stop_requested:
                                    self.append_log("Persiapan dibatalkan oleh pengguna.")
                                    return
                                aud_info = probe_media_info(prep_audio_m4a)
                            if rc_a != 0 or not aud_info["has_audio"]:
                                self.append_log(f"ERROR: Gagal menyiapkan audio seamless (kode {rc_a}).")
                                return
                            audio_path_arg = prep_audio_m4a

                    caption_ass_path: str | None = None
                    caption_loop_dur = 0.0
                    if caption_cfg and caption_cfg.get("enabled"):
                        ass_target = str(PREP_DIR / "captions.ass")
                        if audio_path_arg:
                            caption_ass_path, caption_loop_dur = generate_caption_ass_for_sources(
                                source_paths=[audio_path_arg],
                                out_ass_path=ass_target,
                                is_shorts=is_shorts,
                                resolution=resolution,
                                caption_cfg=caption_cfg,
                                log_fn=self.append_log,
                            )
                            if self.stop_requested:
                                self.append_log("Persiapan dibatalkan oleh pengguna.")
                                return
                        else:
                            ass_out, _ = generate_caption_ass_for_sources(
                                source_paths=[prep_video_mp4],
                                out_ass_path=ass_target,
                                is_shorts=is_shorts,
                                resolution=resolution,
                                caption_cfg=caption_cfg,
                                log_fn=self.append_log,
                            )
                            if self.stop_requested:
                                self.append_log("Persiapan dibatalkan oleh pengguna.")
                                return
                            if ass_out:
                                self.append_log("Menempelkan Auto Caption berwarna ke video seamless...")
                                _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
                                captioned_mp4 = str(PREP_DIR / "seamless_video_captioned.mp4")
                                burn_cmd = [
                                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
                                    "-i", prep_video_mp4,
                                    "-vf", build_caption_vf_segment(ass_out, fps, 0.0),
                                    "-c:v", "libx264", "-preset", "veryfast", "-bf", "0",
                                    "-pix_fmt", "yuv420p", "-profile:v", "main", "-threads", "2",
                                    "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bufsize,
                                    "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
                                    "-video_track_timescale", str(fps * 1000),
                                    "-c:a", "copy",
                                    "-movflags", "+faststart", "-f", "mp4", captioned_mp4,
                                ]
                                rc_cap = self._run_subprocess(burn_cmd, stream_key)
                                if self.stop_requested:
                                    self.append_log("Persiapan dibatalkan oleh pengguna.")
                                    return
                                if rc_cap == 0 and probe_media_info(captioned_mp4)["has_video"]:
                                    prep_video_mp4 = captioned_mp4
                                else:
                                    self.append_log("Gagal menempelkan caption saat pra-render; melanjutkan tanpa caption.")

                    stream_cmd = build_stream_from_prepared(
                        prepared_video_mp4=prep_video_mp4,
                        prepared_audio_m4a=audio_path_arg,
                        rtmp_base_url=rtmp_base_url,
                        stream_key=stream_key,
                        playback_mode=playback_mode,
                        repeat_count=repeat_count,
                        duration_hours=duration_hours,
                        separate_audio_infinite=separate_audio_infinite,
                        caption_ass_path=caption_ass_path,
                        caption_loop_dur=caption_loop_dur,
                        is_shorts=is_shorts,
                        resolution=resolution,
                        fps=fps,
                    )
                    mode_note = "dengan Auto Caption" if (caption_ass_path or (caption_cfg and caption_cfg.get("enabled"))) else "0 jeda, hemat CPU"
                    self.append_log(f"Persiapan selesai! Mulai streaming ke YouTube ({mode_note})...")
                else:
                    PREP_DIR.mkdir(exist_ok=True)
                    caption_ass_path = None
                    caption_loop_dur = 0.0
                    if caption_cfg and caption_cfg.get("enabled"):
                        src_list = audio_paths if mode == "Video + MP3" else video_paths
                        caption_ass_path, caption_loop_dur = generate_caption_ass_for_sources(
                            source_paths=src_list,
                            out_ass_path=str(PREP_DIR / "captions.ass"),
                            is_shorts=is_shorts,
                            resolution=resolution,
                            caption_cfg=caption_cfg,
                            log_fn=self.append_log,
                        )
                        if self.stop_requested:
                            self.append_log("Persiapan dibatalkan oleh pengguna.")
                            return

                    stream_cmd = build_direct_ffmpeg_command(
                        mode=mode,
                        video_paths=video_paths,
                        audio_paths=audio_paths,
                        rtmp_base_url=rtmp_base_url,
                        stream_key=stream_key,
                        is_shorts=is_shorts,
                        resolution=resolution,
                        fps=fps,
                        playback_mode=playback_mode,
                        repeat_count=repeat_count,
                        duration_hours=duration_hours,
                        caption_ass_path=caption_ass_path,
                        caption_loop_dur=caption_loop_dur,
                    )
                    self.append_log("Menghubungkan langsung ke server RTMP YouTube...")

                rc_live = self._run_subprocess(stream_cmd, stream_key)
                self.append_log(f"FFmpeg berhenti dengan kode: {rc_live}", stream_key)
            except FileNotFoundError:
                self.append_log("ERROR: FFmpeg tidak ditemukan. Pastikan packages.txt berisi 'ffmpeg'.")
            except Exception as exc:
                self.append_log(f"Error: {exc}", stream_key)
            finally:
                with self.lock:
                    self.process = None
                    self.active = False
                self.append_log("Streaming selesai atau dihentikan.")

        threading.Thread(target=worker, daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            self.stop_requested = True
            proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        with self.lock:
            self.process = None
            self.active = False


@st.cache_resource
def get_stream_manager() -> StreamManager:
    return StreamManager()


def get_latest_slot_file(pattern: str) -> str | None:
    candidates = sorted(UPLOAD_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(candidates[0]) if candidates else None


def render_video_slot_input(slot: int, title: str, key_prefix: str) -> str | None:
    """Render Upload / Direct Link / Google Drive controls for one video slot."""
    st.markdown(f"#### {title}")
    source = st.radio(
        f"Sumber {title}",
        ["Upload dari perangkat", "Link langsung", "Google Drive"],
        horizontal=True,
        key=f"{key_prefix}_source_{slot}",
        label_visibility="collapsed",
    )

    if source == "Upload dari perangkat":
        uploaded = st.file_uploader(
            f"Upload {title}",
            type=VIDEO_EXTENSIONS,
            label_visibility="collapsed",
            key=f"{key_prefix}_uploader_{slot}",
            help="Maksimal 600 MB per file agar proses upload dan streaming tetap stabil.",
        )
        if uploaded is not None:
            saved = save_uploaded_media(uploaded, "video", slot, ".mp4")
            st.session_state[f"{key_prefix}_path_{slot}"] = saved
            st.success(f"{title} siap: {uploaded.name}")
    elif source == "Link langsung":
        col_url, col_name = st.columns([3, 1])
        with col_url:
            video_url = st.text_input(
                f"URL {title}",
                placeholder="https://contoh.com/video.mp4",
                key=f"{key_prefix}_url_{slot}",
                label_visibility="collapsed",
            )
        with col_name:
            link_name = st.text_input(
                f"Nama file {title}",
                placeholder=f"video_{slot}.mp4",
                key=f"{key_prefix}_name_{slot}",
                label_visibility="collapsed",
            )
        if st.button(f"⬇️ Ambil {title} dari Link", key=f"{key_prefix}_btn_link_{slot}", use_container_width=True):
            try:
                with st.spinner(f"Mengunduh {title} ke server..."):
                    saved = download_video_from_url(video_url, slot, link_name)
                st.session_state[f"{key_prefix}_path_{slot}"] = saved
                st.success(f"{title} siap: {Path(saved).name}")
            except Exception as exc:
                st.error(f"Gagal mengambil {title}: {exc}")
    else:
        col_url, col_name = st.columns([3, 1])
        with col_url:
            drive_url = st.text_input(
                f"Link Google Drive {title}",
                placeholder="https://drive.google.com/file/d/.../view?usp=sharing",
                key=f"{key_prefix}_drive_url_{slot}",
                label_visibility="collapsed",
            )
        with col_name:
            drive_name = st.text_input(
                f"Nama file Drive {title}",
                placeholder=f"video_{slot}.mp4",
                key=f"{key_prefix}_drive_name_{slot}",
                label_visibility="collapsed",
            )
        if st.button(f"☁️ Ambil {title} dari Google Drive", key=f"{key_prefix}_btn_drive_{slot}", use_container_width=True):
            try:
                with st.spinner(f"Mengunduh {title} dari Google Drive..."):
                    saved = download_video_from_url(drive_url, slot, drive_name)
                st.session_state[f"{key_prefix}_path_{slot}"] = saved
                st.success(f"{title} siap: {Path(saved).name}")
            except Exception as exc:
                st.error(f"Gagal mengambil {title} dari Google Drive: {exc}")

    current = get_latest_slot_file(f"video_{slot}_*")
    if current:
        col_info, col_del = st.columns([5, 1])
        with col_info:
            st.caption(f"Aktif: {Path(current).name}")
        with col_del:
            if st.button("🗑️ Hapus", key=f"{key_prefix}_del_{slot}", use_container_width=True):
                clear_slot_files(f"video_{slot}_*")
                st.session_state.pop(f"{key_prefix}_path_{slot}", None)
                st.rerun()
    return get_latest_slot_file(f"video_{slot}_*")


def render_caption_preview_html(caption_cfg: dict) -> None:
    """Render an inline HTML visual preview of the configured colored caption style."""
    sample_words = ["Selamat", "Datang", "Di", "Live"]
    if caption_cfg.get("uppercase", True):
        sample_words = [w.upper() for w in sample_words]

    style_name = caption_cfg.get("style", CAPTION_STYLE_HIGHLIGHT)
    primary = caption_cfg.get("primary_color", "#FFFFFF")
    highlight = caption_cfg.get("highlight_color", "#FFE600")
    outline = caption_cfg.get("outline_color", "#000000")
    bg_box = bool(caption_cfg.get("bg_box", False))
    font_size = int(caption_cfg.get("font_size", 54))
    preview_px = max(16, min(40, round(font_size * 0.48)))

    palette = [highlight] + [c for c in RAINBOW_PALETTE if c.upper() != highlight.upper()]
    active_idx = 1

    spans: list[str] = []
    for idx, word in enumerate(sample_words):
        if style_name == CAPTION_STYLE_RAINBOW:
            color = palette[idx % len(palette)]
            scale = "transform:scale(1.12);display:inline-block;" if idx == active_idx else ""
        elif style_name == CAPTION_STYLE_HIGHLIGHT:
            color = highlight if idx == active_idx else primary
            scale = "transform:scale(1.10);display:inline-block;" if idx == active_idx else ""
        elif style_name == CAPTION_STYLE_KARAOKE:
            color = highlight if idx <= active_idx else primary
            scale = ""
        else:
            color = primary
            scale = ""

        spans.append(
            f"<span style='color:{color};{scale}margin:0 5px;'>{word}</span>"
        )

    box_css = "background:rgba(0,0,0,0.62);padding:6px 14px;border-radius:8px;" if bg_box else ""
    shadow_css = (
        f"text-shadow:-2px -2px 0 {outline},2px -2px 0 {outline},"
        f"-2px 2px 0 {outline},2px 2px 0 {outline},0 3px 6px rgba(0,0,0,0.75);"
    )
    pos = caption_cfg.get("position", "Bawah")
    align_css = "flex-end" if pos == "Bawah" else ("center" if pos == "Tengah" else "flex-start")

    html = (
        f"<div style='background:linear-gradient(135deg,#182032,#24344d);border-radius:10px;"
        f"height:120px;padding:14px;display:flex;justify-content:center;align-items:{align_css};"
        f"border:1px solid rgba(255,255,255,0.12);margin:6px 0 12px 0;'>"
        f"<div style='font-family:Arial,sans-serif;font-weight:900;font-size:{preview_px}px;"
        f"line-height:1.2;text-align:center;{box_css}{shadow_css}'>{''.join(spans)}</div>"
        f"</div>"
    )
    st.markdown(html, unsafe_allow_html=True)


def render_caption_controls(
    mode: str,
    selected_paths: list[str],
    audio_paths: list[str],
) -> dict:
    """Render Auto Caption controls (size, color pickers, highlight style, and optional transcript preview)."""
    st.subheader("4. AUTO CAPTION (TEKS BERWARNA OTOMATIS)")
    enabled = st.checkbox(
        "Aktifkan Auto Caption (Transkrip Suara Otomatis)",
        value=False,
        help="Mentranskrip ucapan/lirik dari video atau MP3 secara otomatis dan menampilkannya dengan teks berwarna per kata.",
    )
    if not enabled:
        return {"enabled": False}

    col_style, col_lang, col_model = st.columns(3)
    with col_style:
        style = st.selectbox(
            "Gaya Warna Caption",
            [
                CAPTION_STYLE_HIGHLIGHT,
                CAPTION_STYLE_RAINBOW,
                CAPTION_STYLE_KARAOKE,
                CAPTION_STYLE_SOLID,
            ],
            index=0,
        )
    with col_lang:
        lang_label = st.selectbox("Bahasa Audio", list(CAPTION_LANGUAGES.keys()), index=0)
    with col_model:
        model_label = st.selectbox("Akurasi Model Whisper", list(CAPTION_MODELS.keys()), index=1)

    col_size, col_words, col_pos = st.columns(3)
    with col_size:
        font_size = st.slider(
            "Ukuran Teks (px)",
            min_value=24,
            max_value=110,
            value=54,
            step=2,
        )
    with col_words:
        words_per_line = st.slider(
            "Jumlah Kata Per Baris",
            min_value=2,
            max_value=7,
            value=4,
            step=1,
        )
    with col_pos:
        position = st.selectbox("Posisi Teks", ["Bawah", "Tengah", "Atas"], index=0)

    col_c1, col_c2, col_c3, col_opt = st.columns([1, 1, 1, 1.3])
    with col_c1:
        primary_color = st.color_picker("Warna Teks Utama", "#FFFFFF")
    with col_c2:
        highlight_color = st.color_picker("Warna Highlight Aktif", "#FFE600")
    with col_c3:
        outline_color = st.color_picker("Warna Outline (Tepi)", "#000000")
    with col_opt:
        uppercase = st.checkbox("Huruf Kapital (CAPS)", value=True)
        bg_box = st.checkbox("Latar Kotak Transparan", value=False)

    caption_cfg = {
        "enabled": True,
        "style": style,
        "language": CAPTION_LANGUAGES[lang_label],
        "model_size": CAPTION_MODELS[model_label],
        "font_size": font_size,
        "words_per_line": words_per_line,
        "position": position,
        "primary_color": primary_color,
        "highlight_color": highlight_color,
        "outline_color": outline_color,
        "uppercase": uppercase,
        "bg_box": bg_box,
    }

    st.caption("Pratinjau Tampilan Teks Caption:")
    render_caption_preview_html(caption_cfg)

    preview_sources = audio_paths if mode == "Video + MP3" else selected_paths
    if st.button("🎙️ Test & Preview Transkrip Sekarang", disabled=not preview_sources):
        try:
            with st.spinner("Mengekstrak audio & menjalankan Whisper (unduhan model pertama kali bisa 10-30 dtk)..."):
                PREP_DIR.mkdir(exist_ok=True)
                wav_tmp = str(PREP_DIR / "preview_16k.wav")
                dur = extract_audio_for_transcription(preview_sources, wav_tmp)
                if dur <= 0.1:
                    st.warning("Tidak ada trek audio yang dapat ditranskrip pada media saat ini.")
                else:
                    words, detected = transcribe_audio_words(
                        wav_tmp,
                        model_size=caption_cfg["model_size"],
                        language=caption_cfg["language"],
                    )
                    Path(wav_tmp).unlink(missing_ok=True)
                    if words:
                        text_preview = " ".join(w["word"] for w in words)
                        st.session_state["caption_preview_text"] = text_preview
                        st.session_state["caption_preview_meta"] = f"{len(words)} kata • Bahasa: {detected}"
                    else:
                        st.session_state.pop("caption_preview_text", None)
                        st.warning("Audio tidak berisi ucapan yang terdeteksi.")
        except Exception as exc:
            st.error(f"Gagal membuat preview transkrip: {exc}")

    if st.session_state.get("caption_preview_text"):
        st.caption(f"Hasil Transkrip ({st.session_state.get('caption_preview_meta', '')}):")
        st.text_area(
            "Preview Hasil Transkrip",
            value=st.session_state["caption_preview_text"],
            height=90,
            disabled=True,
            label_visibility="collapsed",
        )

    return caption_cfg


def render_status_panel(manager: StreamManager) -> None:
    """Render live status indicator and FFmpeg logs."""
    running = manager.is_running()
    if running:
        st.info("🔴 Streaming / persiapan sedang berjalan...")
    elif st.session_state.pop("just_stopped_notice", False):
        st.warning("Streaming dihentikan.")

    if st.session_state.get("was_running") and not running:
        st.session_state["was_running"] = False
        st.rerun()
    st.session_state["was_running"] = running

    logs = manager.get_logs()
    if logs:
        st.text_area(
            "Log FFmpeg",
            value="\n".join(logs[-30:]),
            height=240,
            disabled=True,
            label_visibility="collapsed",
        )


def main() -> None:
    st.set_page_config(
        page_title="Live Streaming YouTube | Seamless Loop",
        page_icon="🎬",
        layout="wide",
    )

    st.title("🎬 YouTube Live Streaming (Ultra-Smooth Loop)")
    st.caption("Looping video sangat halus tanpa potongan atau jeda — terasa seperti satu video panjang yang terus berjalan.")

    with st.expander("💡 Tips Memilih Gaya Looping Paling Halus", expanded=False):
        st.markdown(
            """
            - **Ping-Pong Halus (Maju ↔ Mundur)**: Terbaik untuk video pemandangan, air mengalir, awan, cahaya, api, partikel, atau animasi latar musik — **0 potongan & 0 efek bayangan**, gerakan mengalir maju lalu mundur tanpa terlihat berulang (otomatis beralih ke Crossfade Panjang jika durasi > 60 detik).
            - **Crossfade Panjang (Melebur Halus)**: Terbaik untuk video bergerak satu arah (berjalan, kendaraan, hujan) atau gabungan beberapa video — disarankan pakai **2.5 – 4.0 detik** pada **30 fps**.
            - **Seamless Cepat**: Langsung live tanpa tahap persiapan file (cocok untuk video panjang puluhan menit).
            """
        )

    manager = get_stream_manager()

    st.markdown("### 1. PILIH MODE STREAMING")
    mode = st.radio(
        "Mode Streaming",
        ["5 Video Playlist", "Video + MP3"],
        horizontal=True,
        label_visibility="collapsed",
    )

    selected_paths: list[str] = []
    audio_paths: list[str] = []

    if mode == "5 Video Playlist":
        st.subheader("2. UPLOAD VIDEO / PLAYLIST (MIN. 1 VIDEO)")
        st.caption("Video dimainkan berurutan: Video 1 → Video 2 → Video 3 → Video 4 → Video 5 → kembali ke Video 1.")
        for slot in range(1, 6):
            path = render_video_slot_input(slot, f"Video {slot}", "playlist")
            if path:
                selected_paths.append(path)

        if selected_paths:
            st.write("**Playlist aktif:**")
            for idx, path in enumerate(selected_paths, 1):
                st.write(f"{idx}. {Path(path).name}")
        else:
            st.info("Belum ada video. Tambahkan minimal 1 video untuk memulai streaming.")
    else:
        st.subheader("2. UPLOAD VIDEO + MP3 (MIN. 1 VIDEO + 1 MP3)")
        st.caption("1 video background berputar terus tanpa jeda + playlist MP3 1 → 2 → 3 → 4 → 5.")
        video_path = render_video_slot_input(1, "Video Background", "bg")
        if video_path:
            selected_paths = [video_path]

        st.markdown("#### Daftar MP3 (1 – 5)")
        for slot in range(1, 6):
            uploaded_audio = st.file_uploader(
                f"MP3 {slot}",
                type=["mp3"],
                key=f"mp3_uploader_{slot}",
            )
            if uploaded_audio is not None:
                save_uploaded_media(uploaded_audio, "audio", slot, ".mp3")
                st.success(f"MP3 {slot} siap: {uploaded_audio.name}")

            audio_path = get_latest_slot_file(f"audio_{slot}_*.mp3")
            if audio_path:
                audio_paths.append(audio_path)
                col_a, col_d = st.columns([5, 1])
                with col_a:
                    st.caption(f"MP3 {slot} aktif: {Path(audio_path).name}")
                with col_d:
                    if st.button("🗑️ Hapus", key=f"del_mp3_{slot}", use_container_width=True):
                        clear_slot_files(f"audio_{slot}_*")
                        st.rerun()

    st.subheader("3. PENGATURAN LOOPING HALUS & STREAM KEY")
    col_loop, col_fade = st.columns([2, 1])
    with col_loop:
        seamless_mode = st.selectbox(
            "Gaya Transisi Loop",
            [
                "Ping-Pong Halus (Maju ↔ Mundur, Tanpa Potongan)",
                "Crossfade Panjang (Melebur Halus)",
                "Seamless Cepat (Langsung Stream Tanpa Pre-render)",
            ],
            index=0,
            help="Ping-Pong Halus menghilangkan potongan sambungan sama sekali. Crossfade Panjang meleburkan ujung video dengan awal video secara perlahan.",
        )
    with col_fade:
        fade_seconds = st.slider(
            "Durasi Crossfade (detik)",
            min_value=0.0,
            max_value=6.0,
            value=2.5,
            step=0.5,
            disabled=seamless_mode.startswith("Seamless Cepat"),
            help="Untuk Crossfade Panjang disarankan 2.5 - 4.0 dtk. Pada Ping-Pong Halus dipakai untuk transisi MP3/antar video.",
        )

    stream_key = st.text_input(
        "Stream Key YouTube",
        type="password",
        placeholder="Tempel Stream Key dari YouTube Studio",
    )

    col_fmt, col_res, col_fps = st.columns(3)
    with col_fmt:
        is_shorts = st.checkbox("Mode Shorts (720x1280)")
    with col_res:
        resolution = st.selectbox(
            "Resolusi Landscape",
            ["720p", "1080p"],
            index=0,
            disabled=is_shorts,
            help="720p lebih ringan dan stabil di Streamlit Cloud.",
        )
    with col_fps:
        fps_label = st.selectbox(
            "Kehalusan Gerakan (FPS)",
            ["30 fps (Sangat Halus)", "24 fps (Hemat CPU)"],
            index=0,
        )
        fps = 30 if fps_label.startswith("30") else 24

    with st.expander("Pengaturan Server RTMP (Opsional)", expanded=False):
        rtmp_base_url = st.text_input("RTMP Server URL", value=DEFAULT_RTMP_URL)

    caption_cfg = render_caption_controls(mode, selected_paths, audio_paths)

    st.subheader("5. DURASI STREAMING")
    playback_mode = st.radio(
        "Jalankan streaming",
        ["Tanpa batas", "Jumlah pengulangan", "Durasi streaming"],
        horizontal=True,
    )

    repeat_count = 1
    duration_hours: float | None = None
    if playback_mode == "Jumlah pengulangan":
        repeat_count = int(
            st.number_input(
                "Jumlah pengulangan playlist",
                min_value=1,
                max_value=100000,
                value=1,
                step=1,
            )
        )
    elif playback_mode == "Durasi streaming":
        duration_hours = float(
            st.number_input(
                "Durasi streaming (jam)",
                min_value=0.01,
                max_value=720.0,
                value=1.0,
                step=0.5,
            )
        )

    streaming = manager.is_running()
    col1, col2 = st.columns(2)
    with col1:
        if st.button("▶️ Mulai Streaming", disabled=streaming, use_container_width=True):
            if not selected_paths:
                st.error("Upload atau ambil minimal 1 video terlebih dahulu!")
            elif mode == "Video + MP3" and not audio_paths:
                st.error("Upload minimal 1 file MP3 terlebih dahulu!")
            elif not stream_key.strip():
                st.error("Stream Key YouTube harus diisi!")
            else:
                manager.start(
                    mode=mode,
                    video_paths=selected_paths,
                    audio_paths=audio_paths,
                    rtmp_base_url=rtmp_base_url,
                    stream_key=stream_key.strip(),
                    is_shorts=is_shorts,
                    resolution=resolution,
                    fps=fps,
                    playback_mode=playback_mode,
                    repeat_count=repeat_count,
                    duration_hours=duration_hours,
                    seamless_mode=seamless_mode,
                    fade_seconds=fade_seconds,
                    caption_cfg=caption_cfg,
                )
                st.session_state["was_running"] = True
                time.sleep(0.3)
                st.rerun()

    with col2:
        if st.button("⏹️ Hentikan Streaming", disabled=not streaming, use_container_width=True):
            manager.stop()
            st.session_state["was_running"] = False
            st.session_state["just_stopped_notice"] = True
            st.rerun()

    if manager.is_running():
        @st.fragment(run_every=2)
        def live_status_fragment() -> None:
            render_status_panel(manager)

        live_status_fragment()
    else:
        render_status_panel(manager)


if __name__ == "__main__":
    main()
