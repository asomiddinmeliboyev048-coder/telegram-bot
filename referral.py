"""MatnOvozBot referral tizimi: har 2 ta yangi foydalanuvchi uchun 7 kun Premium."""
import os
import sqlite3
import threading
from urllib.parse import quote

from telebot import types

DB_PATH = os.path.join(os.getenv("RENDER_DISK_PATH", os.getcwd()), "referrals.db")
_LOCK = threading.RLock()
BOT_USERNAME = None


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with _LOCK, _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_users (
                user_id INTEGER PRIMARY KEY,
                is_new INTEGER NOT NULL,
                referrer_id INTEGER,
                processed INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referrals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER NOT NULL,
                referred_id INTEGER NOT NULL UNIQUE,
                created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS referral_rewards (
                referrer_id INTEGER NOT NULL,
                pair_number INTEGER NOT NULL,
                created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                PRIMARY KEY (referrer_id, pair_number)
            )
        """)


def register_start(user_id, referrer_id=None, is_new_user=False):
    """Birinchi /start ni qayd etadi; avvalgi foydalanuvchiga referral qo'shilmaydi."""
    if referrer_id == user_id:
        referrer_id = None
    with _LOCK, _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO referral_users (user_id, is_new, referrer_id, processed) VALUES (?, ?, ?, ?)",
            (int(user_id), 1 if is_new_user else 0, referrer_id, 0 if is_new_user else 1),
        )


def complete_signup(user_id):
    """Obuna/start muvaffaqiyatli bo'lgach referralni bir marta hisoblaydi."""
    with _LOCK, _connect() as conn:
        row = conn.execute(
            "SELECT is_new, referrer_id, processed FROM referral_users WHERE user_id=?",
            (int(user_id),),
        ).fetchone()
        if not row or not row["is_new"] or row["processed"]:
            return None
        conn.execute(
            "UPDATE referral_users SET processed=1 WHERE user_id=? AND processed=0",
            (int(user_id),),
        )
        referrer_id = row["referrer_id"]
        if not referrer_id or int(referrer_id) == int(user_id):
            return None
        conn.execute(
            "INSERT OR IGNORE INTO referrals (referrer_id, referred_id) VALUES (?, ?)",
            (int(referrer_id), int(user_id)),
        )
        inserted = conn.execute("SELECT changes()").fetchone()[0]
        if not inserted:
            return None
        invite_count = conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (int(referrer_id),)
        ).fetchone()[0]
        rewarded_pairs = conn.execute(
            "SELECT COUNT(*) FROM referral_rewards WHERE referrer_id=?", (int(referrer_id),)
        ).fetchone()[0]
        reward_earned = invite_count // 2 > rewarded_pairs
        if reward_earned:
            conn.execute(
                "INSERT INTO referral_rewards (referrer_id, pair_number) VALUES (?, ?)",
                (int(referrer_id), rewarded_pairs + 1),
            )
        return {
            "referrer_id": int(referrer_id),
            "invite_count": int(invite_count),
            "reward_earned": bool(reward_earned),
        }


def get_progress(user_id):
    with _LOCK, _connect() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (int(user_id),)
        ).fetchone()[0]
        rewarded = conn.execute(
            "SELECT COUNT(*) FROM referral_rewards WHERE referrer_id=?", (int(user_id),)
        ).fetchone()[0]
    return int(total), int(total - rewarded * 2)


def _invite_message(bot_username, user_id, total, progress):
    link = f"https://t.me/{bot_username}?start=ref_{user_id}"
    share_text = (
        "🎁 MatnOvozBot orqali 2 nafar yangi do‘stingizni taklif qiling "
        "va 7 kunlik Premiumni bepul oling! Botga qo‘shiling:"
    )
    share_url = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote(share_text, safe="")
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📤 Do‘stlarga ulashish", url=share_url))
    kb.add(types.InlineKeyboardButton("🤖 Botga o‘tish", url=link))
    return (
        "🎁 <b>DO‘STLARINGIZNI TAKLIF QILING — PREMIUM OLING!</b>\n\n"
        "Har 2 nafar yangi do‘stingiz botga shaxsiy havolangiz orqali kirib, "
        "/start ni muvaffaqiyatli bosganda sizga <b>7 kunlik Premium</b> avtomatik beriladi.\n\n"
        f"👥 Jami takliflaringiz: <b>{total}</b> ta\n"
        f"🎯 Keyingi mukofotgacha: <b>{progress}/2</b> ta\n\n"
        "🔗 <b>Sizning shaxsiy havolangiz:</b>\n"
        f"<code>{link}</code>\n\n"
        "✅ Faqat botga avval kirmagan yangi foydalanuvchilar hisoblanadi.\n"
        "🔁 Har 2 ta yangi do‘stdan keyin yana 7 kunlik Premium olishingiz mumkin."
    ), kb


async def send_invite_message(bot, chat_id, user_id):
    global BOT_USERNAME
    if not BOT_USERNAME:
        me = await bot.get_me()
        BOT_USERNAME = me.username
    total, progress = get_progress(user_id)
    message, keyboard = _invite_message(BOT_USERNAME, user_id, total, progress)
    await bot.send_message(chat_id, message, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True)


def setup(bot):
    init_db()

    @bot.message_handler(func=lambda m: m.text == "🎁 Do‘stlarni taklif qilish")
    async def referral_menu(message):
        await send_invite_message(bot, message.chat.id, message.from_user.id)

    @bot.callback_query_handler(func=lambda c: c.data == "referral_open")
    async def referral_callback(call):
        await bot.answer_callback_query(call.id)
        await send_invite_message(bot, call.message.chat.id, call.from_user.id)
