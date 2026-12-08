"""VoiceLab provider with language-aware gender matching and atomic free-trial accounting."""
import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from urllib.parse import urlencode, urljoin

import aiohttp

log = logging.getLogger("matnvoz.voicelab")
BASE = "https://api.voicelab.uz"
TRIAL_LIMIT = 2
_catalog = None
_voices = {}

# Funny and Venom are effects applied by main.py after synthesis.
# Their base voices therefore match the existing Edge TTS choices.
VOICE_GENDER = {"male": "male", "female": "female", "funny": "female", "venom": "male"}
GENDER_TERMS = {
    "male": (
        "male", "man", "masculine", "boy", "erkak", "sardor",
        "муж", "мужской", "мужчина", "мужской голос"
    ),
    "female": (
        "female", "woman", "feminine", "girl", "ayol", "madina",
        "жен", "женский", "женщина", "женский голос"
    ),
}


def _db():
    import database
    return database


def _ref(uid):
    db = _db()
    if getattr(db, "FIREBASE_AVAILABLE", False) and getattr(db, "firebase_initialized", False):
        return db.firebase_db.reference(f"voicelab_trial_usage/{int(uid)}")
    return None


def _sqlite_change(uid, token, action):
    db = _db()
    conn = db.get_connection()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS voicelab_trial_usage (
            user_id INTEGER PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0,
            pending TEXT NOT NULL DEFAULT '[]')""")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT used,pending FROM voicelab_trial_usage WHERE user_id=?", (int(uid),)
        ).fetchone()
        used, pending = (row[0], json.loads(row[1])) if row else (0, [])
        if action == "reserve":
            if used + len(pending) >= TRIAL_LIMIT:
                conn.rollback()
                return False
            pending.append(token)
        elif token in pending:
            pending.remove(token)
            if action == "commit":
                used += 1
        conn.execute("""INSERT INTO voicelab_trial_usage(user_id,used,pending) VALUES(?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET used=excluded.used,pending=excluded.pending""",
            (int(uid), used, json.dumps(pending)))
        conn.commit()
        return True
    finally:
        conn.close()


def reserve_trial(uid):
    token = uuid.uuid4().hex
    ref = _ref(uid)
    if ref is None:
        return token if _sqlite_change(uid, token, "reserve") else None

    def mutate(data):
        data = data or {}
        pending = data.get("pending") or {}
        if int(data.get("used", 0)) + len(pending) < TRIAL_LIMIT:
            pending[token] = True
            data["pending"] = pending
        return data

    result = ref.transaction(mutate) or {}
    return token if token in (result.get("pending") or {}) else None


def _finish_trial(uid, token, commit):
    ref = _ref(uid)
    if ref is None:
        _sqlite_change(uid, token, "commit" if commit else "release")
        return

    def mutate(data):
        data = data or {}
        pending = data.get("pending") or {}
        if token in pending:
            pending.pop(token, None)
            data["pending"] = pending
            if commit:
                data["used"] = int(data.get("used", 0)) + 1
        return data

    ref.transaction(mutate)


def commit_trial(uid, token):
    _finish_trial(uid, token, True)


def release_trial(uid, token):
    _finish_trial(uid, token, False)


async def _request(session, method, url, headers, **kwargs):
    async with session.request(method, url, headers=headers, **kwargs) as res:
        body = await res.read()
        if res.status >= 400:
            try:
                data = json.loads(body.decode("utf-8", "replace"))
                err = data.get("error", {}).get("code") or data.get("error", {}).get("message")
            except Exception:
                err = None
            raise RuntimeError(f"VoiceLab HTTP {res.status}: {err or 'request failed'}")
        return res.status, body


def _voice_gender(voice):
    """Read gender hints from the provider's public voice metadata."""
    fields = (
        "gender", "voice_gender", "sex", "display_name",
        "name", "description", "short_description", "tags"
    )
    parts = []
    for field in fields:
        value = voice.get(field, "")
        if isinstance(value, (list, tuple)):
            value = " ".join(map(str, value))
        parts.append(str(value))
    metadata = " ".join(parts).casefold()
    # Whole-word matching matters: "male" is contained inside "female",
    # and "man" is contained inside "woman".
    scores = {
        gender: sum(
            bool(re.search(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])", metadata))
            for term in terms
        )
        for gender, terms in GENDER_TERMS.items()
    }
    if scores["male"] == scores["female"] == 0 or scores["male"] == scores["female"]:
        return None
    return max(scores, key=scores.get)


def _select_voice(voices, gender):
    ranked = [(voice, _voice_gender(voice)) for voice in voices]
    matching = [voice for voice, detected in ranked if detected == gender]
    if not matching:
        raise RuntimeError(f"VoiceLab katalogida {gender} ovoz aniqlanmadi")
    return matching[0]["id"]


async def synthesize(text, voice_type, output_mp3):
    global _catalog
    key = (os.getenv("VOICELAB_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("VOICELAB_API_KEY missing")

    from multilingual_tts import detect_language
    language = detect_language(text)
    if not language:
        raise RuntimeError("Matn tilini aniqlab bo'lmadi")

    gender = VOICE_GENDER.get(voice_type, "female")
    headers = {"Authorization": f"Bearer {key}"}
    timeout = aiohttp.ClientTimeout(total=220, connect=15)
    wav_path = str(Path(output_mp3).with_suffix(".voicelab.wav"))

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if _catalog is None:
                _, raw = await _request(session, "GET", f"{BASE}/v1/tts/languages", headers)
                _catalog = json.loads(raw.decode("utf-8"))

            language_codes = {
                item.get("code") for item in (_catalog.get("data") or [])
                if isinstance(item, dict) and item.get("code")
            }
            # Prefer exact detector result; tolerate locale-shaped codes if catalog uses them.
            if language not in language_codes:
                base_language = language.split("-", 1)[0]
                language = next(
                    (code for code in language_codes if code.split("-", 1)[0] == base_language),
                    None
                )
            if not language:
                raise RuntimeError("Bu til VoiceLab katalogida mavjud emas")

            models = [
                model for model in (_catalog.get("models") or [])
                if language in (model.get("languages") or [])
            ]
            if not models:
                raise RuntimeError(f"VoiceLab modelida {language} tili mavjud emas")
            model = next((item for item in models if item.get("id") == "lison-v2"), models[0])
            model_id = model["id"]

            cache_key = (language, model_id, gender)
            voice_id = _voices.get(cache_key)
            if not voice_id:
                params = urlencode({"language": language, "model_id": model_id, "page_size": 100})
                _, raw = await _request(
                    session, "GET", f"{BASE}/v1/voices?{params}", headers
                )
                voices = json.loads(raw.decode("utf-8")).get("data") or []
                if not voices:
                    raise RuntimeError(f"{language} tilida VoiceLab ovozi mavjud emas")
                voice_id = _select_voice(voices, gender)
                _voices[cache_key] = voice_id

            payload = {
                "text": text,
                "language": language,
                "voice_id": voice_id,
                "model_id": model_id,
                "speed": 1,
                "use_cache": True,
            }
            req_headers = {
                **headers,
                "Content-Type": "application/json",
                "Idempotency-Key": uuid.uuid4().hex,
            }
            status, raw = await _request(
                session, "POST", f"{BASE}/v1/tts", req_headers, json=payload
            )
            if status == 200:
                audio = raw
            elif status == 202:
                job = json.loads(raw.decode("utf-8"))
                status_url = urljoin(BASE, job.get("status_url", ""))
                if not status_url.startswith(BASE + "/"):
                    raise RuntimeError("Invalid VoiceLab status URL")
                audio_url = None
                for _ in range(150):
                    await asyncio.sleep(1)
                    _, job_raw = await _request(session, "GET", status_url, headers)
                    state = json.loads(job_raw.decode("utf-8"))
                    if state.get("status") == "completed":
                        audio_url = state.get("audio_url")
                        break
                    if state.get("status") == "failed":
                        raise RuntimeError("VoiceLab generation failed")
                if not audio_url:
                    raise RuntimeError("VoiceLab generation timed out")
                async with session.get(audio_url) as res:
                    if res.status >= 400:
                        raise RuntimeError(f"VoiceLab audio download HTTP {res.status}")
                    audio = await res.read()
            else:
                raise RuntimeError(f"Unexpected VoiceLab status: {status}")

        if not audio or len(audio) < 100:
            raise RuntimeError("VoiceLab returned empty audio")
        with open(wav_path, "wb") as audio_file:
            audio_file.write(audio)

        proc = await asyncio.create_subprocess_exec(
            shutil.which("ffmpeg") or "ffmpeg", "-y", "-i", wav_path,
            "-codec:a", "libmp3lame", "-q:a", "3", output_mp3,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode:
            raise RuntimeError(
                "VoiceLab WAV-to-MP3 conversion failed: "
                + err.decode("utf-8", "replace")[-300:]
            )
        if not os.path.exists(output_mp3) or os.path.getsize(output_mp3) < 100:
            raise RuntimeError("VoiceLab MP3 is empty")
        return True
    finally:
        try:
            if os.path.exists(wav_path):
                os.remove(wav_path)
        except OSError:
            pass
