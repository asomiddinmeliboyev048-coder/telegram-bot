"""Language detection and native-language voice selection for Edge TTS."""
import asyncio
import logging
import re
from langdetect import DetectorFactory, detect

DetectorFactory.seed = 0
logger = logging.getLogger("matnvoz.multilingual_tts")
_VOICE_CACHE = None
_VOICE_CACHE_LOCK = asyncio.Lock()

_SCRIPT_PATTERNS = (
    (r"[\uAC00-\uD7AF]", "ko"), (r"[\u3040-\u30FF]", "ja"),
    (r"[\u4E00-\u9FFF]", "zh"), (r"[\u0600-\u06FF]", "ar"),
    (r"[\u0590-\u05FF]", "he"), (r"[\u0E00-\u0E7F]", "th"),
    (r"[\u0900-\u097F]", "hi"), (r"[\u0980-\u09FF]", "bn"),
    (r"[\u0A00-\u0A7F]", "pa"), (r"[\u0A80-\u0AFF]", "gu"),
    (r"[\u0B00-\u0B7F]", "or"), (r"[\u0B80-\u0BFF]", "ta"),
    (r"[\u0C00-\u0C7F]", "te"), (r"[\u0C80-\u0CFF]", "kn"),
    (r"[\u0D00-\u0D7F]", "ml"), (r"[\u0D80-\u0DFF]", "si"),
    (r"[\u0E80-\u0EFF]", "lo"), (r"[\u1000-\u109F]", "my"),
    (r"[\u1780-\u17FF]", "km"), (r"[\u0370-\u03FF]", "el"),
    (r"[\u0400-\u052F]", "ru"), (r"[\u0530-\u058F]", "hy"),
    (r"[\u10A0-\u10FF]", "ka"), (r"[\u1200-\u137F]", "am"),
)

def detect_language(text):
    """Detect language from writing system first, then statistical detection."""
    text = (text or "").strip()
    if not text:
        return None
    if re.search(r"[ўқғҳЎҚҒҲ]", text):
        return "uz"
    for pattern, language in _SCRIPT_PATTERNS:
        if re.search(pattern, text):
            if language == "zh":
                try:
                    return "ja" if detect(text) == "ja" else "zh"
                except Exception:
                    return "zh"
            if language in ("ru", "ar", "hi", "bn", "pa"):
                try:
                    detected = detect(text)
                    if detected in ("uk", "bg", "mk", "sr", "be", "fa", "ur", "ps", "mr", "ne"):
                        return detected
                except Exception:
                    pass
            return language
    lowered = text.lower()
    if any(marker in lowered for marker in ("o'z", "g'", "o‘", "g‘", "oʻ", "gʻ")):
        return "uz"
    uzbek_words = {"salom", "qalaysan", "qandaysan", "rahmat", "iltimos", "bugun", "ertaga", "yaxshi", "qanday", "nima", "uchun", "kerak", "bo'ldi", "bo‘ladi", "men", "siz", "biz", "bilan"}
    words = set(re.findall(r"[a-zA-Zʻ’']+", lowered))
    if len(words & uzbek_words) >= 2 or bool(words & {"qalaysan", "qandaysan", "rahmat", "ertaga", "iltimos"}):
        return "uz"
    try:
        return detect(text).lower().replace("_", "-").split("-")[0]
    except Exception:
        return None

async def select_native_voice(edge_tts_module, text, preferred_voice):
    """Choose an available voice matching the text language and requested gender."""
    language = detect_language(text)
    if not language:
        logger.warning("TTS language not detected; keeping selected voice")
        return preferred_voice, None

    global _VOICE_CACHE
    if _VOICE_CACHE is None:
        async with _VOICE_CACHE_LOCK:
            if _VOICE_CACHE is None:
                _VOICE_CACHE = await edge_tts_module.list_voices()
    voices = _VOICE_CACHE
    candidates = [
        item for item in voices
        if item.get("Locale", "").lower().split("-")[0] == language
    ]
    if not candidates:
        logger.warning("No native Edge TTS voice for language=%s; keeping %s", language, preferred_voice)
        return preferred_voice, language

    preferred_gender = next(
        (item.get("Gender") for item in voices if item.get("ShortName") == preferred_voice),
        None
    )
    if preferred_gender:
        same_gender = [
            item for item in candidates
            if item.get("Gender", "").lower() == preferred_gender.lower()
        ]
        if same_gender:
            candidates = same_gender
    neural = [item for item in candidates if "Neural" in item.get("ShortName", "")]
    selected = (neural or candidates)[0].get("ShortName", preferred_voice)
    logger.info("TTS language=%s native_voice=%s", language, selected)
    return selected, language
