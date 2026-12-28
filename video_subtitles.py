"""Video speech transcription, Uzbek translation, SRT creation and subtitle burn-in.

Uses the repository's existing Groq API key and FFmpeg installation. No new paid
provider or Python dependency is required. Groq's free-tier quotas still apply.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import textwrap
from pathlib import Path

from groq import AsyncGroq

logger = logging.getLogger("matnvoz.video_subtitles")

WHISPER_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
TRANSLATION_MODEL = os.getenv("GROQ_TRANSLATION_MODEL", "qwen/qwen3.8-27b")
MAX_DURATION_SECONDS = int(os.getenv("SUBTITLE_MAX_DURATION_SECONDS", "600"))
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_TELEGRAM_OUTPUT_BYTES = 49 * 1024 * 1024

STYLES = {
    "white": {
        "label": "Oq yozuv",
        "primary": "&H00FFFFFF",
        "border_style": "1",
        "outline": "2",
        "back": "&H80000000",
    },
    "yellow": {
        "label": "Sariq yozuv",
        "primary": "&H0000FFFF",
        "border_style": "1",
        "outline": "2",
        "back": "&H80000000",
    },
    "box": {
        "label": "Qora fonli",
        "primary": "&H00FFFFFF",
        "border_style": "3",
        "outline": "1",
        "back": "&H90000000",
    },
}


def _run(command, timeout=900):
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "FFmpeg xatosi")[-1800:]
        raise RuntimeError(detail)
    return result


def _probe_duration(path):
    result = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path)
    ], timeout=30)
    try:
        return float(result.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError("Video davomiyligini aniqlab bo'lmadi.")


def _timestamp(seconds):
    milliseconds = max(0, int(float(seconds or 0) * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def _wrap_caption(value, width=42):
    lines = []
    for paragraph in str(value or "").splitlines():
        lines.extend(textwrap.wrap(
            paragraph, width=width, break_long_words=False,
            break_on_hyphens=False
        ) or [""])
    return "\n".join(lines[:3])


def _value(item, key, default=None):
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _split_timed_text(text, start, end, max_words=9):
    words = str(text or "").split()
    if not words:
        return []
    chunks = [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
    weights = [max(1, len(chunk.split())) for chunk in chunks]
    total = sum(weights)
    span = max(0.4, end - start)
    cursor = start
    output = []
    for index, (chunk, weight) in enumerate(zip(chunks, weights)):
        chunk_end = end if index == len(chunks) - 1 else min(end, cursor + span * weight / total)
        output.append({"start": cursor, "end": max(cursor + 0.25, chunk_end), "text": chunk})
        cursor = chunk_end
    return output


def _segments_from_result(result, duration):
    """Read Whisper's timed segments and split long lines into readable captions."""
    raw_segments = _value(result, "segments", None) or []
    segments = []
    for item in raw_segments:
        text = str(_value(item, "text", "") or "").strip()
        if not text:
            continue
        try:
            start = float(_value(item, "start", 0) or 0)
            end = float(_value(item, "end", 0) or 0)
        except (TypeError, ValueError):
            continue
        start = min(max(0.0, start), max(0.0, duration - 0.05))
        end = min(max(start + 0.4, end), duration)
        if end <= start:
            end = min(duration, start + 0.8)
        segments.extend(_split_timed_text(text, start, end))

    # Some transcription responses omit segments. Divide the transcript into
    # short timed caption blocks rather than displaying all words at once.
    if not segments:
        transcript = str(_value(result, "text", "") or "").strip()
        if transcript:
            segments = _split_timed_text(transcript, 0.0, duration)
    return segments


def _is_uzbek(language, transcript):
    language = (language or "").lower().replace("_", "-")
    if language in ("uz", "uzbek", "uz-latn", "uz-cyrl"):
        return True
    if re.search(r"[ўқғҳЎҚҒҲ]", transcript or ""):
        return True
    try:
        from multilingual_tts import detect_language
        return detect_language(transcript) == "uz"
    except Exception:
        return False


