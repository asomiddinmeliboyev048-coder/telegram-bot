"""Video nutqini transkripsiya qilish, o'zbekchaga tarjima va subtitr joylash.

Mavjud GROQ_API_KEY va FFmpeg ishlatiladi; yangi dependency yo'q.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path

from groq import APIConnectionError, APIStatusError, AsyncGroq

logger = logging.getLogger("matnvoz.video_subtitles")

WHISPER_MODEL = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
TRANSLATION_MODEL = os.getenv("GROQ_TRANSLATION_MODEL", "qwen/qwen3.8-27b")
MAX_DURATION_SECONDS = int(os.getenv("SUBTITLE_MAX_DURATION_SECONDS", "10800"))
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_TELEGRAM_OUTPUT_BYTES = 49 * 1024 * 1024

CHUNK_SECONDS = 300          # uzun audio shu atrofdagi sukunatdan bo'linadi
TRANSCRIBE_PARALLEL = 3
TRANSLATE_PARALLEL = 2       # bepul tarifda daqiqalik token limiti kichik
TRANSLATE_BATCH = 30
FONT_SIZE = 19
FONT_NAME = os.getenv("SUBTITLE_FONT", "DejaVu Sans")

STYLES = {
    "white": {"label": "Oq yozuv", "primary": "&H00FFFFFF",
              "border_style": "1", "outline": "1.6", "back": "&H80000000"},
    "yellow": {"label": "Sariq yozuv", "primary": "&H0000FFFF",
               "border_style": "1", "outline": "1.6", "back": "&H80000000"},
    "box": {"label": "Qora fonli", "primary": "&H00FFFFFF",
            "border_style": "3", "outline": "2", "back": "&H70000000"},
}


class SubtitleError(RuntimeError):
    """Foydalanuvchiga ko'rsatsa bo'ladigan xato."""


def _run(command, timeout=900):
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise SubtitleError("Video ishlash vaqti tugadi. Qisqaroq video yuboring.")
    if result.returncode:
        logger.error("%s xatosi: %s", command[0], (result.stderr or "")[-1800:])
        raise SubtitleError("Videoni qayta ishlashda xatolik yuz berdi.")
    return result


def _probe(path):
    """Davomiylik, ko'rsatiladigan o'lcham va audio codecni bir marta o'qiydi."""
    data = json.loads(_run([
        "ffprobe", "-v", "error", "-show_streams", "-show_format",
        "-of", "json", str(path)
    ], timeout=30).stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise SubtitleError("Faylda video topilmadi.")
    if not audio:
        raise SubtitleError("Videoda ovoz yo'q.")
    try:
        duration = float(data["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        raise SubtitleError("Video davomiyligini aniqlab bo'lmadi.")

    width, height = int(video.get("width") or 640), int(video.get("height") or 360)
    rotation = (video.get("tags") or {}).get("rotate", 0)
    for side in video.get("side_data_list") or []:
        rotation = side.get("rotation", rotation)
    if abs(int(float(rotation))) % 180 == 90:
        width, height = height, width
    # Kvadrat bo'lmagan pikselli videolar
    num, _, den = str(video.get("sample_aspect_ratio", "1:1")).partition(":")
    if num.isdigit() and den.isdigit() and int(num) and int(den):
        width = round(width * int(num) / int(den))
    return {"duration": duration, "width": width, "height": height,
            "audio_codec": audio.get("codec_name")}


def _value(item, key, default=None):
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


# ---------------------------------------------------------------- audio

def _prepare_audio(video_path, workdir, duration):
    """Audioni bir marta ajratadi va [(fayl, boshlanish_vaqti)] qaytaradi."""
    audio = os.path.join(workdir, "audio.mp3")
    command = ["ffmpeg", "-y", "-hide_banner", "-nostats", "-loglevel", "info",
               "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k"]
    long_audio = duration > CHUNK_SECONDS * 1.2
    if long_audio:
        command += ["-af", "silencedetect=noise=-32dB:d=0.35"]
    log = _run(command + [audio], timeout=max(300, int(duration / 4))).stderr
    if not os.path.exists(audio) or os.path.getsize(audio) == 0:
        raise SubtitleError("Videodan ovoz ajratib bo'lmadi.")
    if not long_audio:
        return [(audio, 0.0)]

    silences = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", log)]
    cuts = [0.0]
    while duration - cuts[-1] > CHUNK_SECONDS * 1.2:
        target = cuts[-1] + CHUNK_SECONDS
        near = [s for s in silences if abs(s - target) <= 30]
        cuts.append(min(near, key=lambda s: abs(s - target)) - 0.1 if near else target)
    cuts.append(duration)

    chunks = []
    for index, (start, end) in enumerate(zip(cuts, cuts[1:])):
        part = os.path.join(workdir, f"part{index:03}.mp3")
        _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.3f}",
              "-i", audio, "-t", f"{end - start:.3f}", "-c", "copy", part], timeout=120)
        chunks.append((part, start))
    return chunks


