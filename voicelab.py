"""Isolated VoiceLab provider with atomic two-generation free trial accounting."""
import asyncio, json, logging, os, shutil, sqlite3, uuid
from pathlib import Path
from urllib.parse import urljoin
import aiohttp

log = logging.getLogger("matnvoz.voicelab")
BASE = "https://api.voicelab.uz"
TRIAL_LIMIT = 2
_catalog = None
_voices = {}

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
        row = conn.execute("SELECT used,pending FROM voicelab_trial_usage WHERE user_id=?",(int(uid),)).fetchone()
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
            (int(uid),used,json.dumps(pending)))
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

async def synthesize(text, voice_type, output_mp3):
    global _catalog
    key = (os.getenv("VOICELAB_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("VOICELAB_API_KEY missing")
    from multilingual_tts import detect_language
    language = detect_language(text) or "uz"
    headers = {"Authorization": f"Bearer {key}"}
    timeout = aiohttp.ClientTimeout(total=220, connect=15)
    wav_path = str(Path(output_mp3).with_suffix(".voicelab.wav"))
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            if _catalog is None:
                _, raw = await _request(session, "GET", f"{BASE}/v1/tts/languages", headers)
                _catalog = json.loads(raw.decode("utf-8"))
            if language not in {x.get("code") for x in _catalog.get("data", [])}:
                raise RuntimeError(f"Unsupported VoiceLab language: {language}")
            models = [m for m in _catalog.get("models", []) if language in (m.get("languages") or [])]
            if not models:
                raise RuntimeError(f"No VoiceLab model for {language}")
            model = next((m for m in models if m.get("id") == "lison-v2"), models[0])
            model_id = model["id"]
            cache_key = (language, model_id, voice_type in ("male", "venom"))
            voice_id = _voices.get(cache_key)
            if not voice_id:
                _, raw = await _request(session, "GET",
                    f"{BASE}/v1/voices?language={language}&model_id={model_id}&page_size=100", headers)
                voices = json.loads(raw.decode("utf-8")).get("data") or []
                if not voices:
                    raise RuntimeError(f"No VoiceLab voices for {language}")
                male = voice_type in ("male", "venom")
                words = ("male", "man", "erkak", "sardor") if male else ("female", "woman", "ayol", "madina")
                def score(v):
                    desc = " ".join(str(v.get(k,"")) for k in ("display_name","description","short_description")).lower()
                    return sum(w in desc for w in words)
                voice_id = max(voices, key=score)["id"]
                _voices[cache_key] = voice_id
            payload = {"text": text, "language": language, "voice_id": voice_id,
                       "model_id": model_id, "speed": 1, "use_cache": True}
            req_headers = {**headers, "Content-Type": "application/json", "Idempotency-Key": uuid.uuid4().hex}
            status, raw = await _request(session, "POST", f"{BASE}/v1/tts", req_headers, json=payload)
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
        with open(wav_path, "wb") as f:
            f.write(audio)
        proc = await asyncio.create_subprocess_exec(
            shutil.which("ffmpeg") or "ffmpeg", "-y", "-i", wav_path,
            "-codec:a", "libmp3lame", "-q:a", "3", output_mp3,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode:
            raise RuntimeError("VoiceLab WAV-to-MP3 conversion failed: " + err.decode("utf-8","replace")[-300:])
        if not os.path.exists(output_mp3) or os.path.getsize(output_mp3) < 100:
            raise RuntimeError("VoiceLab MP3 is empty")
        return True
    finally:
        try:
            if os.path.exists(wav_path):
                os.remove(wav_path)
        except OSError:
            pass