async def _translate_segments(client, segments, source_language):
    translated = []
    chunk_size = 24
    for offset in range(0, len(segments), chunk_size):
        chunk = segments[offset:offset + chunk_size]
        numbered = [{"id": i + 1, "text": item["text"]}
                    for i, item in enumerate(chunk)]
        prompt = (
            "You are a professional subtitle translator. Translate every item "
            f"from {source_language or 'the detected source language'} into natural, "
            "clear Uzbek (Latin alphabet). Preserve meaning, names, numbers and tone. "
            "Do not omit, merge, explain, summarize, or add anything. Return one "
            "JSON object with a 'translations' array. Each array item must contain "
            "the same integer 'id' and its Uzbek 'text'.\n\n"
            "INPUT:\n" + json.dumps(numbered, ensure_ascii=False)
        )
        response = await client.chat.completions.create(
            model=TRANSLATION_MODEL,
            messages=[
                {"role": "system", "content": "Translate faithfully into Uzbek. Output valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
            max_completion_tokens=4096,
        )
        raw = response.choices[0].message.content or "{}"
        try:
            payload = json.loads(raw)
            items = payload.get("translations", []) if isinstance(payload, dict) else payload
            by_id = {
                int(item["id"]): str(item["text"]).strip()
                for item in items
                if isinstance(item, dict) and "id" in item and item.get("text")
            }
        except (ValueError, TypeError, KeyError, AttributeError):
            logger.exception("Subtitle translation JSON parse failed")
            raise RuntimeError("Tarjima natijasini to'g'ri o'qib bo'lmadi. Qayta urinib ko'ring.")

        if len(by_id) != len(chunk) or any(i not in by_id for i in range(1, len(chunk) + 1)):
            raise RuntimeError("Tarjima to'liq qaytmadi. Iltimos, videoni qayta yuboring.")

        translated.extend(by_id[i] for i in range(1, len(chunk) + 1))
    return translated


def _write_srt(segments, texts, output_path):
    with open(output_path, "w", encoding="utf-8") as file:
        for index, (segment, text) in enumerate(zip(segments, texts), start=1):
            start = float(segment["start"])
            end = max(start + 0.45, float(segment["end"]))
            file.write(
                f"{index}\n{_timestamp(start)} --> {_timestamp(end)}\n"
                f"{_wrap_caption(text)}\n\n"
            )


def _ffmpeg_subtitle_path(path):
    # FFmpeg filter syntax requires escaping special characters in paths.
    value = str(Path(path).resolve()).replace("\\", "\\\\")
    value = value.replace(":", "\\:").replace("'", "\\'")
    return value


def _burn_subtitles(video_path, srt_path, output_path, style, duration):
    chosen = STYLES.get(style, STYLES["white"])
    subtitle_path = _ffmpeg_subtitle_path(srt_path)
    force_style = (
        "FontName=Arial,FontSize=23,Bold=1,"
        f"PrimaryColour={chosen['primary']},OutlineColour=&H00000000,"
        f"BorderStyle={chosen['border_style']},Outline={chosen['outline']},"
        f"BackColour={chosen['back']},Shadow=1,Alignment=2,MarginV=34"
    )
    vf = f"subtitles='{subtitle_path}':force_style='{force_style}'"
    _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path), "-vf", vf,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart", "-threads", "0", str(output_path)
    ], timeout=max(300, int(duration * 3)))

    if os.path.getsize(output_path) > MAX_TELEGRAM_OUTPUT_BYTES:
        os.remove(output_path)
        video_bitrate = max(180, min(1600, int((44 * 8192 / max(duration, 1)) - 96)))
        _run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path), "-vf",
            f"scale='min(1280,iw)':-2,{vf}",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-b:v", f"{video_bitrate}k", "-maxrate", f"{int(video_bitrate * 1.2)}k",
            "-bufsize", f"{video_bitrate * 2}k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart",
            "-threads", "0", str(output_path)
        ], timeout=max(300, int(duration * 4)))

    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError("Subtitrli video yaratilmadi.")
    if os.path.getsize(output_path) > MAX_TELEGRAM_OUTPUT_BYTES:
        raise RuntimeError(
            "Tayyor video Telegram yuborish limitidan katta. "
            "Qisqaroq yoki kichikroq video yuboring."
        )


async def process_video(video_path, output_video, output_srt, style="white"):
    """Return detected language, subtitle count and whether source was Uzbek."""
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError(
            "GROQ_API_KEY sozlanmagan. Render Environment'da mavjud kalitni tekshiring."
        )
    video_path = str(video_path)
    output_video = str(output_video)
    output_srt = str(output_srt)
    duration = await asyncio.to_thread(_probe_duration, video_path)
    if duration > MAX_DURATION_SECONDS:
        raise RuntimeError(
            f"Video {MAX_DURATION_SECONDS // 60} daqiqadan uzun. "
            "Hozircha qisqaroq video yuboring."
        )

    audio_path = str(Path(video_path).with_suffix(".subtitle-audio.mp3"))
    try:
        await asyncio.to_thread(_run, [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", video_path, "-vn", "-ac", "1", "-ar", "16000",
            "-b:a", "64k", "-f", "mp3", audio_path
        ], 300)
        if not os.path.exists(audio_path) or os.path.getsize(audio_path) == 0:
            raise RuntimeError("Videodan ovoz ajratib bo'lmadi.")

        client = AsyncGroq(api_key=api_key, timeout=300.0, max_retries=1)
        with open(audio_path, "rb") as audio_file:
            transcription = await client.audio.transcriptions.create(
                file=(os.path.basename(audio_path), audio_file.read()),
                model=WHISPER_MODEL,
                response_format="verbose_json",
                timestamp_granularities=["segment"],
            )

        transcript = str(_value(transcription, "text", "") or "").strip()
        if not transcript:
            raise RuntimeError("Videoda aniqlanadigan nutq topilmadi.")
        segments = _segments_from_result(transcription, duration)
        if not segments:
            raise RuntimeError("Nutq vaqt belgilarini aniqlab bo'lmadi.")

        language = _value(transcription, "language", None) or "unknown"
        already_uzbek = _is_uzbek(language, transcript)
        if already_uzbek:
            subtitle_texts = [item["text"] for item in segments]
        else:
            subtitle_texts = await _translate_segments(client, segments, language)

        _write_srt(segments, subtitle_texts, output_srt)
        await asyncio.to_thread(
            _burn_subtitles, video_path, output_srt, output_video, style, duration
        )
        return {
            "language": language,
            "count": len(segments),
            "already_uzbek": already_uzbek,
            "style": STYLES.get(style, STYLES["white"])["label"],
        }
    finally:
        try:
            if os.path.exists(audio_path):
                os.remove(audio_path)
        except OSError:
            pass
