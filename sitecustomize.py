"""Automatic language-aware Edge TTS voice selection for MatnOvozBot."""
import asyncio
import logging
import re

logger = logging.getLogger("matnvoz.multilingual_tts")

try:
    import edge_tts
    from langdetect import detect, DetectorFactory

    DetectorFactory.seed = 0
    _OriginalCommunicate = edge_tts.Communicate
    _voices_cache = None
    _voices_lock = asyncio.Lock()

    def _script_language(text):
        if re.search(r"[\uAC00-\uD7AF]", text):
            return "ko"
        if re.search(r"[\u3040-\u30FF]", text):
            return "ja"
        if re.search(r"[\u4E00-\u9FFF]", text):
            return "zh"
        if re.search(r"[\u0600-\u06FF]", text):
            return "ar"
        if re.search(r"[\u0590-\u05FF]", text):
            return "he"
        if re.search(r"[\u0E00-\u0E7F]", text):
            return "th"
        if re.search(r"[\u0900-\u097F]", text):
            return "hi"
        if re.search(r"[\u0370-\u03FF]", text):
            return "el"
        if re.search(r"[ўқғҳЎҚҒҲ]", text):
            return "uz"
        lowered = text.lower()
        if any(token in lowered for token in ("o'z", "g'", "o‘", "g‘", "oʻ", "gʻ")):
            return "uz"
        return None

    def _detect_language(text):
        script = _script_language(text)
        if script:
            return script
        try:
            return detect(text).lower().replace("_", "-").split("-")[0]
        except Exception:
            return None

    async def _get_voices():
        global _voices_cache
        if _voices_cache is not None:
            return _voices_cache
        async with _voices_lock:
            if _voices_cache is None:
                _voices_cache = await edge_tts.list_voices()
        return _voices_cache

    def _voice_gender(voices, voice_name):
        for item in voices:
            if item.get("ShortName") == voice_name:
                return item.get("Gender")
        return None

    def _choose_voice(voices, language, preferred_gender, original_voice):
        candidates = [
            item for item in voices
            if item.get("Locale", "").lower().split("-")[0] == language
        ]
        if not candidates and language == "zh":
            candidates = [
                item for item in voices
                if item.get("Locale", "").lower().startswith("zh-")
            ]
        if not candidates:
            candidates = [
                item for item in voices
                if item.get("Locale", "").lower().startswith("en-")
            ]
        if not candidates:
            return original_voice
        if preferred_gender:
            matches = [
                item for item in candidates
                if item.get("Gender", "").lower() == preferred_gender.lower()
            ]
            if matches:
                candidates = matches
        neural = [item for item in candidates if "Neural" in item.get("ShortName", "")]
        return (neural or candidates)[0].get("ShortName", original_voice)

    class _LanguageAwareCommunicate:
        def __init__(self, *args, **kwargs):
            self._args = args
            self._kwargs = kwargs
            self._text = kwargs.get("text", args[0] if args else "")
            self._original_voice = kwargs.get("voice", args[1] if len(args) > 1 else None)

        async def save(self, *args, **kwargs):
            language = _detect_language(str(self._text or ""))
            try:
                voices = await _get_voices()
                gender = _voice_gender(voices, self._original_voice)
                selected = (
                    _choose_voice(voices, language, gender, self._original_voice)
                    if language else self._original_voice
                )
                call_kwargs = dict(self._kwargs)
                call_args = list(self._args)
                if "voice" in call_kwargs:
                    call_kwargs["voice"] = selected
                elif len(call_args) > 1:
                    call_args[1] = selected
                else:
                    call_kwargs["voice"] = selected
                logger.info("TTS detected_language=%s selected_voice=%s", language, selected)
                communicate = _OriginalCommunicate(*call_args, **call_kwargs)
                return await communicate.save(*args, **kwargs)
            except Exception:
                logger.exception("Multilingual voice selection failed; using original voice")
                communicate = _OriginalCommunicate(*self._args, **self._kwargs)
                return await communicate.save(*args, **kwargs)

    edge_tts.Communicate = _LanguageAwareCommunicate
    logger.info("MatnOvozBot multilingual TTS enabled")
except Exception:
    logger.exception("Could not initialize multilingual TTS; default Edge TTS remains active")
