# ================= IMMEDIATE DEBUG =================
print("DEBUG: Kod o'qilmoqda...")

# ================= IMPORTS =================
import asyncio
import base64
import os
import subprocess
import logging
import tempfile
import time
import sys
import sqlite3
import uuid
import html
import random
import shutil
from pathlib import Path
from functools import wraps

from dotenv import load_dotenv
from telebot import types
from telebot.async_telebot import AsyncTeleBot

# Premium tizimi (alohida modul: premium.py)
import premium
import referral
import voicelab

# Database import
from database import (
    add_user, get_all_users, get_users_count, export_users_to_txt, get_user_stats,
    firebase_save_user, firebase_get_user_count, firebase_user_exists, FIREBASE_AVAILABLE, 
    get_all_user_ids_combined
)

# Lazy imports - loaded only when needed
yt_dlp = None
edge_tts = None

# ================= FAST STARTUP =================
load_dotenv()
import video_subtitles
print("DEBUG: Environment yuklandi...")

logging.basicConfig(
    level=logging.INFO,
    format='%(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# ================= CONFIG =================
BOT_TOKEN = os.getenv("BOT_TOKEN")

CHANNEL = int(os.getenv("CHANNEL_ID", "-1003877967882"))
OWNER_ID = int(os.getenv("OWNER_ID", "7171330738"))

# ================= REKLAMA (PROMO) =================
PROMO_URL = "https://zikra01.vercel.app"
# Har bir so'rovdan keyin natija tagida faqat qisqa yozuv (bosilsa havola ochiladi)
PROMO_HTML = f'🔗 <a href="{PROMO_URL}">Bepul bilim ol</a>'
# Uzun tavsif — faqat /start da, tagida havola tugmasi bilan chiqadi
PROMO_LONG = (
    "🎓 <b>Zikra</b> — bilimlaringizni o'zaro bepul almashing!\n\n"
    "Qurilmangizga o'rnatib oling, ro'yxatdan o'tib kerakli maydonlarni to'ldiring "
    "va ko'nikmalaringizni bepul almashing: <i>sen menga o'rgat, men senga o'rgataman.</i>"
)
CIRCLE_SIZE = 320

# Use Render disk or system temp
# Alohida papka: tozalash funksiyasi boshqa tizim fayllariga tegmasligi uchun
TEMP_DIR = os.path.join(os.getenv("RENDER_DISK_PATH", tempfile.gettempdir()), "tgbot_tmp")
os.makedirs(TEMP_DIR, exist_ok=True)
logger.info(f"Using temp dir: {TEMP_DIR}")

# ================= BOT INSTANCE (GLOBAL) =================
# Bot faqat bir marta, global darajada yaratiladi
bot = AsyncTeleBot(BOT_TOKEN) if BOT_TOKEN else None

# ================= SEMAPHORES =================
video_semaphore = asyncio.Semaphore(2)
music_semaphore = asyncio.Semaphore(5)
circle_semaphore = asyncio.Semaphore(1)
subtitle_semaphore = asyncio.Semaphore(1)  # subtitr CPU'ni ko'p oladi

# Video processing queue
video_queue = asyncio.Queue(maxsize=10)

# ================= STATE =================
user_state = {}
user_voice = {}
active_tasks = {}
subtitle_styles = {}

# ================= LAZY LOAD =================
def load_edge_tts():
    """Faqat edge_tts ni yuklaydi (yt_dlp xatosi TTS ni buzmasligi uchun)"""
    global edge_tts
    if edge_tts is None:
        import edge_tts as et
        edge_tts = et
    return edge_tts

def lazy_load_modules():
    global yt_dlp, edge_tts
    if yt_dlp is None:
        import yt_dlp as yd
        yt_dlp = yd
    if edge_tts is None:
        import edge_tts as et
        edge_tts = et
    return yt_dlp, edge_tts

# ================= O'ZBEKCHA XATOLIKLAR =================
def friendly_telegram_error(error, operation=""):
    """Telegram va media xatolarini foydalanuvchiga sodda o'zbekcha tushuntiradi."""
    detail = str(error).lower()
    op = str(operation).lower()

    # Telegram fayl hajmi cheklovi: get_file/download_file va send_* limitlari farq qiladi.
    if any(x in detail for x in (
        "file is too big", "file is too large", "entity_too_large",
        "request entity too large", "file_part_size"
    )):
        if any(x in op for x in ("download", "get_file", "yuklab olish", "video yuklash")):
            return (
                "❌ <b>Videoni yuklab bo'lmadi.</b>\n\n"
                "📦 <b>Sabab:</b> Fayl Telegram botlari uchun yuklab olish cheklovidan katta "
                "(odatda 20 MB).\n\n"
                "💡 <b>Yechim:</b> Videoni 20 MB dan kichikroq qilib siqing yoki qisqaroq video yuboring."
            )
        return (
            "❌ <b>Faylni Telegram'ga yuborib bo'lmadi.</b>\n\n"
            "📦 <b>Sabab:</b> Tayyor fayl Telegram botlari uchun yuborish hajmi cheklovidan katta "
            "(odatda 50 MB).\n\n"
            "💡 <b>Yechim:</b> Faylni siqing yoki qisqaroq/kichikroq fayl bilan qayta urinib ko'ring."
        )
    if "too many requests" in detail or "retry after" in detail:
        return "⏳ <b>So'rovlar juda ko'p.</b> Telegram vaqtinchalik cheklov qo'ydi. 1-2 daqiqa kutib, qayta urinib ko'ring."
    if "bot was blocked by the user" in detail or "user is deactivated" in detail:
        return "⚠️ <b>Xabar yuborilmadi.</b> Qabul qiluvchi botni bloklagan yoki akkaunti faol emas."
    if "chat not found" in detail:
        return "⚠️ <b>Suhbat topilmadi.</b> Botni qayta ochib, /start buyrug'ini yuboring."
    if "message is not modified" in detail:
        return "ℹ️ Xabarda o'zgarish yo'q."
    if "message is too long" in detail:
        return "⚠️ <b>Matn juda uzun.</b> Iltimos, qisqaroq matn yuboring."
    if "can't parse entities" in detail or "parse entities" in detail:
        return "⚠️ <b>Matn formatida xatolik.</b> Maxsus belgilar yoki HTML formatini tekshirib, qayta urinib ko'ring."
    if "wrong file identifier" in detail or "file_id_invalid" in detail:
        return "⚠️ <b>Faylni topib bo'lmadi.</b> Iltimos, faylni qaytadan yuboring."
    if "forbidden" in detail or "not enough rights" in detail:
        return "⚠️ <b>Ruxsat yetarli emas.</b> Botga ushbu amalni bajarish uchun kerakli huquq berilmagan."
    if any(x in detail for x in ("connection", "network", "timed out", "timeout")):
        return "🌐 <b>Aloqa uzildi.</b> Internet yoki server bilan bog'lanishda vaqtinchalik muammo yuz berdi. Birozdan keyin qayta urinib ko'ring."

    logger.error("Telegram/API xatoligi (%s): %s", operation or "noma'lum amal", error)
    return (
        "❌ <b>Amalni bajarib bo'lmadi.</b>\n\n"
        "Kutilmagan texnik muammo yuz berdi. Iltimos, birozdan keyin qayta urinib ko'ring. "
        "Muammo davom etsa, bot administratoriga xabar bering."
    )

# ================= ASYNC HELPER =================
async def run_in_thread(func, *args, **kwargs):
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except AttributeError:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: func(*args, **kwargs))

# ================= CLEANUP =================
async def periodic_temp_cleanup():
    while True:
        try:
            await asyncio.sleep(300)
            cleaned = 0
            total_size = 0
            cutoff_time = time.time() - 600
            for file in Path(TEMP_DIR).glob("*"):
                try:
                    if file.is_file():
                        file_time = file.stat().st_mtime
                        file_size = file.stat().st_size
                        if file_time < cutoff_time:
                            file.unlink()
                            cleaned += 1
                        else:
                            total_size += file_size
                except Exception:
                    pass
            if cleaned > 0:
                logger.info(f"Cleaned {cleaned} old temp files")
            if total_size > 100 * 1024 * 1024:
                logger.warning(f"Temp dir large: {total_size / 1024 / 1024:.1f}MB")
        except Exception as e:
            logger.error(f"Cleanup error: {e}")

async def background_cleanup(file_path, delay=5):
    await asyncio.sleep(delay)
    safe_remove(file_path)

def cleanup_temp_files(cid):
    patterns = [f"{cid}.*", f"{cid}_*", f"music_{cid}_*"]
    for pattern in patterns:
        for file in Path(TEMP_DIR).glob(pattern):
            try:
                file.unlink()
            except Exception:
                pass

def safe_remove(filepath):
    try:
        if filepath and os.path.exists(filepath):
            os.remove(filepath)
    except Exception:
        pass

async def safe_edit(text, cid, msg_id, **kwargs):
    """Xabarni tahrirlash; xato bo'lsa (masalan 'message is not modified') jim o'tadi"""
    try:
        await bot.edit_message_text(text, cid, msg_id, **kwargs)
    except Exception as e:
        logger.debug(f"safe_edit ignored: {e}")

# ================= PROMO HELPERS =================
async def promo_for(user_id):
    """Premium (va admin) foydalanuvchiga reklama chiqmaydi, qolganlarga qisqa havola qaytaradi."""
    try:
        if await run_in_thread(premium.is_premium, user_id):
            return ""
    except Exception as e:
        logger.error(f"promo_for error: {e}")
    return PROMO_HTML

def promo_kb():
    """Havola tugmasi: bosilganda Telegram 'Open this link?' oynasini ochadi."""
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔗 Bepul bilim ol", url=PROMO_URL))
    return kb

# ================= FLASK HEALTH CHECK =================
def run_flask_server():
    try:
        from flask import Flask
        from threading import Thread
        app = Flask(__name__)

        @app.route('/')
        def home():
            return "Bot is running!"

        port = int(os.environ.get('PORT', 10000))

        def run():
            app.run(host='0.0.0.0', port=port, threaded=True, debug=False)

        Thread(target=run, daemon=True).start()
        logger.info(f"✅ Flask health check active on port {port}")
        return True
    except ImportError:
        logger.warning("⚠️ Flask not installed - health check disabled")
        return False
    except Exception as e:
        logger.error(f"❌ Flask startup error: {e}")
        return False

# ================= SUBSCRIPTION CHECK =================
async def check_subscription(user_id):
    if user_id == OWNER_ID:
        return True
    try:
        member = await bot.get_chat_member(CHANNEL, user_id)
        return member.status in ["member", "creator", "administrator"]
    except Exception as e:
        logger.error(f"Subscription check error: {e}")
        return False

def require_subscription(handler):
    @wraps(handler)
    async def wrapper(message, *args, **kwargs):
        user_id = message.from_user.id
        cid = message.chat.id
        is_subscribed = await check_subscription(user_id)
        if not is_subscribed:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📢 Obuna bo'lish", url="https://t.me/meliboyevdev"))
            kb.add(types.InlineKeyboardButton("✅ Tekshirish", callback_data="check"))
            await bot.send_message(cid, "❗️ Kanalga a'zo bo'ling:", reply_markup=kb)
            return
        return await handler(message, *args, **kwargs)
    return wrapper