# ---------------------------------------------------------------- API

async def _with_retry(call, attempts=6):
    """429, 5xx va tarmoq xatolarida kutib qayta urinadi."""
    for attempt in range(attempts):
        try:
            return await call()
        except (APIStatusError, APIConnectionError) as error:
            status = getattr(error, "status_code", None)
            if status is not None and status != 429 and status < 500:
                raise
            try:
                wait = float(error.response.headers["retry-after"])
            except (AttributeError, KeyError, TypeError, ValueError):
                wait = min(2 ** attempt * 2, 30)
            if wait > 120:
                raise SubtitleError(
                    "Bepul AI limiti tugadi. Birozdan keyin (yoki ertaga) qayta urinib ko'ring."
                )
            if attempt == attempts - 1:
                raise SubtitleError("AI xizmati band. Birozdan keyin qayta urinib ko'ring.")
            await asyncio.sleep(wait + 0.5)


def _join_words(words):
    text = " ".join(w["text"] for w in words)
    return re.sub(r"\s+([,.!?…:;])", r"\1", text).strip()


def _phrases(words, max_chars=70, max_seconds=6.0, max_gap=0.7):
    """So'z vaqtlaridan gap/ibora bo'laklarini yasaydi (tinish belgisi, pauza, uzunlik)."""
    phrases, current = [], []

    def flush():
        if current:
            phrases.append({"start": current[0]["start"], "end": current[-1]["end"],
                            "text": _join_words(current)})
            current.clear()

    for word in words:
        if current and (
            word["start"] - current[-1]["end"] > max_gap
            or len(_join_words(current + [word])) > max_chars
            or word["end"] - current[0]["start"] > max_seconds
        ):
            flush()
        current.append(word)
        if re.search(r"[.!?…。！？]$", word["text"]):
            flush()
    flush()
    return phrases


def _words_from_result(result, offset):
    words = []
    segments = [s for s in (_value(result, "segments", None) or [])
                if str(_value(s, "text", "") or "").strip()]
    # Whisper segment matnida tinish belgilari bor, "words" ichida esa ko'pincha yo'q.
    timed = _value(result, "words", None) or []
    used = 0
    for segment in segments:
        start = float(_value(segment, "start", 0) or 0)
        end = max(start + 0.2, float(_value(segment, "end", 0) or 0))
        tokens = str(_value(segment, "text", "")).split()
        inside = []
        while used < len(timed) and float(_value(timed[used], "start", 0) or 0) < end - 0.01:
            inside.append(timed[used])
            used += 1
        if len(inside) == len(tokens):
            times = [(float(_value(w, "start", start)), float(_value(w, "end", end)))
                     for w in inside]
        else:  # mos kelmasa, segment vaqtini belgilar soniga qarab taqsimlaymiz
            total = sum(len(t) + 1 for t in tokens)
            cursor, times = start, []
            for token in tokens:
                step = (end - start) * (len(token) + 1) / total
                times.append((cursor, cursor + step))
                cursor += step
        words += [{"text": t, "start": a + offset, "end": max(a, b) + offset}
                  for t, (a, b) in zip(tokens, times)]
    return words


