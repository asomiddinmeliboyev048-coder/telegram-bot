"""Language detection and native-language voice selection for Edge TTS."""
import asyncio
import logging
import re
import unicodedata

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

# Uzbek Latin and English share the same basic alphabet. These lexical signals
# are therefore checked BEFORE langdetect, which often labels short Uzbek text
# as English, Indonesian, or Turkish.
_UZ_STRONG_WORDS = {
    "salom", "assalomu", "alaykum", "rahmat", "iltimos", "qanday", "qandaysan",
    "qalaysan", "yaxshimisiz", "yaxshiman", "xayr", "kechirasiz", "uzr",
    "bugun", "ertaga", "kecha", "hozir", "nega", "qachon", "qayerda",
    "qayerdan", "qayerga", "nima", "nimaga", "kim", "qaysi", "qancha",
    "bo'ladi", "bo'ldi", "bo'lyapti", "bo'lmaydi", "bo'lsa", "bo'lishi",
    "o'zbek", "o'zbekiston", "o'zbekcha", "o'zbekman", "o'qish", "o'qiyapman",
    "g'oya", "g'alati", "to'g'ri", "yo'q", "haqiqatan", "albatta",
    "iltimos", "marhamat", "tushundim", "tushunmadim", "bilmayman",
    "gaplashamiz", "ko'rishamiz", "yuboring", "ayting", "qiling", "sevaman", "sog'indim",
}
_UZ_COMMON_WORDS = {
    "men", "sen", "siz", "u", "biz", "ular", "bu", "shu", "o'sha",
    "va", "ham", "yoki", "lekin", "ammo", "uchun", "bilan", "haqida",
    "kerak", "mumkin", "emas", "bor", "yo'q", "edi", "ekan", "bo'lsa",
    "juda", "ko'p", "kam", "yangi", "katta", "kichik", "yaxshi", "yomon",
    "endi", "yana", "faqat", "barcha", "hamma", "har", "bir", "qilib",
    "qilgan", "qilaman", "qilamiz", "qilsa", "olaman", "olamiz", "bering",
    "beradi", "keladi", "ketadi", "bo'ladi", "emasman", "menga", "senga",
    "sizga", "seni", "sizni", "bizni", "menda", "senda", "undan", "bunga", "shuning", "chunki", "agar", "oldin",
    "keyin", "ichida", "ustida", "orqali", "bugungi", "ertangi",
}
_UZ_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʻ": "'", "ʼ": "'", "`": "'"})


def _looks_like_uzbek_latin(text):
    """Return True only when Uzbek lexical evidence is stronger than a guess."""
    normalized = unicodedata.normalize("NFKC", text).lower().translate(_UZ_APOSTROPHES)
    # Apostrophe-bearing Uzbek letters/words are especially strong evidence.
    if re.search(r"\b(?:o|g)'[a-z]+", normalized):
        return True

    words = re.findall(r"[a-z]+(?:'[a-z]+)?", normalized)
    if not words:
        return False

    strong_hits = sum(word in _UZ_STRONG_WORDS for word in words)
    common_hits = sum(word in _UZ_COMMON_WORDS for word in words)
    # A distinctive Uzbek word is enough for short messages ("Salom!").
    # Otherwise require several Uzbek function/content words to avoid treating
    # ordinary English sentences as Uzbek just because of a coincidental token.
    if strong_hits:
        return True
    return common_hits >= 2 and common_hits / len(words) >= 0.25


def detect_language(text):
    """Detect language from writing system, Uzbek lexical clues, then statistics."""
    text = (text or "").strip()
    if not text:
        return None

    # Uzbek Cyrillic has letters that distinguish it from Russian.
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

    lowered = text.lower().translate(_UZ_APOSTROPHES)
    if _looks_like_uzbek_latin(lowered):
        return "uz"

    try:
        detected = detect(text).lower().replace("_", "-").split("-")[0]
        return detected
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