# ================= USERS =================
def save_user(user_id, username=None, first_name=None, last_name=None):
    """Foydalanuvchini SQLite bazaga saqlash (retry bilan)"""
    max_retries = 3
    retry_delay = 1
    
    for attempt in range(max_retries):
        try:
            print(f"💾 Foydalanuvchi saqlanmoqda: ID={user_id}, username={username} (urinish {attempt + 1}/{max_retries})")
            result = add_user(user_id, username, first_name, last_name)
            if result:
                print(f"✅ Foydalanuvchi saqlandi: {user_id}")
                return True
            else:
                print(f"⚠️ Foydalanuvchi saqlanmadi: {user_id}")
                return False
        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and attempt < max_retries - 1:
                print(f"⚠️ Baza band (locked), {retry_delay}s dan keyin qayta urinish...")
                time.sleep(retry_delay)
                continue
            else:
                logger.error(f"Error saving user {user_id} (attempt {attempt + 1}): {e}")
                return False
        except Exception as e:
            logger.error(f"Error saving user {user_id}: {e}")
            return False
    
    return False

def get_users():
    """Barcha foydalanuvchilarning ID larini olish (SQLite)"""
    try:
        return get_all_users()
    except Exception as e:
        logger.error(f"Error reading users: {e}")
        return []

# ================= MENUS =================
def main_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2, is_persistent=True)
    kb.add("🎤 Text → Voice", "🎬 Video → MP3")
    kb.add("🎙 Ovoz → Matn", "📸 Rasm → Matn")
    kb.add("🔵 Circle Video", premium.BUTTON_TEXT)
    kb.add("🎞 Video → Subtitr", "🎁 Do‘stlarni taklif qilish")
    return kb

def voice_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("👨 Erkak ovoz", "👩 Ayol ovoz")
    kb.add("🤡 Kulgili ovoz", "🎭 Venom ovoz")
    kb.add("⬅️ Orqaga")
    return kb

def admin_menu():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("📢 Broadcast", "📊 Statistika")
    kb.add("📣 Auto Post", "📤 Eksport (Telega.io)")
    kb.add(premium.ADMIN_BUTTON_TEXT, "🔙 Orqaga")
    return kb

# ================= PREMIUM HANDLERLARI =================
# MUHIM: umumiy text_handler dan OLDIN ro'yxatdan o'tishi kerak
if bot:
    premium.setup(bot, OWNER_ID, TEMP_DIR)
    referral.setup(bot)

# ================= REFERRAL SIGNUP FINALIZATION =================
async def finalize_referral_signup(user_id):
    """Kanal obunasi tasdiqlangach, yangi foydalanuvchining referralini bir marta hisoblaydi."""
    try:
        result = await asyncio.to_thread(referral.complete_signup, user_id)
        if not result:
            return
        referrer_id = result["referrer_id"]
        invite_count = result["invite_count"]
        if result["reward_earned"]:
            expires_at = await asyncio.to_thread(premium.grant, referrer_id, 7)
            await bot.send_message(
                referrer_id,
                "🎉 <b>Tabriklaymiz! Referral mukofoti qo‘lga kiritildi!</b>\n\n"
                "Siz 2 nafar yangi do‘stingizni taklif qildingiz. "
                "Hisobingizga <b>7 kunlik Premium</b> avtomatik qo‘shildi.\n"
                f"📅 Premium muddati: <b>{premium.fmt_date(expires_at)}</b> gacha.\n\n"
                "Yana 2 nafar yangi do‘st taklif qilib, yana 7 kunlik Premium olishingiz mumkin! 🎁",
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                referrer_id,
                "👥 <b>Yangi do‘stingiz taklif havolangiz orqali qo‘shildi!</b>\n\n"
                f"🎯 Keyingi Premium mukofotigacha: <b>{invite_count % 2}/2</b> ta do‘st.\n"
                "Yana bitta yangi do‘st taklif qilsangiz, 7 kunlik Premium olasiz! 💎",
                parse_mode="HTML",
            )
    except Exception as e:
        logger.error(f"Referral signup finalize xato ({user_id}): {e}")


# ================= SUBSCRIPTION CALLBACK =================
@bot.callback_query_handler(func=lambda c: c.data == "check")
async def check_callback(call):
    user_id = call.from_user.id
    cid = call.message.chat.id
    is_subscribed = await check_subscription(user_id)
    if is_subscribed:
        await bot.edit_message_text("✅ Obuna tasdiqlandi!", cid, call.message.message_id)
        await finalize_referral_signup(user_id)
        await bot.send_message(
            cid,
            "🎤 <b>Kerakli xizmatni tanlang:</b>",
            parse_mode="HTML",
            reply_markup=main_menu()
        )
    else:
        await bot.answer_callback_query(call.id, "❌ Avval kanalga obuna bo'ling!", show_alert=True)

# ================= START =================
@bot.message_handler(commands=['start'])
async def start(m):
    try:
        print(f"DEBUG: /start received from {m.chat.id}")
        cid = m.chat.id
        user_id = m.from_user.id
        # Foydalanuvchi ma'lumotlarini to'liq saqlash
        username = m.from_user.username if m.from_user.username else None
        first_name = m.from_user.first_name if m.from_user.first_name else None
        last_name = m.from_user.last_name if m.from_user.last_name else None

        # Referral faqat botga avval kirmagan yangi akkaunt uchun qabul qilinadi.
        known_users = set(get_all_users())
        was_known = user_id in known_users or firebase_user_exists(user_id)
        start_parts = (m.text or "").split(maxsplit=1)
        referrer_id = None
        if len(start_parts) > 1 and start_parts[1].startswith("ref_"):
            raw_referrer = start_parts[1][4:]
            if raw_referrer.isdigit():
                referrer_id = int(raw_referrer)
        referral.register_start(user_id, referrer_id, is_new_user=not was_known)

        # SQLite'ga saqlash
        save_user(user_id, username, first_name, last_name)
        
        # Firebase'ga ham saqlash (agar mavjud bo'lmasa, yangi bo'lsa)
        firebase_save_user(user_id, username, first_name, last_name)

        is_subscribed = await check_subscription(user_id)
        if not is_subscribed:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📢 Obuna bo'lish", url="https://t.me/meliboyevdev"))
            kb.add(types.InlineKeyboardButton("✅ Tekshirish", callback_data="check"))
            await bot.send_message(cid, "❗️ Kanalga a'zo bo'ling:", reply_markup=kb)
            return

        await bot.send_message(
            cid,
            "🎤 <b>Kerakli xizmatni tanlang:</b>",
            parse_mode="HTML",
            reply_markup=main_menu()
        )
        await finalize_referral_signup(user_id)
        print(f"DEBUG: /start reply sent to {m.chat.id}")
    except Exception as e:
        print(f"ERROR in start handler: {e}")
        logger.error(f"Start error: {e}")

# ================= ADMIN =================
@bot.message_handler(commands=['admin'])
async def admin(m):
    try:
        if m.from_user.id == OWNER_ID:
            await bot.send_message(m.chat.id, "⚙️ Admin panel", reply_markup=admin_menu())
    except Exception as e:
        logger.error(f"Admin error: {e}")

@bot.message_handler(commands=['export_users'])
async def export_users_cmd(m):
    """Foydalanuvchilarni eksport qilish - faqat admin uchun"""
    try:
        if m.from_user.id == OWNER_ID:
            await handle_export_users(m)
        else:
            await bot.send_message(m.chat.id, "❌ Bu komanda faqat admin uchun!")
    except Exception as e:
        logger.error(f"Export users command error: {e}")

@bot.message_handler(commands=['stat'])
async def stat_cmd(m):
    """Bot statistikasi - faqat admin uchun"""
    try:
        if m.from_user.id == OWNER_ID:
            # Firebase'dan user count ni olish (agar mavjud bo'lsa)
            firebase_count = firebase_get_user_count() if FIREBASE_AVAILABLE else 0
            
            # Jami foydalanuvchilar soni (migratsiyadagi yo'qolganlarni hisobga olib)
            LOST_USERS = 1480
            total_users = max(firebase_count, LOST_USERS)
            
            # SQLite statistikasini ham olish (bugun, bu hafta uchun)
            stats = get_user_stats()
            
            firebase_status = "✅ Firebase ulangan" if FIREBASE_AVAILABLE else "⚠️ Firebase ulanmagan"
            
            stats_text = f"""📊 <b>Bot statistikasi:</b>

🔥 <b>JAMI FOYDALANUVCHILAR:</b> {total_users}
  └─ Firebase (Bulutda): {firebase_count}
  └─ Migratsiyadagi (yo'q): {LOST_USERS}

👥 <b>SQLite qo'shilganlar:</b>
  └─ Bugun qo'shilgan: {stats['today']}
  └─ Bu hafta qo'shilgan: {stats['week']}

🔗 {firebase_status}"""
            await bot.send_message(m.chat.id, stats_text, parse_mode='HTML')
        else:
            await bot.send_message(m.chat.id, "❌ Bu komanda faqat admin uchun!")
    except Exception as e:
        logger.error(f"Stat command error: {e}")

AUTO_POST_TEXT = None