async def _transcribe(client, path, offset, limit):
    async with limit:
        data = await asyncio.to_thread(Path(path).read_bytes)

        async def call():
            return await client.audio.transcriptions.create(
                file=(os.path.basename(path), data),
                model=WHISPER_MODEL,
                response_format="verbose_json",
                timestamp_granularities=["word", "segment"],
                temperature=0,
            )

        result = await _with_retry(call)
    language = str(_value(result, "language", "") or "unknown")
    return language, _phrases(_words_from_result(result, offset))


def _is_uzbek(language):
    # ғ, қ, ҳ qozoq va tojik tillarida ham bor, shuning uchun Whisper natijasiga tayanamiz.
    return language.lower().replace("_", "-") in ("uz", "uzbek", "uz-latn", "uz-cyrl")


async def _translate_batch(client, texts, language, limit):
    done = {}
    async with limit:
        for _ in range(3):
            missing = [{"id": i, "text": t} for i, t in enumerate(texts) if i not in done]
            if not missing:
                break
            prompt = (
                f"Translate these consecutive subtitle lines from {language} into natural "
                "Uzbek (Latin script). Read them together for context, but keep one "
                "translation per id and keep it concise. Keep names and numbers. "
                'Reply with JSON: {"translations":[{"id":0,"text":"..."}]}\n'
                + json.dumps(missing, ensure_ascii=False)
            )

            async def call():
                extra = {"reasoning_effort": "none"} if "qwen" in TRANSLATION_MODEL else {}
                return await client.chat.completions.create(
                    model=TRANSLATION_MODEL,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.2,
                    response_format={"type": "json_object"},
                    max_completion_tokens=2500,
                    extra_body=extra or None,
                )

            response = await _with_retry(call)
            try:
                payload = json.loads(response.choices[0].message.content or "{}")
                for item in payload.get("translations", []):
                    number, text = int(item["id"]), str(item.get("text") or "").strip()
                    if 0 <= number < len(texts) and text:
                        done[number] = text
            except (ValueError, TypeError, KeyError, AttributeError):
                logger.warning("Tarjima JSON o'qilmadi, qayta uriniladi")
    if len(done) != len(texts):
        raise SubtitleError("Tarjima to'liq qaytmadi. Videoni qayta yuboring.")
    return [done[i] for i in range(len(texts))]


# ---------------------------------------------------------------- subtitr

def _layout(width, height):
    """Qisqa tomon = 288 birlik: vertikal videoda ham shrift mutanosib bo'ladi."""
    scale = 288 / max(1, min(width, height))
    play_x, play_y = round(width * scale), round(height * scale)
    line_chars = max(18, min(42, int((play_x - 32) / (FONT_SIZE * 0.55))))
    return play_x, play_y, line_chars


def _cues(phrases, texts, line_chars, duration):
    """Har bir bo'lak ko'pi bilan 2 qator; matn kesib tashlanmaydi."""
    cues = []
    for phrase, text in zip(phrases, texts):
        text = text.replace("ʻ", "'").replace("ʼ", "'").replace("‘", "'").replace("’", "'")
        lines = textwrap.wrap(" ".join(text.split()), line_chars, break_on_hyphens=False)
        blocks = [lines[i:i + 2] for i in range(0, len(lines), 2)]
        total = sum(len(" ".join(b)) for b in blocks) or 1
        cursor = phrase["start"]
        for block in blocks:
            end = cursor + (phrase["end"] - phrase["start"]) * len(" ".join(block)) / total
            cues.append([cursor, end, block])
            cursor = end
    cues.sort(key=lambda c: c[0])
    for index, cue in enumerate(cues):
        next_start = cues[index + 1][0] if index + 1 < len(cues) else duration
        # juda qisqa bo'lakni o'qishga ulgurish uchun cho'zamiz, lekin ustma-ust tushirmaymiz
        cue[1] = min(max(cue[1], cue[0] + 1.0), max(next_start, cue[0] + 0.1), duration)
    return [c for c in cues if c[1] > c[0]]