# ================= IMAGE TO TEXT (OCR) =================
@bot.message_handler(content_types=['photo'])
@bot.message_handler(content_types=['document'], func=lambda m: bool(m.document and (m.document.mime_type or '').lower().startswith('image/')))
async def image_to_text_handler(m):
    """Rasm ichidagi yozuvlarni Groq Vision orqali matnga ajratadi."""
    cid = m.chat.id
    user_id = m.from_user.id

    if not await check_subscription(user_id):
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📢 Obuna bo'lish", url="https://t.me/meliboyevdev"))
        kb.add(types.InlineKeyboardButton("✅ Tekshirish", callback_data="check"))
        await bot.send_message(cid, "❗️ Avval kanalga a'zo bo'ling:", reply_markup=kb)
        return

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        await bot.send_message(
            cid,
            "⚙️ <b>Rasmdan matn olish xizmati sozlanmagan.</b>\n\n"
            "Administrator Render sozlamalarida GROQ_API_KEY kalitini tekshirishi kerak.",
            parse_mode="HTML",
            reply_markup=main_menu()
        )
        logger.error("GROQ_API_KEY sozlanmagan; OCR so'rovi bajarilmadi")
        return

    is_premium_user = await run_in_thread(premium.is_premium, user_id)
    ocr_claimed = False
    if not is_premium_user:
        allowed, used = await run_in_thread(premium.claim_image_ocr, user_id)
        if not allowed:
            await bot.send_message(
                cid,
                "⏳ <b>Bugungi bepul rasm → matn limiti tugadi.</b>\n\n"
                "Har bir foydalanuvchi bepul tarifda kuniga 1 ta rasmni matnga aylantira oladi. "
                "Limit Toshkent vaqti bilan 00:00 da yangilanadi.\n\n"
                "💎 Premium foydalanuvchilar bu xizmatdan cheklovsiz foydalanadi.",
                parse_mode="HTML",
                reply_markup=main_menu()
            )
            return
        ocr_claimed = True

    media = m.photo[-1] if m.photo else m.document
    file_size = getattr(media, "file_size", 0) or 0
    if file_size > 20 * 1024 * 1024:
        if ocr_claimed:
            await run_in_thread(premium.release_image_ocr, user_id)
        await bot.send_message(
            cid,
            "❌ <b>Rasm hajmi juda katta.</b>\n\n"
            "📦 Telegram orqali yuklab olish uchun rasm 20 MB dan kichik bo'lishi kerak.\n"
            "💡 Rasmni siqib yoki kichraytirib qayta yuboring.",
            parse_mode="HTML"
        )
        return

    status = await bot.send_message(cid, "🔎 Rasm tekshirilmoqda, matn ajratib olinmoqda...")
    image_path = None
    try:
        file_info = await bot.get_file(media.file_id)
        image_bytes = await bot.download_file(file_info.file_path)
        if not image_bytes:
            raise ValueError("Bo'sh rasm fayli")
        if len(image_bytes) > 20 * 1024 * 1024:
            raise ValueError("Rasm hajmi 20 MB limitdan katta")

        mime_type = (getattr(m.document, "mime_type", None) if m.document else None) or "image/jpeg"
        if mime_type not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            mime_type = "image/jpeg"
        encoded_image = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded_image}"

        from groq import AsyncGroq
        client = AsyncGroq(api_key=api_key, timeout=120.0, max_retries=1)
        result = await client.chat.completions.create(
            model="qwen/qwen3.8-27b",
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Rasmdagi barcha ko'rinadigan yozuvlarni OCR qilib, asl yozilishida "
                            "va asl tilida ko'chirib ber. Matnning tartibi, sarlavhalari, raqamlari, "
                            "formulalari va bandlarini saqla. Tarjima qilma, izoh yoki taxmin qo'shma. "
                            "O'qib bo'lmaydigan joyni [aniq emas] deb belgilagin. Faqat ajratilgan matnni qaytar."
                        )
                    },
                    {"type": "image_url", "image_url": {"url": data_url}}
                ]
            }],
            temperature=0,
            max_completion_tokens=4096
        )
        extracted = (result.choices[0].message.content or "").strip()
        if not extracted:
            if ocr_claimed:
                await run_in_thread(premium.release_image_ocr, user_id)
                ocr_claimed = False
            await bot.edit_message_text(
                "🤔 <b>Rasm ichidan matn topilmadi.</b>\n\nRasm tiniqroq ekanini tekshirib, qayta yuboring.",
                cid, status.message_id, parse_mode="HTML"
            )
            return

        header = "📄 <b>Rasmdan aniqlangan matn:</b>\n\n"
        chunks = [extracted[i:i + 3900] for i in range(0, len(extracted), 3900)]
        await bot.edit_message_text(header + html.escape(chunks[0]), cid, status.message_id, parse_mode="HTML")
        for chunk in chunks[1:]:
            await bot.send_message(cid, html.escape(chunk), parse_mode="HTML")
    except Exception as e:
        if ocr_claimed:
            try:
                await run_in_thread(premium.release_image_ocr, user_id)
                ocr_claimed = False
            except Exception:
                logger.exception("OCR kunlik limitini qaytarishda xatolik")
        logger.exception("Image-to-text OCR xatosi")
        detail = str(e).lower()
        if "authentication" in detail or "api key" in detail or "401" in detail:
            message = "🔑 <b>Rasmdan matn olish xizmati sozlamasida muammo bor.</b> Administrator API kalitini tekshirishi kerak."
        elif "rate limit" in detail or "429" in detail:
            message = "⏳ <b>So'rovlar vaqtinchalik cheklangan.</b> Birozdan keyin rasmni qayta yuboring."
        elif "timeout" in detail or "connection" in detail:
            message = "🌐 <b>Aloqa muammosi.</b> Server AI xizmatiga ulana olmadi. Keyinroq qayta urinib ko'ring."
        elif "too large" in detail or "20 mb" in detail:
            message = "❌ <b>Rasm hajmi juda katta.</b> Rasmni kichraytirib, qayta yuboring."
        else:
            message = "❌ <b>Rasmdagi matnni aniqlab bo'lmadi.</b> Iltimos, tiniqroq rasm yuboring."
        try:
            await bot.edit_message_text(message, cid, status.message_id, parse_mode="HTML")
        except Exception:
            await bot.send_message(cid, message, parse_mode="HTML")
    finally:
        safe_remove(image_path)


# ================= SPEECH TO TEXT =================
@bot.message_handler(content_types=['voice', 'audio'])
async def speech_to_text_handler(m):
    """Telegram voice/audio xabarlarini Groq Whisper orqali matnga aylantiradi."""
    cid = m.chat.id
    user_id = m.from_user.id

    if not await check_subscription(user_id):
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📢 Obuna bo'lish", url="https://t.me/meliboyevdev"))
        kb.add(types.InlineKeyboardButton("✅ Tekshirish", callback_data="check"))
        await bot.send_message(cid, "❗️ Avval kanalga a'zo bo'ling:", reply_markup=kb)
        return

    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        await bot.send_message(
            cid,
            "⚙️ <b>Ovozdan matnga xizmati hozircha sozlanmagan.</b>\n\n"
            "Administrator Groq API kalitini serverga ulashi kerak. Birozdan keyin qayta urinib ko'ring.",
            parse_mode="HTML",
            reply_markup=main_menu()
        )
        logger.error("GROQ_API_KEY sozlanmagan; speech-to-text so'rovi bajarilmadi")
        return

    media = m.voice or m.audio
    if not media:
        await bot.send_message(cid, "❌ Ovozli fayl aniqlanmadi. Iltimos, qayta yuboring.")
        return

    file_size = getattr(media, "file_size", None) or 0
    if file_size > 20 * 1024 * 1024:
        await bot.send_message(
            cid,
            "❌ <b>Audio fayl juda katta.</b>\n\n"
            "📦 Telegram botlari bu usulda 20 MB gacha bo'lgan fayllarni yuklab olishi mumkin.\n"
            "💡 Audioni qisqartiring yoki siqib, qayta yuboring.",
            parse_mode="HTML"
        )
        return

    status = await bot.send_message(cid, "🎧 Ovoz tinglanmoqda va matnga aylantirilmoqda...")
    file_path = None
    try:
        file_info = await bot.get_file(media.file_id)
        downloaded = await bot.download_file(file_info.file_path)
        suffix = ".ogg" if m.voice else (Path(getattr(media, "file_name", "") or "audio.mp3").suffix or ".mp3")
        file_path = os.path.join(TEMP_DIR, f"stt_{cid}_{uuid.uuid4().hex}{suffix}")
        with open(file_path, "wb") as audio_file:
            audio_file.write(downloaded)

        from groq import AsyncGroq
        client = AsyncGroq(api_key=api_key, timeout=90.0, max_retries=1)
        with open(file_path, "rb") as audio_file:
            result = await client.audio.transcriptions.create(
                file=(os.path.basename(file_path), audio_file.read()),
                model="whisper-large-v3-turbo",
                response_format="verbose_json"
            )

        transcript = (getattr(result, "text", "") or "").strip()
        detected_language = getattr(result, "language", None)
        if not transcript:
            await bot.edit_message_text(
                "🤔 <b>Nutq aniqlanmadi.</b>\n\nOvoz aniqroq eshitiladigan qilib qayta yuboring.",
                cid, status.message_id, parse_mode="HTML"
            )
            return

        language_labels = {
            "uz": "O'zbek", "ru": "Rus", "en": "Ingliz", "tr": "Turk",
            "kk": "Qozoq", "ar": "Arab", "zh": "Xitoy", "hi": "Hind"
        }
        lang_line = f"🌐 Aniqlangan til: <b>{html.escape(language_labels.get(detected_language, detected_language or 'Noma’lum'))}</b>\n\n"
        await bot.edit_message_text(            "📝 <b>Ovozli xabarning matni:</b>\n\n"
            + html.escape(transcript[:3900])
            + "\n\n" + lang_line,
            cid, status.message_id, parse_mode="HTML"
        )
        if len(transcript) > 3900:
            for offset in range(3900, len(transcript), 4000):
                await bot.send_message(cid, html.escape(transcript[offset:offset + 4000]), parse_mode="HTML")
    except Exception as e:
        logger.exception("Speech-to-text xatosi")
        detail = str(e).lower()
        if "authentication" in detail or "api key" in detail or "401" in detail:
            message = "🔑 <b>Ovozdan matnga xizmati sozlamasida muammo bor.</b> Administrator API kalitini tekshirishi kerak."
        elif "rate limit" in detail or "429" in detail:
            message = "⏳ <b>So'rovlar vaqtinchalik cheklangan.</b> Bir daqiqadan keyin qayta urinib ko'ring."
        elif "timeout" in detail or "connection" in detail:
            message = "🌐 <b>Aloqa muammosi.</b> Server xizmatga ulana olmadi. Birozdan keyin qayta urinib ko'ring."
        else:
            message = "❌ <b>Ovozni matnga aylantirib bo'lmadi.</b> Ovoz aniq va yetarlicha baland ekanini tekshirib, qayta yuboring."
        try:
            await bot.edit_message_text(message, cid, status.message_id, parse_mode="HTML")
        except Exception:
            await bot.send_message(cid, message, parse_mode="HTML")
    finally:
        safe_remove(file_path)


# ================= VIDEO SUBTITLE STYLE CALLBACK =================
@bot.callback_query_handler(func=lambda c: (c.data or "").startswith("substyle:"))
async def subtitle_style_callback(call):
    cid = call.message.chat.id
    style = (call.data or "").split(":", 1)[1]
    if style not in video_subtitles.STYLES:
        await bot.answer_callback_query(call.id, "Noto'g'ri subtitr uslubi.", show_alert=True)
        return
    subtitle_styles[cid] = style
    user_state[cid] = "subtitles"
    await bot.answer_callback_query(call.id, "Subtitr dizayni tanlandi!")
    await bot.edit_message_text(
        "✅ <b>Subtitr dizayni:</b> " + html.escape(video_subtitles.STYLES[style]["label"]) +
        "\n\nEndi subtitr qo'yish kerak bo'lgan videoni yuboring.",
        cid, call.message.message_id, parse_mode="HTML"
    )


# ================= TEXT HANDLER =================
@bot.message_handler(content_types=['text'])
async def text_handler(m):
    cid = m.chat.id
    txt = m.text
    logger.info(f"📩 [MESSAGE] User: {cid}, Text: {txt[:100]}")
    user_id = m.from_user.id
    state = user_state.get(cid)

    # HAR BIR XABARDA foydalanuvchini bazaga saqlash
    try:
        username = m.from_user.username if m.from_user.username else None
        first_name = m.from_user.first_name if m.from_user.first_name else None
        last_name = m.from_user.last_name if m.from_user.last_name else None
        save_user(user_id, username, first_name, last_name)
    except Exception as e:
        logger.error(f"User save error: {e}")

    is_subscribed = await check_subscription(user_id)
    if not is_subscribed:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📢 Obuna bo'lish", url="https://t.me/meliboyevdev"))
        kb.add(types.InlineKeyboardButton("✅ Tekshirish", callback_data="check"))
        await bot.send_message(cid, "❗️ Kanalga a'zo bo'ling:", reply_markup=kb)
        return

    try:
        # Admin broadcast matni URL bo'lsa ham avval broadcast sifatida qayta ishlanadi.
        if state == "broadcast" and user_id == OWNER_ID:
            await handle_broadcast(m)
            return

        # Havola yuborilganini aniqlash: matn ichidagi URL va Telegram link entity'lari
        import re
        has_url_entity = any(
            getattr(entity, "type", "") in ("url", "text_link")
            for entity in (getattr(m, "entities", None) or [])
        )
        has_url_text = bool(re.search(
            r"(https?://|www\.|t\.me/|youtu\.be/|instagram\.com/|tiktok\.com/)",
            txt,
            flags=re.IGNORECASE
        ))
        if has_url_entity or has_url_text:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton(
                "📥 Havolani yuklab olish — @Savedinstabor_bot",
                url="https://t.me/Savedinstabor_bot"
            ))
            await bot.send_message(
                cid,
                "🔗 <b>Havola orqali video yoki media yuklab olmoqchimisiz?</b>\n\n"
                "Bu xizmat endi alohida botimizda ishlaydi. Havolani nusxalab, "
                "<b>@Savedinstabor_bot</b> botiga yuboring. U yerda havola orqali "
                "media yuklab olishingiz mumkin.\n\n"
                "🎤 Matnni ovozga aylantirish va Telegram'ga video yuborib MP3 "
                "ajratish xizmatlari esa shu botda qoladi.",
                parse_mode='HTML',
                reply_markup=kb,
                disable_web_page_preview=True
            )
            return

        # Orqaga tugmalari
        if txt in ["⬅️ Orqaga", "🔙 Orqaga"]:
            user_state[cid] = None
            await bot.send_message(cid, "📋 Asosiy menu", reply_markup=main_menu())
            return

        if txt == "📸 Rasm → Matn":
            await bot.send_message(
                cid,
                "📸 <b>Rasmdan matn olish</b>\n\n"
                "Endi menga matn yozilgan rasm yoki skrinshot yuboring. "
                "Rasmdagi yozuvlarni ajratib, asl tilida matn qilib qaytaraman.",
                parse_mode="HTML"
            )
            return

        if txt == "🎞 Video → Subtitr":
            user_state[cid] = "subtitle_style"
            kb = types.InlineKeyboardMarkup(row_width=3)
            kb.add(
                types.InlineKeyboardButton("🤍 Oq", callback_data="substyle:white"),
                types.InlineKeyboardButton("💛 Sariq", callback_data="substyle:yellow"),
                types.InlineKeyboardButton("⬛ Qora fon", callback_data="substyle:box"),
            )
            await bot.send_message(
                cid,
                "🎞 <b>Video → O'zbekcha subtitr</b>\n\n"
                "Subtitr ko'rinishini tanlang. Video ichidagi nutq tili avtomatik aniqlanadi; "
                "o'zbekcha bo'lsa matn o'zgartirilmaydi, boshqa tillar o'zbekchaga tarjima qilinadi.\n\n"
                "Keyin videoni yuboring (20 MB gacha).",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return

        if txt == "🎙 Ovoz → Matn":
            await bot.send_message(
                cid,
                "🎙 <b>Ovozdan matnga aylantirish</b>\n\n"
                "Endi menga ovozli xabar yoki audio fayl yuboring. "
                "Nutqni avtomatik aniqlab, matn ko'rinishida qaytaraman. "
                "O'zbek, rus, ingliz va boshqa tillar qo'llab-quvvatlanadi.",
                parse_mode="HTML"
            )
            return

        if txt == "🎤 Text → Voice":
            user_state[cid] = "choose_voice"
            await bot.send_message(cid, "👇 Ovoz tanlang:", reply_markup=voice_menu())
            return

        if txt in ["👨 Erkak ovoz", "👩 Ayol ovoz", "🤡 Kulgili ovoz", "🎭 Venom ovoz"]:
            if "Kulgili" in txt:
                user_voice[cid] = "funny"
            elif "Venom" in txt or "🎭" in txt:
                user_voice[cid] = "venom"
            else:
                user_voice[cid] = "male" if "Erkak" in txt else "female"
            user_state[cid] = "tts"
            hint = ""
            if not await run_in_thread(premium.is_premium, user_id):
                hint = (f"\n\nℹ️ Bepul tarif: {premium.FREE_MAX_WORDS} so'zgacha, "
                        f"kuniga {premium.FREE_DAILY_LIMIT} ta so'rov.")
            await bot.send_message(cid, "✍️ Matn yuboring (istalgan tilda):" + hint)
            return

        if state == "choose_voice":
            await bot.send_message(cid, "⚠️ Iltimos, avval ovoz turini tanlang!", reply_markup=voice_menu())
            return

        if state == "tts":
            await handle_tts(m)
            return

        if txt == "📊 Statistika" and user_id == OWNER_ID:
            # Firebase'dan user count ni olish (agar mavjud bo'lsa)
            firebase_count = firebase_get_user_count() if FIREBASE_AVAILABLE else 0
            
            # Jami foydalanuvchilar soni (migratsiyadagi yo'qolganlarni hisobga olib)
            LOST_USERS = 1480
            total_users = max(firebase_count, LOST_USERS)
            
            # SQLite statistikasini ham olish (bugun, bu hafta uchun)
            stats = get_user_stats()
            
            firebase_status = "✅ Firebase ulangan" if FIREBASE_AVAILABLE else "⚠️ Firebase ulanmagan"
            
            stats_text = f"""📊 <b>Bot statistikasi:</b>

🔥 <b>JAMI FOYDALANUVCHILAR:</b> {total_users}
  └─ Firebase (Bulutda): {firebase_count}
  └─ Migratsiyadagi (yo'q): {LOST_USERS}

👥 <b>SQLite qo'shilganlar:</b>
  └─ Bugun qo'shilgan: {stats['today']}
  └─ Bu hafta qo'shilgan: {stats['week']}

🔗 {firebase_status}"""
            await bot.send_message(cid, stats_text, parse_mode='HTML')
            return

        if txt == "📢 Broadcast" and user_id == OWNER_ID:
            user_state[cid] = "broadcast"
            await bot.send_message(cid, "📤 Yuboriladigan postni yuboring:")
            return

        if txt == "📣 Auto Post" and user_id == OWNER_ID:
            user_state[cid] = "autopost"
            await bot.send_message(cid, "📤 Auto post matnini yuboring:")
            return

        if txt == "📤 Eksport (Telega.io)" and user_id == OWNER_ID:
            await handle_export_users(m)
            return

        if state == "broadcast":
            await handle_broadcast(m)
            return

        if state == "autopost":
            await handle_autopost(m)
            return

        if txt == "🎬 Video → MP3":
            user_state[cid] = "mp3"
            await bot.send_message(cid, "🎥 Video yuboring (MP3 ga aylantiraman):")
            return


        if txt == "🔵 Circle Video":
            user_state[cid] = "circle"
            await bot.send_message(cid, "🎥 Video yuboring (yumaloq video qilaman):")
            return

        if state == "music":
            await handle_music_search(m)
            return

    except Exception as e:
        logger.error(f"Text handler error for user {cid}: {e}")
        try:
            await bot.send_message(cid, friendly_telegram_error(e, operation="matn bilan ishlash"), parse_mode="HTML", reply_markup=main_menu())
        except Exception:
            pass

# ================= TTS =================
TTS_PROXY = os.getenv("TTS_PROXY") or None   # ixtiyoriy: http://user:pass@host:port
MAX_TTS_CHARS = 3000
EDGE_SAMPLE_RATE = 24000                      # edge-tts mp3 chastotasi

TTS_VOICES = {
    "male": "uz-UZ-SardorNeural",
    "female": "uz-UZ-MadinaNeural",
    "funny": "uz-UZ-MadinaNeural",
    "venom": "uz-UZ-SardorNeural",
}

async def synthesize_with_retry(text, voice, out_path, attempts=3):
    """Edge TTS ga qayta urinish bilan ulanish (403 va tarmoq xatolari uchun)"""
    et = load_edge_tts()
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            kwargs = {"text": text, "voice": voice}
            if TTS_PROXY:
                kwargs["proxy"] = TTS_PROXY
            # Har bir matn tilini aniqlab, aynan shu tilning tabiiy Edge TTS ovozini tanlaymiz.
            from multilingual_tts import select_native_voice
            selected_voice, detected_language = await select_native_voice(et, text, voice)
            kwargs["voice"] = selected_voice
            logger.info("🌐 TTS language=%s voice=%s", detected_language or "unknown", selected_voice)
            communicate = et.Communicate(**kwargs)
            await communicate.save(out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 100:
                return True
            last_error = RuntimeError("Bo'sh audio qaytdi")
        except Exception as e:
            last_error = e
            logger.warning(f"Edge TTS urinish {attempt}/{attempts} muvaffaqiyatsiz: {e}")
        safe_remove(out_path)
        if attempt < attempts:
            await asyncio.sleep(2 * attempt)  # 2s, 4s kutish
    raise last_error

def build_venom_effect_sync(input_path, layer1_path, layer2_path, mixed_path):
    """Venom effekti (pydub). Og'ir hisob-kitob, shuning uchun alohida threadda ishlatiladi."""
    from pydub import AudioSegment

    audio = AudioSegment.from_mp3(input_path)

    # LAYER 1: juda past ovoz (~ -10 semiton)
    layer1 = audio._spawn(audio.raw_data, overrides={
        'frame_rate': int(audio.frame_rate * 0.56)
    }).set_frame_rate(44100)
    layer1 = layer1.speedup(playback_speed=1.25)
    layer1 = layer1.low_pass_filter(800)
    layer1 = layer1 + 6
    layer1.export(layer1_path, format="mp3")

    # LAYER 2: biroz balandroq (~ -5 semiton)
    layer2 = audio._spawn(audio.raw_data, overrides={
        'frame_rate': int(audio.frame_rate * 0.75)
    }).set_frame_rate(44100)
    layer2 = layer2.speedup(playback_speed=1.25)
    layer2 = layer2.low_pass_filter(1000)
    layer2 = layer2 - 2
    layer2.export(layer2_path, format="mp3")

    layer1_audio = AudioSegment.from_mp3(layer1_path)
    layer2_audio = AudioSegment.from_mp3(layer2_path)

    # Layer 2 ni 50ms kechiktirib, pastroq aralashtirish
    layer2_with_delay = AudioSegment.silent(duration=50) + layer2_audio
    layer2_with_delay = layer2_with_delay - 12
    mixed = layer1_audio.overlay(layer2_with_delay, position=0)

    # Juda past reverb (echo)
    echo1 = AudioSegment.silent(duration=80) + (mixed - 20)
    mixed = mixed.overlay(echo1, position=0, gain_during_overlay=0)

    mixed = mixed.low_pass_filter(600)
    mixed = mixed + 3
    mixed.export(mixed_path, format="mp3")
    return mixed_path

def run_ffmpeg_filter_sync(input_path, output_path, audio_filter, timeout=45):
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", input_path,
           "-af", audio_filter, "-ar", "44100", "-ac", "1", output_path]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    ok = result.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0
    if not ok:
        logger.warning(f"ffmpeg filter '{audio_filter}' xatosi: {result.stderr[:300]}")
    return ok

async def handle_tts(m):
    cid = m.chat.id
    user_id = m.from_user.id
    txt = (m.text or "").strip()
    if not txt:
        return

    # ===== PREMIUM / BEPUL TARIF LIMITLARI =====
    # Admin va premium foydalanuvchilarga limit yo'q; qolganlarga: 50 so'z va kuniga 20 ta so'rov
    is_prem = await run_in_thread(premium.is_premium, user_id)
    if not is_prem:
        allowed, reason = await run_in_thread(premium.check_free_limits, user_id, txt)
        if not allowed:
            await premium.send_limit_message(bot, cid, reason, len(txt.split()))
            return

    if len(txt) > MAX_TTS_CHARS:
        await bot.send_message(cid, f"⚠️ Matn juda uzun ({len(txt)} belgi). {MAX_TTS_CHARS} belgidan oshmasin.")
        return

    voice_type = user_voice.get(cid, "female")
    voice = TTS_VOICES.get(voice_type, TTS_VOICES["female"])
    uid = uuid.uuid4().hex[:8]   # bir vaqtda kelgan xabarlar fayllari to'qnashmasligi uchun
    input_path = os.path.join(TEMP_DIR, f"{cid}_{uid}_tts_input.mp3")
    output_path = os.path.join(TEMP_DIR, f"{cid}_{uid}_tts_output.mp3")
    layer1_path = os.path.join(TEMP_DIR, f"{cid}_{uid}_venom_layer1.mp3")
    layer2_path = os.path.join(TEMP_DIR, f"{cid}_{uid}_venom_layer2.mp3")
    mixed_path = os.path.join(TEMP_DIR, f"{cid}_{uid}_venom_mixed.mp3")
    dl_path = os.path.join(TEMP_DIR, f"dl_{cid}_{uid}.mp3")   # "Yuklab olish" tugmasi uchun nusxa
    msg = None

    try:
        msg = await bot.send_message(cid, "🎙️ Ovoz yaratilmoqda...")

        # VoiceLab: bepul foydalanuvchiga 2 ta muvaffaqiyatli sinov,
        # premium foydalanuvchiga cheksiz. Har qanday xatoda eski Edge TTS fallback.
        voicelab_reservation = None
        voicelab_generated = False
        voicelab_key = os.getenv("VOICELAB_API_KEY")

        if voicelab_key:
            try:
                if is_prem:
                    await voicelab.synthesize(txt, voice_type, input_path)
                    voicelab_generated = True
                    logger.info("VoiceLab TTS muvaffaqiyatli: premium user=%s", user_id)
                else:
                    voicelab_reservation = await asyncio.to_thread(
                        voicelab.reserve_trial, user_id
                    )
                    if voicelab_reservation:
                        try:
                            await voicelab.synthesize(txt, voice_type, input_path)
                            voicelab_generated = True
                            await asyncio.to_thread(
                                voicelab.commit_trial, user_id, voicelab_reservation
                            )
                            voicelab_reservation = None
                            logger.info("VoiceLab trial ishlatildi: user=%s", user_id)
                        except Exception:
                            await asyncio.to_thread(
                                voicelab.release_trial, user_id, voicelab_reservation
                            )
                            voicelab_reservation = None
                            raise
                    else:
                        logger.info("VoiceLab trial tugagan; Edge TTS ishlatiladi: user=%s", user_id)
            except Exception as voicelab_err:
                logger.warning("VoiceLab ishlamadi, Edge TTS fallback: %s", voicelab_err)
                if voicelab_reservation:
                    try:
                        await asyncio.to_thread(
                            voicelab.release_trial, user_id, voicelab_reservation
                        )
                    except Exception:
                        logger.exception("VoiceLab trial reservation release xatosi")
                    voicelab_reservation = None
                safe_remove(input_path)

        if not voicelab_generated:
            try:
                await synthesize_with_retry(txt, voice, input_path)
            except Exception as tts_err:
                logger.error(f"TTS to'liq muvaffaqiyatsiz: {tts_err}")
                if "403" in str(tts_err):
                    friendly = "⚠️ Ovoz xizmati vaqtincha band. Birozdan keyin qayta urinib ko'ring."
                else:
                    friendly = "❌ Audio yaratilmadi. Qisqaroq matn yuborib ko'ring."
                await safe_edit(friendly, cid, msg.message_id)
                return

        file_to_send = input_path

        if voice_type == "venom":
            await safe_edit("🎭 Venom effekti qo'llanilmoqda...", cid, msg.message_id)
            try:
                file_to_send = await run_in_thread(
                    build_venom_effect_sync, input_path, layer1_path, layer2_path, mixed_path
                )
                logger.info("✅ Venom pydub effect created successfully")
            except Exception as e:
                logger.error(f"Venom pydub error: {e}")
                # Zaxira: oddiy ffmpeg effekti (rubberband shart emas)
                try:
                    ok = await run_in_thread(
                        run_ffmpeg_filter_sync, input_path, output_path,
                        f"asetrate={EDGE_SAMPLE_RATE}*0.55,aresample=44100,lowpass=f=800,volume=1.3"
                    )
                    if ok:
                        file_to_send = output_path
                except Exception as fallback_error:
                    logger.error(f"Venom fallback error: {fallback_error}")

        elif voice_type == "funny":
            await safe_edit("🤡 Kulgili ovoz effekti qo'llanilmoqda...", cid, msg.message_id)
            filters = [
                "rubberband=pitch=1.5",
                f"asetrate={EDGE_SAMPLE_RATE}*1.4,atempo=0.714286,aresample=44100",
            ]
            for flt in filters:
                try:
                    ok = await run_in_thread(run_ffmpeg_filter_sync, input_path, output_path, flt, 30)
                except Exception as e:
                    logger.error(f"Funny voice error: {e}")
                    ok = False
                if ok:
                    file_to_send = output_path
                    break

        await safe_edit("📤 Yuborilmoqda...", cid, msg.message_id)
        # Ovozli xabar faqat audio ko'rinishida yuboriladi, matnli caption ko'rsatilmaydi.

        # Yuklab olish tugmasi: premium uchun ishlaydi, bepul foydalanuvchiga premium haqida xabar ko'rsatadi
        dl_kb = types.InlineKeyboardMarkup()
        dl_kb.add(types.InlineKeyboardButton(
            "📥 MP3 yuklab olish" + ("" if is_prem else " 💎"),
            callback_data=f"dl_{uid}"
        ))
        if is_prem:
            shutil.copyfile(file_to_send, dl_path)

        with open(file_to_send, "rb") as f:
            await bot.send_voice(cid, f, reply_markup=dl_kb)

        # Muvaffaqiyatli bajarilgan so'rovni kunlik limitga hisoblash (faqat bepul tarif)
        if not is_prem:
            try:
                await run_in_thread(premium.add_usage, user_id)
            except Exception as e:
                logger.error(f"Usage count error: {e}")

        try:
            await bot.delete_message(cid, msg.message_id)
        except Exception:
            pass
        user_state[cid] = None

    except Exception as e:
        logger.error(f"TTS error: {e}")
        await bot.send_message(cid, friendly_telegram_error(e, operation="matn bilan ishlash"), parse_mode="HTML", reply_markup=main_menu())
    finally:
        for p in (input_path, output_path, layer1_path, layer2_path, mixed_path):
            safe_remove(p)

# ================= BROADCAST MEDIA HANDLER =================
# Admin broadcast holatida yuborgan rasm/video/faylni ham xuddi post kabi tarqatadi.
# Oddiy foydalanuvchilarning media xabarlari bu handler tomonidan ushlanmaydi.
@bot.message_handler(
    content_types=['photo', 'video', 'document', 'animation', 'audio', 'voice'],
    func=lambda m: m.from_user.id == OWNER_ID and user_state.get(m.chat.id) == "broadcast"
)
async def broadcast_media_handler(m):
    try:
        await handle_broadcast(m)
    except Exception as e:
        logger.error(f"Broadcast media handler error: {e}")
        await bot.send_message(m.chat.id, friendly_telegram_error(e, operation="media yuborish"), parse_mode="HTML")


# ================= BROADCAST =================
async def handle_broadcast(m):
    cid = m.chat.id
    # SQLite va Firebase'dan birlashtirilgan foydalanuvchilar ID'larini olish
    users = get_all_user_ids_combined()
    success = 0
    failed = 0
    try:
        await bot.send_message(cid, f"📤 Yuborilmoqda... ({len(users)} foydalanuvchi)")
        for u in users:
            try:
                await bot.copy_message(u, cid, m.message_id)
                success += 1
                await asyncio.sleep(0.05)
            except Exception as e:
                failed += 1
                logger.error(f"Broadcast failed for {u}: {e}")
        await bot.send_message(cid, f"✅ Yuborildi: {success}\n❌ Xatolik: {failed}")
        user_state[cid] = None
    except Exception as e:
        logger.error(f"Broadcast error: {e}")
        await bot.send_message(cid, friendly_telegram_error(e, operation="matn bilan ishlash"), parse_mode="HTML", reply_markup=main_menu())

# ================= EXPORT USERS (Telega.io) =================
async def handle_export_users(m):
    """Foydalanuvchilarni .txt faylga eksport qilish (Telega.io format)"""
    cid = m.chat.id
    export_path = None
    try:
        # Baza bo'shmi tekshirish
        users_count = get_users_count()
        if users_count == 0:
            await bot.send_message(cid, "⚠️ Bazada foydalanuvchilar yo'q!")
            return

        await bot.send_message(cid, f"📤 {users_count} ta foydalanuvchi eksport qilinmoqda...")
        
        # Eksport funksiyasini chaqirish
        print(f"🔄 handle_export_users: export_users_to_txt() chaqirilmoqda...")
        success, result = export_users_to_txt()
        
        if success:
            export_path = result
            print(f"✅ Eksport muvaffaqiyatli, fayl yo'li: {export_path}")
            
            # Faylni tekshirish
            if os.path.exists(export_path):
                file_size = os.path.getsize(export_path)
                print(f"🔄 Fayl yuborilmoqda: {export_path} ({file_size} bytes)")
                
                with open(export_path, 'rb') as f:
                    await bot.send_document(cid, f, caption=f"📋 Foydalanuvchilar ro'yxati ({users_count} ta) - Telega.io uchun")
                
                # Faylni o'chirish
                try:
                    os.remove(export_path)
                    print(f"✅ Fayl o'chirildi: {export_path}")
                except Exception as del_err:
                    print(f"⚠️ Faylni o'chirishda xato: {del_err}")
                
                logger.info(f"Users exported by admin {m.from_user.id} - {users_count} users")
            else:
                print(f"❌ Fayl topilmadi: {export_path}")
                await bot.send_message(cid, "❌ Eksport fayli yaratildi lekin topilmadi.")
        else:
            # Eksport xatosi
            print(f"❌ Eksport xatosi: {result}")
            await bot.send_message(cid, f"ℹ️ Eksport xatosi: {result}")
    except Exception as e:
        print(f"❌ Eksport xatosi tafsiloti: {str(e)}")
        import traceback
        print(f"❌ Traceback: {traceback.format_exc()}")
        logger.error(f"Export users error: {e}")
        await bot.send_message(m.chat.id, friendly_telegram_error(e, operation="eksport"), parse_mode="HTML")
    finally:
        # Agar fayl qolib ketgan bo'lsa, uni o'chirish
        if export_path and os.path.exists(export_path):
            try:
                os.remove(export_path)
                print(f"🔄 Finally: Fayl o'chirildi: {export_path}")
            except:
                pass

# ================= AUTO POST =================
async def handle_autopost(m):
    cid = m.chat.id
    global AUTO_POST_TEXT
    try:
        AUTO_POST_TEXT = m.text
        await bot.copy_message(CHANNEL, cid, m.message_id)
        await bot.send_message(cid, "✅ Auto post saqlandi!")
    except Exception as e:
        logger.error(f"Autopost error: {e}")
        await bot.send_message(cid, friendly_telegram_error(e, operation="kanalga yuborish"), parse_mode="HTML")
    user_state[cid] = None

# ================= MUSIC =================
_search_cache = {}
_CACHE_TTL = 300
_audio_cache = {}
_AUDIO_CACHE_TTL = 600
_audio_cache_lock = asyncio.Lock()

def get_cached_search(query):
    if query in _search_cache:
        result, timestamp = _search_cache[query]
        if time.time() - timestamp < _CACHE_TTL:
            return result
        del _search_cache[query]
    return None

def cache_search(query, results):
    _search_cache[query] = (results, time.time())

async def get_cached_audio_file(url):
    async with _audio_cache_lock:
        if url in _audio_cache:
            file_path, timestamp = _audio_cache[url]
            if time.time() - timestamp < _AUDIO_CACHE_TTL:
                if os.path.exists(file_path):
                    return file_path
            del _audio_cache[url]
    return None

async def cache_audio_file(url, file_path):
    async with _audio_cache_lock:
        _audio_cache[url] = (file_path, time.time())

def format_duration(seconds):
    if not seconds:
        return "0:00"
    minutes = seconds // 60
    secs = seconds % 60
    return f"{minutes}:{secs:02d}"

async def update_download_progress(cid, msg_id, progress_data, stop_event):
    last_percent = -1
    while not stop_event.is_set():
        try:
            percent = progress_data.get('percent', 0)
            if percent != last_percent and percent < 100:
                last_percent = percent
                status_emoji = "⬇️" if percent < 50 else "🎵"
                try:
                    await bot.edit_message_text(f"{status_emoji} Yuklanmoqda: {percent}%", cid, msg_id)
                except Exception:
                    pass
            await asyncio.sleep(2)
        except Exception:
            break

async def search_music_ultrafast(query, limit=10):
    ydl_module, _ = lazy_load_modules()
    cached = get_cached_search(query)
    if cached:
        return cached
    try:
        ydl_opts = {
            'format': 'bestaudio/best',
            'noplaylist': True,
            'quiet': True,
            'default_search': 'ytsearch10',
            'extract_flat': True,
            'skip_download': True,
        }
        search_variants = [
            f"ytsearch{limit}:{query} audio",
            f"ytsearch{limit}:{query} official",
            f"ytsearch{limit}:{query}",
        ]
        for search_query in search_variants:
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    result = await asyncio.wait_for(
                        run_in_thread(ydl.extract_info, search_query, download=False),
                        timeout=12
                    )
                if result and 'entries' in result and result['entries']:
                    tracks = []
                    seen = set()
                    for entry in result['entries'][:limit]:
                        if not entry:
                            continue
                        vid_id = entry.get('id')
                        if vid_id in seen:
                            continue
                        seen.add(vid_id)
                        title = entry.get('title', 'Unknown Track')
                        uploader = entry.get('uploader', entry.get('channel', 'Unknown'))
                        duration = entry.get('duration', 0)
                        if duration and duration < 30:
                            continue
                        tracks.append({
                            'id': vid_id,
                            'name': title,
                            'artist': uploader,
                            'duration': int(duration) if duration else 0,
                            'url': entry.get('webpage_url', entry.get('url', '')),
                            'thumbnail': entry.get('thumbnail', ''),
                        })
                    if tracks:
                        cache_search(query, tracks)
                        return tracks
            except asyncio.TimeoutError:
                continue
            except Exception as e:
                logger.warning(f"Search variant failed: {e}")
                continue
        return None
    except Exception as e:
        logger.error(f"Music search error: {e}")
        return None

async def handle_music_search(m):
    cid = m.chat.id
    query = m.text.strip()
    search_msg = None
    try:
        user_state[cid] = None
        search_msg = await bot.send_message(cid, "🔍 YouTube'dan qidirilmoqda...")
        tracks = await search_music_ultrafast(query, limit=10)
        if not tracks or len(tracks) == 0:
            await bot.edit_message_text("❌ Topilmadi", cid, search_msg.message_id)
            return

        result_text = f"🎵 *Topilgan natijalar:* `{query}`\n\n*Quyidagi qo'shiqlardan birini tanlang:*\n\n"
        for i, track in enumerate(tracks[:10], 1):
            artist = str(track.get('artist', 'Unknown'))
            name = str(track.get('name', 'Unknown'))
            duration = format_duration(track.get('duration', 0))
            result_text += f"{i}. {artist} - {name} ({duration})\n"

        keyboard_rows = []
        track_count = min(len(tracks), 10)
        if track_count >= 1:
            row1 = [types.InlineKeyboardButton(str(i), callback_data=f"yt_{tracks[i-1]['id']}") for i in range(1, min(6, track_count + 1))]
            keyboard_rows.append(row1)
        if track_count >= 6:
            row2 = [types.InlineKeyboardButton(str(i), callback_data=f"yt_{tracks[i-1]['id']}") for i in range(6, track_count + 1)]
            keyboard_rows.append(row2)

        markup = types.InlineKeyboardMarkup(keyboard_rows)
        user_state[str(cid) + '_tracks'] = {t['id']: t for t in tracks[:10]}

        await bot.edit_message_text(result_text, cid, search_msg.message_id, parse_mode='Markdown', reply_markup=markup)
    except Exception as e:
        logger.error(f"Music search error: {e}")
        try:
            if search_msg:
                await bot.edit_message_text(friendly_telegram_error(e, operation="qidiruv"), cid, search_msg.message_id, parse_mode="HTML", reply_markup=main_menu())
            else:
                await bot.send_message(cid, friendly_telegram_error(e, operation="matn bilan ishlash"), parse_mode="HTML", reply_markup=main_menu())
        except Exception:
            pass

@bot.callback_query_handler(func=lambda c: c.data.startswith("yt_"))
async def youtube_download_handler(call):
    """Tezkor yuklash: qidiruvsiz, to'g'ridan-to'g'ri YouTube ID orqali"""
    cid = call.message.chat.id
    data = call.data
    msg_id = call.message.message_id
    try:
        await bot.answer_callback_query(call.id)
        youtube_id = data[3:]  # Extract YouTube ID from "yt_VIDEO_ID"
        if not youtube_id or len(youtube_id) < 5:
            await bot.edit_message_text("❌ Noto'g'ri video ID.", cid, msg_id, reply_markup=main_menu())
            return

        # Track ma'lumotlarini user_state dan olish
        tracks_dict = user_state.get(str(cid) + '_tracks', {})
        track = tracks_dict.get(youtube_id, {'name': 'Track', 'artist': 'YouTube'})

        # Tezkor yuklash: qidiruvsiz, to'g'ridan-to'g'ri yuklash
        try:
            await bot.edit_message_text(
                f"🎵 {track.get('artist', 'Unknown')} - {track.get('name', 'Unknown')}\n\n⏳ Yuklanmoqda...",
                cid, msg_id
            )
        except Exception:
            pass

        # To'g'ridan-to'g'ri URL yaratish va yuklash (qidiruvsiz)
        url = f"https://www.youtube.com/watch?v={youtube_id}"
        await download_youtube_audio_fast(cid, youtube_id, url, msg_id, track)
    except Exception as e:
        logger.error(f"YouTube download error: {e}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        try:
            await bot.edit_message_text(friendly_telegram_error(e, operation="media yuborish"), cid, msg_id, parse_mode="HTML", reply_markup=main_menu())
        except Exception:
            pass

async def download_youtube_audio_fast(cid, youtube_id, url, msg_id, track=None):
    """Tezkor yuklash: To'g'ridan-to'g'ri YouTube ID orqali, qidiruvsiz"""
    lazy_load_modules()
    file_path = None
    try:
        # Check cache first
        cache_key = youtube_id
        cached_file = await get_cached_audio_file(cache_key)
        if cached_file and os.path.exists(cached_file):
            promo = await promo_for(cid)
            caption = "🎵 YouTube Music\n⚡ Keshdan" + (f"\n\n{promo}" if promo else "")
            await bot.edit_message_text("⚡ Keshdan yuborilmoqda...", cid, msg_id)
            with open(cached_file, "rb") as f:
                await bot.send_audio(
                    cid, f,
                    title=track.get('name', 'Music') if track else 'Music',
                    performer=track.get('artist', 'YouTube') if track else 'YouTube',
                    caption=caption,
                    parse_mode='HTML',                    reply_markup=main_menu()
                )
            await bot.delete_message(cid, msg_id)
            return

        # YouTube blokidan o'tish uchun headers qo'shish (real brauzer User-Agent)
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Referer': 'https://www.google.com/',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Encoding': 'gzip, deflate, br',
            'DNT': '1',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
        }
        
        # Random client tanlash (ios yoki android) - YouTube blokidan o'tish uchun
        client_type = random.choice(['ios', 'android'])
        
        # Cookies fayli yo'lini aniqlash (Render uchun os.getcwd() ishlatamiz)
        # Renderda loyiha root'idan ishga tushadi, shuning uchun os.getcwd() to'g'ri yo'lni beradi
        cookies_path = os.path.join(os.getcwd(), 'cookies.txt')
        
        # Loglash uchun qo'shimcha yo'llarni ham tekshiramiz
        alt_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'cookies.txt')
        
        logger.info(f"🔍 Cookies fayli qidirilmoqda: {cookies_path}")
        logger.info(f"🔍 CWD: {os.getcwd()}")
        logger.info(f"🔍 Alt path: {alt_path}")
        
        # Optimized yt_dlp settings for fast download with YouTube bypass
        # Cookies faylini tekshirish
        cookies_exists = os.path.exists(cookies_path)
        if not cookies_exists:
            # Asosiy yo'lda topilmasa, alternativ yo'lni tekshirish
            if os.path.exists(alt_path):
                cookies_path = alt_path
                cookies_exists = True
                logger.info(f"✅ Cookies fayli alternativ yo'lda topildi: {alt_path}")
            else:
                logger.warning(f"⚠️ cookies.txt fayli topilmadi: {cookies_path} yoki {alt_path}")
        
        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': os.path.join(TEMP_DIR, f'{cid}_%(title)s.%(ext)s'),
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'quiet': True,
            'no_warnings': True,
            'noplaylist': True,  # Faqat bitta video
            'max_filesize': 40 * 1024 * 1024,  # 40MB limit
            'socket_timeout': 30,
            'retries': 3,
            'source_address': '0.0.0.0',  # Bypass YouTube blocking
            'headers': headers,  # User-agent va referer
            'geo_bypass': True,  # Geo cheklovlarni chetlab o'tish
            'geo_bypass_country': 'US',
            'nocheckcertificate': True,  # SSL sertifikatini tekshirmaslik
            'prefer_insecure': True,  # HTTP ustidan HTTPS afzal qilish
            'youtube_include_dash_manifest': False,  # DASH manifestni o'tkazib yuborish
            'extractor_args': {
                'youtube': {
                    'player_client': [client_type],  # Tasodifiy client (ios/android)
                    'player_skip': ['webpage', 'configs', 'js'],  # Tezlik uchun
                }
            },
        }
        
        # Agar cookies.txt mavjud bo'lsa, qo'shish
        if cookies_exists:
            ydl_opts['cookiefile'] = cookies_path
            logger.info(f"✅ Cookies fayli ulanmoqda: {cookies_path}")
        else:
            # Cookies yo'q bo'lsa, foydalanuvchiga texnik sozlash xabari
            await bot.edit_message_text(
                "⚙️ Serverda texnik sozlash ketmoqda...\n⏳ Iltimos, biroz kuting...",
                cid, msg_id
            )

        # Download with 60 second timeout
        info = None
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = await asyncio.wait_for(
                    run_in_thread(ydl.extract_info, url, download=True),
                    timeout=60
                )
        except asyncio.TimeoutError:
            error_msg = "❌ Yuklash vaqti tugadi (60 soniya)"
            logger.warning("Download timeout after 60 seconds")
            await bot.send_message(cid, error_msg, reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
            return
        except Exception as e:
            error_detail = str(e)
            
            # DETAIL loglash - Render loglarida ko'rish uchun
            logger.error(f"❌ YUKLASH XATOSI (TO'LIQ): {error_detail}")
            logger.error(f"❌ Xato turi: {type(e).__name__}")
            logger.error(f"❌ URL: {url}")
            logger.error(f"❌ Cookies mavjud: {cookies_exists}")
            if cookies_exists:
                logger.error(f"❌ Cookies yo'li: {cookies_path}")
            
            # 'Sign in to confirm' va boshqa YouTube blokirovka xatolarini aniqlash
            error_lower = error_detail.lower()
            if any(kw in error_lower for kw in ['sign in', 'confirm', 'bot detected', 'unavailable', 'blocked', 'forbidden', 'access denied', 'the page needs to be reloaded']):
                error_msg = "❌ YouTube blokladi, iltimos boshqa qo'shiqni sinab ko'ring"
            else:
                error_msg = friendly_telegram_error(e, operation="YouTube yuklab olish")
            logger.warning(f"Fast download failed: {e}")
            await bot.send_message(cid, error_msg, parse_mode='HTML', reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
            # Temp fayllarni tozalash
            try:
                for f in Path(TEMP_DIR).glob(f"{cid}_*"):
                    safe_remove(str(f))
            except Exception:
                pass
            return

        if not info:
            await bot.edit_message_text("❌ Ma'lumot olinmadi", cid, msg_id, reply_markup=main_menu())
            return

        # Find downloaded file
        downloaded_files = list(Path(TEMP_DIR).glob(f"{cid}_*.mp3"))
        if not downloaded_files:
            downloaded_files = list(Path(TEMP_DIR).glob(f"{cid}_*.*"))
        if not downloaded_files:
            await bot.edit_message_text("❌ Fayl topilmadi", cid, msg_id, reply_markup=main_menu())
            return

        file_path = str(downloaded_files[0])
        file_size = os.path.getsize(file_path)
        if file_size == 0:
            await bot.send_message(cid, "❌ Fayl bo'sh (0 bytes)", reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
            safe_remove(file_path)
            return
        if file_size > 40 * 1024 * 1024:
            await bot.send_message(cid, "❌ Fayl juda katta (>40MB)", reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
            safe_remove(file_path)
            return

        # Cache and send
        await cache_audio_file(cache_key, file_path)
        await bot.edit_message_text("📤 Yuborilmoqda...", cid, msg_id)

        title = info.get('title', track.get('name', 'Music') if track else 'Music')
        uploader = info.get('uploader', track.get('artist', 'YouTube') if track else 'YouTube')
        duration = info.get('duration', track.get('duration', 0) if track else 0)

        promo = await promo_for(cid)
        audio_caption = f"🎵 {html.escape(str(uploader))[:100]} - {html.escape(str(title))[:150]}"
        if promo:
            audio_caption += f"\n\n{promo}"
        with open(file_path, "rb") as f:
            await bot.send_audio(
                cid, f,
                title=title,
                performer=uploader,
                duration=duration,
                caption=audio_caption,
                parse_mode='HTML',
                reply_markup=main_menu()
            )
        await bot.delete_message(cid, msg_id)
        safe_remove(file_path)

    except Exception as e:
        import traceback
        error_detail = str(e)
        error_trace = traceback.format_exc()
        error_msg = friendly_telegram_error(e, operation="YouTube audio yuklab olish va yuborish")
        logger.error(f"Fast download error: {e}")
        logger.error(f"Traceback: {error_trace}")
        try:
            await bot.send_message(cid, error_msg, parse_mode='HTML', reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
        except Exception as inner_e:
            logger.error(f"Failed to send error message: {inner_e}")
        # Temp papkasini tozalash
        try:
            for f in Path(TEMP_DIR).glob(f"{cid}_*"):
                safe_remove(str(f))
        except Exception:
            pass

async def download_youtube_audio(cid, track, url, msg_id):
    """Original function - delegate to fast version"""
    youtube_id = track.get('id', '')
    if youtube_id:
        await download_youtube_audio_fast(cid, youtube_id, url, msg_id, track)
    else:
        # Fallback to direct URL
        await download_youtube_audio_fast(cid, 'unknown', url, msg_id, track)

# ================= VIDEO QUEUE WORKER =================
async def video_queue_worker():
    while True:
        try:
            task = await video_queue.get()
            cid, input_path, output_path, msg_id = task
            async with circle_semaphore:
                try:
                    await handle_circle_video(cid, input_path, output_path, msg_id)
                except Exception as e:
                    logger.error(f"Queue processing error for {cid}: {e}")
                finally:
                    video_queue.task_done()
        except Exception as e:
            logger.error(f"Queue worker error: {e}")
            await asyncio.sleep(1)

# ================= VIDEO HANDLER =================
@bot.message_handler(content_types=['document'], func=lambda m: bool(m.document and (m.document.mime_type or '').lower().startswith('video/')))
@bot.message_handler(content_types=['video'])
async def video_handler(m):
    cid = m.chat.id
    state = user_state.get(cid)
    if state not in ["mp3", "circle", "subtitles"]:
        return
    media = m.video or m.document
    if not m.video and state != "subtitles":
        return

    input_path = None
    output_path = None
    try:
        msg = await bot.send_message(cid, "⏳ Video yuklanmoqda...")

        # Telegram Bot API cloud orqali botlar faylni 20 MB gacha yuklab olishi mumkin.
        # Hajmni get_file/download_file chaqiruvidan OLDIN tekshiramiz.
        incoming_size = getattr(media, "file_size", None)
        if incoming_size and incoming_size > 20 * 1024 * 1024:
            size_mb = incoming_size / (1024 * 1024)
            await bot.edit_message_text(
                "❌ <b>Videoni yuklab bo'lmadi.</b>\n\n"
                f"📦 <b>Video hajmi:</b> {size_mb:.1f} MB\n"
                "⚠️ <b>Sabab:</b> Telegram botlari orqali videoni yuklab olish limiti 20 MB. "
                "Siz yuborgan video bu limitdan katta.\n\n"
                "💡 <b>Yechim:</b> Videoni 20 MB dan kichikroq qilib siqing yoki qisqaroq video yuboring.",
                cid, msg.message_id, parse_mode="HTML", reply_markup=main_menu()
            )
            user_state[cid] = None
            return

        file_info = await bot.get_file(media.file_id)
        downloaded_file = await bot.download_file(file_info.file_path)
        media_suffix = Path(getattr(media, "file_name", "") or "video.mp4").suffix or ".mp4"
        input_path = os.path.join(TEMP_DIR, f"{cid}_{uuid.uuid4().hex}_input{media_suffix}")
        with open(input_path, "wb") as f:
            f.write(downloaded_file)

        file_size = os.path.getsize(input_path)
        if file_size > 100 * 1024 * 1024:
            await bot.edit_message_text("❌ Video hajmi juda katta (>100MB).", cid, msg.message_id)
            safe_remove(input_path)
            return

        if state == "subtitles":
            user_state[cid] = None
            style = subtitle_styles.get(cid, "white")
            # Alohida papka: davriy tozalash uzoq ishlayotgan fayllarni o'chirib yubormaydi
            job_dir = tempfile.mkdtemp(prefix=f"sub_{cid}_", dir=TEMP_DIR)
            try:
                job_input = os.path.join(job_dir, "input" + media_suffix)
                os.replace(input_path, job_input)
                output_path = os.path.join(job_dir, "uzbek_subtitles.mp4")
                srt_path = os.path.join(job_dir, "uzbek_subtitles.srt")

                async def show_progress(text):
                    await safe_edit(text, cid, msg.message_id)

                if subtitle_semaphore.locked():
                    await show_progress("⏳ Navbatdasiz. Oldingi video tugashi bilan boshlanadi...")
                async with subtitle_semaphore:
                    result = await video_subtitles.process_video(
                        job_input, output_path, srt_path,
                        style=style, progress=show_progress
                    )
                await show_progress("📤 Video yuborilmoqda...")
                caption = (
                    "🇺🇿 O'zbekcha subtitrli video\n"
                    f"🌐 Aniqlangan til: {html.escape(result['language'])}"
                )
                with open(output_path, "rb") as video_file:
                    if result["soft"]:
                        await bot.send_document(
                            cid, video_file, timeout=600, reply_markup=main_menu(),
                            caption=caption + "\n\nℹ️ Video juda uzun: subtitr alohida trek sifatida "
                                    "qo'shildi. VLC pleyerida oching."
                        )
                    else:
                        await bot.send_video(
                            cid, video_file, caption=caption, supports_streaming=True,
                            timeout=600, reply_markup=main_menu()
                        )
                try:
                    await bot.delete_message(cid, msg.message_id)
                except Exception:
                    pass
            except video_subtitles.SubtitleError as e:
                await safe_edit(f"❌ {e}", cid, msg.message_id)
            finally:
                shutil.rmtree(job_dir, ignore_errors=True)
                safe_remove(input_path)
            return

        if state == "mp3":
            output_path = os.path.join(TEMP_DIR, f"{cid}_output.mp3")
            await bot.edit_message_text("⏳ Audio ajratilmoqda...", cid, msg.message_id)
            promo = await promo_for(m.from_user.id)   # premiumga reklama chiqmaydi
            async with video_semaphore:
                try:
                    await handle_video_to_mp3(cid, input_path, output_path, msg.message_id, promo)
                except Exception as e:
                    logger.error(f"MP3 error: {e}")
                    await bot.edit_message_text(friendly_telegram_error(e, operation="video/audio yuborish"), cid, msg.message_id, parse_mode="HTML")

        elif state == "circle":
            output_path = os.path.join(TEMP_DIR, f"{cid}_circle.mp4")
            await bot.edit_message_text("⏳ Yumaloq video yaratilmoqda...", cid, msg.message_id)
            await video_queue.put((cid, input_path, output_path, msg.message_id))

        user_state[cid] = None
    except Exception as e:
        logger.exception("Video processing error for user %s", cid)
        user_state[cid] = None
        try:
            error_text = friendly_telegram_error(e, operation="video yuklash/ishlash")
            await bot.send_message(cid, error_text, parse_mode="HTML", reply_markup=main_menu())
        except Exception:
            pass
        if input_path:
            safe_remove(input_path)
        if output_path:
            safe_remove(output_path)

async def run_ffmpeg_async(cmd):
    return await run_in_thread(subprocess.run, cmd, capture_output=True, text=True, timeout=300)

async def handle_video_to_mp3(cid, input_path, output_path, msg_id, promo=""):
    try:
        await bot.edit_message_text("⚡ MP3 yaratilmoqda...", cid, msg_id)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", input_path, "-vn", "-acodec", "libmp3lame",
            "-q:a", "4", "-threads", "0", output_path
        ]
        result = await run_ffmpeg_async(cmd)
        if result.returncode != 0:
            logger.error(f"FFmpeg error: {result.stderr}")
            await bot.edit_message_text("❌ Konvertatsiyada xatolik.", cid, msg_id)
            return
        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            await bot.edit_message_text("❌ Audio fayl yaratilmadi.", cid, msg_id)
            return
        await bot.edit_message_text("📤 Yuborilmoqda...", cid, msg_id)
        caption = "✅ Video dan MP3"
        if promo:
            caption += f"\n\n{promo}"
        with open(output_path, "rb") as f:
            await bot.send_audio(cid, f, title="Video Audio", performer="Zikra",
                                 caption=caption, parse_mode='HTML',
                                 reply_markup=main_menu())
        await bot.delete_message(cid, msg_id)
        safe_remove(input_path)
        safe_remove(output_path)
    except subprocess.TimeoutExpired:
        await bot.edit_message_text("❌ Vaqt tugadi. Video juda katta.", cid, msg_id)
        safe_remove(input_path)
        safe_remove(output_path)
    except Exception as e:
        logger.error(f"MP3 error: {e}")
        await bot.edit_message_text(friendly_telegram_error(e, operation="MP3 yuborish"), cid, msg_id, parse_mode="HTML")
        safe_remove(input_path)
        safe_remove(output_path)

async def check_ffmpeg_installed():
    try:
        result = await run_in_thread(subprocess.run, ["ffmpeg", "-version"], capture_output=True, timeout=5)
        return result.returncode == 0
    except Exception:
        return False

async def handle_circle_video(cid, input_path, output_path, msg_id):
    try:
        # Video hajmini tekshirish (50MB dan katta bo'lsa xatolik - yuklash cheklovi)
        file_size = os.path.getsize(input_path)
        if file_size > 50 * 1024 * 1024:  # 50MB
            await bot.edit_message_text(
                "❌ Video juda katta (>50MB). Iltimos, kichikroq video yuboring.",
                cid, msg_id, reply_markup=main_menu()
            )
            safe_remove(input_path)
            return

        # 10MB dan katta bo'lsa siqish kerakligini belgilash
        needs_compression = file_size > 10 * 1024 * 1024  # 10MB

        ffmpeg_installed = await check_ffmpeg_installed()
        if not ffmpeg_installed:
            await bot.edit_message_text("❌ FFmpeg o'rnatilmagan.", cid, msg_id, reply_markup=main_menu())
            safe_remove(input_path)
            return

        await bot.edit_message_text("⚡ Video ishlanmoqda...", cid, msg_id)

        # 640x640 kvadrat video yaratish: markazdan kesish (crop), 60 soniya limit
        # scale=640:640:force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2 - kvadrat qilish
        vf_filter = "crop='min(iw,ih)':'min(iw,ih)',scale=640:640:force_original_aspect_ratio=increase,crop=640:640,setsar=1"
        
        if needs_compression:
            # Siqilgan versiya - bitrate kamaytirilgan
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", input_path,
                "-t", "60",  # 60 soniya limit
                "-vf", vf_filter,  # Kvadrat qilish va o'lcham
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-threads", "0", "-b:v", "800k", "-maxrate", "1M", "-bufsize", "2M",
                "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                "-f", "mp4", output_path
            ]
        else:
            # Oddiy versiya
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", input_path,
                "-t", "60",  # 60 soniya limit
                "-vf", vf_filter,  # Kvadrat qilish va o'lcham
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-threads", "0", "-crf", "23", "-pix_fmt", "yuv420p", "-r", "30",
                "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                "-movflags", "+faststart",
                "-f", "mp4", output_path
            ]
        
        result = await run_ffmpeg_async(cmd)

        # Agar muvaffaqiyatsiz bo'lsa, audio'siz urinish
        if result.returncode != 0:
            cmd_fallback = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", input_path,
                "-t", "60",
                "-vf", vf_filter,
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-threads", "0", "-crf", "28", "-pix_fmt", "yuv420p", "-r", "30",
                "-an",  # Audio yo'q
                "-movflags", "+faststart",
                "-f", "mp4", output_path
            ]
            result = await run_ffmpeg_async(cmd_fallback)

        if result.returncode != 0:
            await bot.edit_message_text("❌ Video konvertatsiyada xatolik.", cid, msg_id, reply_markup=main_menu())
            safe_remove(input_path)
            safe_remove(output_path)
            return

        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            await bot.edit_message_text("❌ Video fayl yaratilmadi.", cid, msg_id, reply_markup=main_menu())
            safe_remove(input_path)
            safe_remove(output_path)
            return

        # Chiqarilgan video hajmini tekshirish (Telegram video note limiti ~20MB)
        output_size = os.path.getsize(output_path)
        if output_size > 20 * 1024 * 1024:  # 20MB dan katta bo'lsa siqishga urinish
            await bot.edit_message_text("⚡ Video hajmi katta, qayta siqilmoqda...", cid, msg_id)
            
            compressed_path = output_path.replace('.mp4', '_compressed.mp4')
            cmd_compress = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", output_path,
                "-vf", "scale=480:480:force_original_aspect_ratio=increase,crop=480:480,setsar=1",
                "-c:v", "libx264", "-preset", "ultrafast",
                "-threads", "0", "-b:v", "500k", "-maxrate", "600k",
                "-pix_fmt", "yuv420p", "-r", "24",
                "-c:a", "aac", "-b:a", "64k", "-ar", "44100",
                "-movflags", "+faststart",
                "-f", "mp4", compressed_path
            ]
            compress_result = await run_ffmpeg_async(cmd_compress)
            
            if compress_result.returncode == 0 and os.path.exists(compressed_path):
                safe_remove(output_path)
                output_path = compressed_path
                output_size = os.path.getsize(output_path)
            
            if output_size > 20 * 1024 * 1024:
                await bot.edit_message_text(
                    "❌ Video siqishdan keyin ham juda katta (>20MB). Iltimos, kichikroq video yuboring.",
                    cid, msg_id, reply_markup=main_menu()
                )
                safe_remove(input_path)
                safe_remove(output_path)
                return

        await bot.edit_message_text("📤 Yuborilmoqda...", cid, msg_id)
        
        # Telegram API cheklovi uchun try-except
        try:
            with open(output_path, "rb") as f:
                await bot.send_video_note(cid, f, length=640, reply_markup=main_menu())
            await bot.delete_message(cid, msg_id)
        except Exception as send_error:
            error_str = str(send_error).lower()
            if 'too large' in error_str or 'entity_too_large' in error_str or 'file is too big' in error_str:
                await bot.send_message(
                    cid,
                    "❌ Video juda katta, uni siqishning iloji bo'lmadi. Iltimos, kichikroq video yuboring.",
                    reply_markup=main_menu()
                )
                await bot.delete_message(cid, msg_id)
            else:
                raise send_error

    except subprocess.TimeoutExpired:
        await bot.edit_message_text("❌ Vaqt tugadi. Video juda katta.", cid, msg_id, reply_markup=main_menu())
    except Exception as e:
        logger.error(f"Circle video error: {e}")
        await bot.edit_message_text(friendly_telegram_error(e, operation="media yuborish"), cid, msg_id, parse_mode="HTML", reply_markup=main_menu())
    finally:
        # Har doim temp fayllarni tozalash
        safe_remove(input_path)
        safe_remove(output_path)