def _timestamp(seconds, ass=False):
    units = 100 if ass else 1000
    total = max(0, round(seconds * units))
    hours, total = divmod(total, 3600 * units)
    minutes, total = divmod(total, 60 * units)
    secs, fraction = divmod(total, units)
    if ass:
        return f"{hours}:{minutes:02}:{secs:02}.{fraction:02}"
    return f"{hours:02}:{minutes:02}:{secs:02},{fraction:03}"


def _write_subtitles(cues, srt_path, ass_path, style, play_x, play_y):
    with open(srt_path, "w", encoding="utf-8") as file:
        for number, (start, end, lines) in enumerate(cues, 1):
            file.write(f"{number}\n{_timestamp(start)} --> {_timestamp(end)}\n"
                       + "\n".join(lines) + "\n\n")
    s = STYLES.get(style, STYLES["white"])
    # BorderStyle=3 da fon rangi OutlineColour'dan olinadi
    outline_colour = s["back"] if s["border_style"] == "3" else "&H00000000"
    header = (
        f"[Script Info]\nScriptType: v4.00+\nPlayResX: {play_x}\nPlayResY: {play_y}\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, BackColour, "
        "Bold, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
        f"Style: Default,{FONT_NAME},{FONT_SIZE},{s['primary']},{outline_colour},"
        f"{s['back']},-1,{s['border_style']},{s['outline']},0,2,16,16,"
        f"{round(play_y * 0.07)}\n\n[Events]\nFormat: Layer, Start, End, Style, Text\n"
    )
    with open(ass_path, "w", encoding="utf-8") as file:
        file.write(header)
        for start, end, lines in cues:
            safe = [l.replace("\\", "/").replace("{", "(").replace("}", ")") for l in lines]
            file.write(f"Dialogue: 0,{_timestamp(start, True)},{_timestamp(end, True)},"
                       "Default," + "\\N".join(safe) + "\n")


def _burn(video_path, ass_path, output_path, info):
    """Subtitrni videoga bir o'tishda yozadi (720p gacha, audio mumkin bo'lsa nusxa)."""
    duration = info["duration"]
    budget = int(45 * 8192 / max(duration, 1))        # jami kbit/s
    copy_audio = info["audio_codec"] == "aac" and duration < 900
    audio_kbps = 128 if copy_audio else (96 if budget > 400 else 48)
    video_kbps = min(2500, budget - audio_kbps)
    short_side = 720 if video_kbps >= 700 else 480 if video_kbps >= 250 else 360
    scale = (f"scale=w='if(gt(iw,ih),-2,min(iw,{short_side}))':"
             f"h='if(gt(iw,ih),min(ih,{short_side}),-2)'")
    escaped = str(Path(ass_path).resolve()).replace("\\", "/").replace(":", "\\:")
    command = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", video_path,
        "-map", "0:v:0", "-map", "0:a:0",
        "-vf", f"{scale},scale=trunc(iw/2)*2:trunc(ih/2)*2,subtitles='{escaped}'",
        "-fpsmax", "30",
        "-c:v", "libx264", "-preset", "ultrafast" if duration > 900 else "veryfast",
        "-crf", "25", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps * 2}k",
        "-pix_fmt", "yuv420p",
    ]
    command += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", f"{audio_kbps}k"]
    command += ["-movflags", "+faststart", output_path]
    _run(command, timeout=max(600, int(duration * 3)))


def _mux_soft(video_path, srt_path, output_path):
    """Juda uzun videolar: qayta kodlamasdan subtitr trekini qo'shadi."""
    _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", video_path, "-i", srt_path,
        "-map", "0:v:0", "-map", "0:a:0", "-map", "1:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-c:s", "mov_text",
        "-metadata:s:s:0", "language=uzb", "-disposition:s:0", "default",
        "-movflags", "+faststart", output_path
    ], timeout=900)