# ================= AUTO POST LOOP =================
async def auto_post_loop():
    while True:
        try:
            if AUTO_POST_TEXT:
                users = get_users()
                for u in users:
                    try:
                        await bot.send_message(u, AUTO_POST_TEXT)
                        await asyncio.sleep(0.05)
                    except Exception as e:
                        logger.error(f"Auto post error for {u}: {e}")
        except Exception as e:
            logger.error(f"Auto post loop error: {e}")
        await asyncio.sleep(3600)

# ================= MAIN =================
async def main():
    if not BOT_TOKEN:
        print("💥 FATAL ERROR: BOT_TOKEN environment variable is required!")
        raise ValueError("BOT_TOKEN environment variable is required!")

    print("DEBUG: Token tekshirildi")
    logger.info("🚀 Starting bot on Render...")
    logger.info(f"📁 Temp dir: {TEMP_DIR}")

    # 0. Firebase initialize qilish
    print("[0/5] Firebase Realtime Database boshlanyapti...")
    try:
        from database import initialize_firebase
        firebase_ready = initialize_firebase()
        if firebase_ready:
            print("✅ [0/5] Firebase ulandi!")
        else:
            print("⚠️ [0/5] Firebase ulanmadi, SQLite-only mode")
    except Exception as e:
        print(f"⚠️ [0/5] Firebase xato: {e}")

    # 0b. Premium bazasi (Firebase'dan keyin: kerak bo'lsa premiumlarni Firebase'dan tiklaydi)
    try:
        await run_in_thread(premium.init_db)
        print("✅ Premium bazasi tayyor!")
    except Exception as e:
        print(f"⚠️ Premium baza xato: {e}")

    # 1. Webhookni o'chirish va pollingdan oldin holatini tekshirish
    # Kutilayotgan update'larni saqlaymiz.
    print("[1/5] Webhook tozalanyapti...")
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        webhook_info = await bot.get_webhook_info()
        if webhook_info.url:
            raise RuntimeError(
                f"Webhook hali faol: {webhook_info.url}. "
                "Telegram pollingni webhook bilan bir vaqtda ishlatmaydi."
            )
        print("✅ [1/5] Webhook o'chirilgani tasdiqlandi!")
    except Exception as e:
        logger.exception("Webhookni o'chirish/tekshirish muvaffaqiyatsiz")
        raise RuntimeError(
            "Webhook o'chmadi. Polling xavfsizlik uchun boshlanmadi."
        ) from e

    # 2. Flask server
    print("[2/5] Flask server ishga tushirilmoqda...")
    run_flask_server()
    print("✅ [2/5] Flask ishga tushdi!")

    # 3. Temp dir check
    print("[3/5] Temp directory tekshirilmoqda...")
    try:
        test_file = os.path.join(TEMP_DIR, "startup_test.tmp")
        with open(test_file, "w") as f:
            f.write("test")
        os.remove(test_file)
        print("✅ [3/5] Temp directory OK!")
    except Exception as e:
        print(f"⚠️ [3/5] Temp xato: {e}")

    # 4. Background tasks
    print("[4/5] Background tasks ishga tushirilmoqda...")
    asyncio.create_task(auto_post_loop())
    asyncio.create_task(video_queue_worker())
    asyncio.create_task(periodic_temp_cleanup())
    asyncio.create_task(premium.reminder_loop(bot))   # premium tugashiga 1 kun qolganda eslatma
    print("✅ [4/5] Background tasks tayyor!")

    print("🔥 BOT POLLING BOSHLANDI")
    sys.stdout.flush()

    while True:
        try:
            await bot.infinity_polling(skip_pending=True, timeout=60, request_timeout=60)
        except Exception as e:
            error_text = str(e).lower()
            logger.error(f"❌ Polling error: {e}")
            if "409" in error_text or "conflict" in error_text or "webhook" in error_text:
                logger.critical(
                    "Telegram 409/Webhook conflict. Polling qayta-qayta "
                    "ishga tushirilmaydi. Render'da shu BOT_TOKEN ishlatayotgan "
                    "boshqa service/instance bor-yo'qligini tekshiring."
                )
                raise
            print(f"⚠️ Polling xato: {e}, 5 soniyadan keyin qayta uriniladi...")
            await asyncio.sleep(5)

# ================= ENTRY POINT =================
if __name__ == "__main__":
    print("=" * 60)
    print("🔥 BOT STARTING")
    print("=" * 60)
    try:
        asyncio.run(main())  # ← TO'G'RI USUL
    except KeyboardInterrupt:
        print("👋 Bot stopped by user")
    except Exception as e:
        import traceback
        print(f"💥 FATAL: {e}")
        print(traceback.format_exc())
        sys.exit(1)