async def process_video(video_path, output_video, output_srt, style="white", progress=None):
    """Natija: language, count, already_uzbek, style, soft."""
    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        raise SubtitleError("Subtitr xizmati sozlanmagan (GROQ_API_KEY yo'q).")
    video_path, output_video, output_srt = map(str, (video_path, output_video, output_srt))
    started = time.monotonic()

    async def report(text):
        logger.info("[%.1fs] %s", time.monotonic() - started, text)
        if progress:
            try:
                await progress(text)
            except Exception:
                logger.debug("progress xatosi", exc_info=True)

    info = await asyncio.to_thread(_probe, video_path)
    duration = info["duration"]
    if duration > MAX_DURATION_SECONDS:
        raise SubtitleError(f"Video {MAX_DURATION_SECONDS // 60} daqiqadan uzun.")

    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(video_path))) as workdir:
        await report("🎧 Ovoz ajratilmoqda...")
        chunks = await asyncio.to_thread(_prepare_audio, video_path, workdir, duration)

        async with AsyncGroq(api_key=api_key, timeout=180.0, max_retries=0) as client:
            async def gather(coroutines, label):
                tasks = [asyncio.ensure_future(c) for c in coroutines]
                try:
                    for number, task in enumerate(asyncio.as_completed(tasks), 1):
                        await task
                        await report(f"{label}: {number}/{len(tasks)}")
                    return [t.result() for t in tasks]
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

            await report("📝 Nutq aniqlanmoqda...")
            limit = asyncio.Semaphore(TRANSCRIBE_PARALLEL)
            results = await gather(
                [_transcribe(client, p, o, limit) for p, o in chunks], "📝 Nutq aniqlandi")

            phrases = [p for _, items in results for p in items]
            if not phrases:
                raise SubtitleError("Videoda aniqlanadigan nutq topilmadi.")
            texts = [p["text"] for p in phrases]

            # O'zbekcha qismlar tarjima qilinmaydi (aralash tilli videolar uchun ham)
            jobs, positions, offset = [], [], 0
            limit = asyncio.Semaphore(TRANSLATE_PARALLEL)
            for language, items in results:
                if not _is_uzbek(language):
                    for i in range(0, len(items), TRANSLATE_BATCH):
                        part = items[i:i + TRANSLATE_BATCH]
                        positions.append(offset + i)
                        jobs.append(_translate_batch(
                            client, [p["text"] for p in part], language, limit))
                offset += len(items)
            if jobs:
                await report("🌐 O'zbekchaga tarjima qilinmoqda...")
                for position, translated in zip(positions, await gather(jobs, "🌐 Tarjima")):
                    texts[position:position + len(translated)] = translated

        play_x, play_y, line_chars = _layout(info["width"], info["height"])
        cues = _cues(phrases, texts, line_chars, duration)
        ass_path = os.path.join(workdir, "subs.ass")
        _write_subtitles(cues, output_srt, ass_path, style, play_x, play_y)

        # 45 MB ichiga o'qiladigan sifatda sig'maydigan videoga doimiy subtitr yozilmaydi
        soft = 45 * 8192 / duration < 120
        await report("🎬 Subtitr videoga joylanmoqda...")
        if soft:
            await asyncio.to_thread(_mux_soft, video_path, output_srt, output_video)
        else:
            await asyncio.to_thread(_burn, video_path, ass_path, output_video, info)

    if not os.path.exists(output_video) or os.path.getsize(output_video) == 0:
        raise SubtitleError("Subtitrli video yaratilmadi.")
    if os.path.getsize(output_video) > MAX_TELEGRAM_OUTPUT_BYTES:
        raise SubtitleError("Tayyor video Telegram limitidan katta. Qisqaroq video yuboring.")

    language = results[0][0]
    logger.info("Subtitr tayyor: %.1fs (video %.1fs)", time.monotonic() - started, duration)
    return {
        "language": language,
        "count": len(cues),
        "already_uzbek": all(_is_uzbek(l) for l, _ in results),
        "style": STYLES.get(style, STYLES["white"])["label"],
        "soft": soft,
    }
