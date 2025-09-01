# handlers/name.py
"""
Improved /name handler with robust auto-detection for existing drop messages,
plus safe sending helper to avoid ENTITY_BOUNDS_INVALID.

Features:
- /name (reply): reveal drop name for COST (10,000 💎). Auto-detect waifu id from caption/file/name.
- Admin inline candidate buttons if auto-detection finds possible matches.
- /registerdrop (reply, admin): manually register a drop message to waifu_id.
- /unregisterdrop (reply, admin): remove registration.
- Uses safe_send to avoid entity parsing errors.
"""

from datetime import datetime
import re
from typing import List, Optional
from pyrogram import filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.errors import RPCError
from config import app, Config
from database import Database

COST = 10_000
db = Database()


# ---------------- DB setup ----------------
def ensure_active_drops_table():
    db.cursor.execute("""
        CREATE TABLE IF NOT EXISTS active_drops (
            chat_id INTEGER,
            message_id INTEGER,
            waifu_id INTEGER,
            revealed INTEGER DEFAULT 0,
            revealed_by INTEGER,
            revealed_at TEXT,
            PRIMARY KEY (chat_id, message_id)
        )
    """)
    db.conn.commit()

ensure_active_drops_table()


# ---------------- Helpers ----------------
def now_iso():
    return datetime.utcnow().isoformat()


def is_admin(uid: int) -> bool:
    try:
        if getattr(Config, "OWNER_ID", None) and int(uid) == int(Config.OWNER_ID):
            return True
        admins = getattr(Config, "ADMINS", []) or []
        return int(uid) in [int(x) for x in admins]
    except Exception:
        return False


def extract_message_id(msg: Message) -> Optional[int]:
    if not msg:
        return None
    return getattr(msg, "message_id", None) or getattr(msg, "id", None)


async def safe_send(client, chat_id: int, text: str, reply_to: Optional[int] = None):
    """
    Send plain text with parse_mode disabled and safe fallbacks to avoid ENTITY_BOUNDS_INVALID.
    """
    try:
        return await client.send_message(chat_id, text, parse_mode=None, reply_to_message_id=reply_to)
    except RPCError:
        try:
            safe_text = text.replace("`", "'")
            return await client.send_message(chat_id, safe_text, parse_mode=None, reply_to_message_id=reply_to)
        except Exception:
            return None
    except Exception:
        try:
            safe_text = text.replace("`", "'")
            return await client.send_message(chat_id, safe_text, parse_mode=None, reply_to_message_id=reply_to)
        except Exception:
            return None


def get_total_balance(user_id: int) -> int:
    try:
        daily, weekly, monthly, total, last_claim, given = db.get_crystals(user_id)
        return int(total)
    except Exception:
        try:
            db.cursor.execute("SELECT daily_crystals, weekly_crystals, monthly_crystals, given_crystals FROM users WHERE user_id = ?", (user_id,))
            r = db.cursor.fetchone()
            if not r:
                return 0
            return sum(int(x or 0) for x in r)
        except Exception:
            return 0


def deduct_crystals(user_id: int, amount: int) -> bool:
    if amount <= 0:
        return True
    # quick total check
    try:
        _, _, _, total, _, _ = db.get_crystals(user_id)
        if total < amount:
            return False
    except Exception:
        db.cursor.execute("SELECT daily_crystals, weekly_crystals, monthly_crystals, given_crystals FROM users WHERE user_id = ?", (user_id,))
        row = db.cursor.fetchone()
        if not row or sum(int(x or 0) for x in row) < amount:
            return False

    remaining = int(amount)
    cols = ["daily_crystals", "weekly_crystals", "monthly_crystals", "given_crystals"]
    try:
        db.cursor.execute("BEGIN IMMEDIATE")
        for col in cols:
            db.cursor.execute(f"SELECT {col} FROM users WHERE user_id = ?", (user_id,))
            r = db.cursor.fetchone()
            value = int(r[0]) if r and r[0] is not None else 0
            if value <= 0:
                continue
            deduction = min(value, remaining)
            db.cursor.execute(f"UPDATE users SET {col} = {col} - ? WHERE user_id = ?", (deduction, user_id))
            remaining -= deduction
            if remaining <= 0:
                break
        if remaining > 0:
            db.conn.rollback()
            return False
        db.conn.commit()
        return True
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
        return False


def waifu_by_id(wid: int):
    db.cursor.execute("SELECT id, name, anime, rarity, event, media_type, media_file, media_file_id FROM waifu_cards WHERE id = ?", (wid,))
    return db.cursor.fetchone()


async def send_preview(client, chat_id, waifu_row, caption):
    """Send photo/video preview if available, else text."""
    if not waifu_row:
        await safe_send(client, chat_id, caption)
        return
    media_type = waifu_row[5]
    file = waifu_row[6] or waifu_row[7]
    try:
        if file and media_type == "photo":
            await client.send_photo(chat_id, file, caption=caption)
            return
        if file and media_type == "video":
            await client.send_video(chat_id, file, caption=caption)
            return
    except Exception:
        pass
    await safe_send(client, chat_id, caption)


# ---------------- Auto-detection helpers ----------------
def try_extract_waifu_id_from_text(text: str) -> Optional[int]:
    if not text:
        return None
    patterns = [
        r"\bID[:#\s]+(\d{1,10})\b",
        r"\bWaifu\s*ID[:#\s]+(\d{1,10})\b",
        r"\bWaifu\s*#\s*(\d{1,10})\b",
        r"\bcard[:#\s]+(\d{1,10})\b",
        r"\bCard[:#\s]+(\d{1,10})\b",
        r"\bwaifu[:#\s]+(\d{1,10})\b",
        r"\b(\d{3,6})\b"
    ]
    for p in patterns:
        m = re.search(p, text, flags=re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except Exception:
                continue
    return None


def find_waifu_by_file_id(file_id: str) -> Optional[int]:
    if not file_id:
        return None
    try:
        db.cursor.execute("SELECT id FROM waifu_cards WHERE media_file_id = ? OR media_file = ? LIMIT 1", (file_id, file_id))
        row = db.cursor.fetchone()
        if row:
            return int(row[0])
    except Exception:
        pass
    return None


def search_waifu_by_name_candidates(text: str, limit: int = 5) -> List[tuple]:
    """Return up to `limit` (id, name) rows matching tokens in text (best-effort)."""
    if not text:
        return []
    words = re.findall(r"[A-Za-z0-9]{3,}", text)
    seen = set()
    candidates = []
    try:
        for w in words:
            token = w.strip()
            if len(token) < 3:
                continue
            like = f"%{token}%"
            db.cursor.execute("SELECT id, name FROM waifu_cards WHERE name LIKE ? COLLATE NOCASE LIMIT ?", (like, limit))
            rows = db.cursor.fetchall()
            for r in rows:
                if r and r[0] not in seen:
                    seen.add(r[0])
                    candidates.append((int(r[0]), r[1]))
                    if len(candidates) >= limit:
                        return candidates
    except Exception:
        pass
    return candidates


def register_drop(chat_id: int, message_id: int, waifu_id: int) -> bool:
    try:
        db.cursor.execute("INSERT OR REPLACE INTO active_drops (chat_id, message_id, waifu_id, revealed) VALUES (?, ?, ?, 0)",
                          (chat_id, message_id, waifu_id))
        db.conn.commit()
        return True
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
        return False


def unregister_drop(chat_id: int, message_id: int) -> bool:
    try:
        db.cursor.execute("DELETE FROM active_drops WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
        db.conn.commit()
        return True
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass
        return False


# ---------------- Callback: admin picks candidate to register ----------------
@app.on_callback_query(filters.regex(r"^registerdrop_autoid:(-?\d+):(\d+):(\d+)$"))
async def registerdrop_autoid_cb(client, callback: CallbackQuery):
    try:
        chat_id = int(callback.matches[0].group(1))
        msg_id = int(callback.matches[0].group(2))
        waifu_id = int(callback.matches[0].group(3))
    except Exception:
        await callback.answer("Invalid data.", show_alert=True)
        return

    uid = callback.from_user.id
    if not is_admin(uid):
        await callback.answer("Only admins can register drops this way.", show_alert=True)
        return

    if waifu_id == 0:
        try:
            await callback.message.edit_text("Canceled.")
        except Exception:
            pass
        await callback.answer("Cancelled.")
        return

    ok = register_drop(chat_id, msg_id, waifu_id)
    if ok:
        await callback.answer("✅ Drop registered.", show_alert=False)
        try:
            await callback.message.edit_text("✅ Drop registered (admin action).")
        except Exception:
            pass
    else:
        await callback.answer("Failed to register drop (DB error).", show_alert=True)


# ---------------- /name handler ----------------
@app.on_message(filters.command("name"))
async def name_reveal_handler(client, message: Message):
    if not message.reply_to_message:
        await safe_send(client, message.chat.id, "❗ Reply to the drop message with `/name` to reveal. Cost: 10,000 💎.", reply_to=extract_message_id(message))
        return

    reply_msg = message.reply_to_message
    chat_id = message.chat.id
    message_id = extract_message_id(reply_msg)
    if message_id is None:
        await safe_send(client, chat_id, "⚠️ Cannot determine replied message ID. Update Pyrogram or try again.", reply_to=extract_message_id(message))
        return

    user = message.from_user
    if not user:
        return

    # lookup active_drop
    db.cursor.execute("SELECT waifu_id, revealed, revealed_by, revealed_at FROM active_drops WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
    row = db.cursor.fetchone()

    waifu_id = None
    revealed = 0
    if row:
        waifu_id, revealed, revealed_by, revealed_at = row

    # if not registered, auto-detect
    if not waifu_id:
        candidate_text = ""
        if getattr(reply_msg, "text", None):
            candidate_text += reply_msg.text + "\n"
        if getattr(reply_msg, "caption", None):
            candidate_text += reply_msg.caption + "\n"

        extracted_id = try_extract_waifu_id_from_text(candidate_text)
        if extracted_id:
            waifu_id = extracted_id
            register_drop(chat_id, message_id, waifu_id)
        else:
            # try match by media file_id
            file_id = None
            try:
                if getattr(reply_msg, "photo", None):
                    file_id = reply_msg.photo[-1].file_id
                elif getattr(reply_msg, "video", None):
                    file_id = reply_msg.video.file_id
                elif getattr(reply_msg, "animation", None):
                    file_id = reply_msg.animation.file_id
                elif getattr(reply_msg, "document", None):
                    file_id = reply_msg.document.file_id
            except Exception:
                file_id = None

            if file_id:
                match_id = find_waifu_by_file_id(file_id)
                if match_id:
                    waifu_id = match_id
                    register_drop(chat_id, message_id, waifu_id)

    # still no waifu_id -> fuzzy name search and admin buttons
    if not waifu_id:
        candidate_text = ""
        if getattr(reply_msg, "text", None):
            candidate_text += reply_msg.text + "\n"
        if getattr(reply_msg, "caption", None):
            candidate_text += reply_msg.caption + "\n"

        candidates = search_waifu_by_name_candidates(candidate_text, limit=5)
        if candidates:
            kb_rows = []
            for wid, name in candidates:
                kb_rows.append([InlineKeyboardButton(f"{name} (#{wid})", callback_data=f"registerdrop_autoid:{chat_id}:{message_id}:{wid}")])
            kb_rows.append([InlineKeyboardButton("Cancel", callback_data=f"registerdrop_autoid:{chat_id}:{message_id}:0")])
            kb = InlineKeyboardMarkup(kb_rows)
            await safe_send(client, chat_id,
                            "I couldn't auto-find an exact waifu ID, but I found these candidate waifus based on the drop text.\n\n"
                            "If you're an admin, tap the correct waifu to register this drop. Otherwise, ask an admin to register it.",
                            reply_to=extract_message_id(message))
            try:
                await client.send_message(chat_id, "Select candidate to register (admins only):", reply_markup=kb)
            except Exception:
                pass
            return
        else:
            await safe_send(client, chat_id,
                            "❗️ No active drop found for that message and I couldn't auto-detect the waifu.\n\n"
                            "If you're an admin, reply to the drop and run:\n`/registerdrop <waifu_id>`",
                            reply_to=extract_message_id(message))
            return

    # if revealed already
    if int(revealed or 0) == 1:
        revealer_text = f"by user ID {revealed_by}" if revealed_by else "previously"
        await safe_send(client, chat_id, f"ℹ️ This drop was already revealed {revealer_text} at {revealed_at}.", reply_to=extract_message_id(message))
        return

    # charge user
    total_balance = get_total_balance(user.id)
    if total_balance < COST:
        await safe_send(client, chat_id, f"❌ You need {COST:,} 💎 to reveal the name. Your balance: {total_balance:,} 💎.", reply_to=extract_message_id(message))
        return

    ok = deduct_crystals(user.id, COST)
    if not ok:
        await safe_send(client, chat_id, "❌ Failed to deduct crystals (insufficient funds or DB error).", reply_to=extract_message_id(message))
        return

    # reveal
    waifu = waifu_by_id(waifu_id)
    waifu_name = waifu[1] if waifu else f"Waifu ID {waifu_id}"
    try:
        db.cursor.execute("UPDATE active_drops SET revealed = 1, revealed_by = ?, revealed_at = ? WHERE chat_id = ? AND message_id = ?",
                          (user.id, now_iso(), chat_id, message_id))
        db.conn.commit()
    except Exception:
        try:
            db.conn.rollback()
        except Exception:
            pass

    caption = f"🔓 Name Revealed!\n\nThis drop is: **{waifu_name}**\nRevealed by: {user.first_name} (ID: {user.id})\nCost: {COST:,} 💎"
    try:
        await send_preview(client, chat_id, waifu, caption)
    except Exception:
        await safe_send(client, chat_id, caption, reply_to=extract_message_id(message))

    try:
        db.log_event("name_reveal", user_id=user.id, chat_id=chat_id, details=f"waifu_id={waifu_id} cost={COST}")
    except Exception:
        pass


# ---------------- Admin commands to register/unregister drops ----------------
@app.on_message(filters.command("registerdrop"))
async def registerdrop_cmd(client, message: Message):
    sender = message.from_user
    if not sender or not is_admin(sender.id):
        await safe_send(client, message.chat.id, "❌ You are not authorized. (admin/owner only)", reply_to=extract_message_id(message))
        return

    if not message.reply_to_message:
        await safe_send(client, message.chat.id, "❗ Reply to the drop message and use `/registerdrop <waifu_id>`", reply_to=extract_message_id(message))
        return

    parts = (message.text or "").strip().split()
    if len(parts) < 2:
        await safe_send(client, message.chat.id, "Usage: reply to the drop message and run: `/registerdrop <waifu_id>`", reply_to=extract_message_id(message))
        return

    try:
        waifu_id = int(parts[1])
    except Exception:
        await safe_send(client, message.chat.id, "Invalid waifu id. It must be an integer.", reply_to=extract_message_id(message))
        return

    reply_msg = message.reply_to_message
    message_id = extract_message_id(reply_msg)
    if message_id is None:
        await safe_send(client, message.chat.id, "⚠️ Cannot determine the replied message ID.", reply_to=extract_message_id(message))
        return

    ok = register_drop(message.chat.id, message_id, waifu_id)
    if ok:
        await safe_send(client, message.chat.id, f"✅ Registered drop message (msg_id={message_id}) as waifu ID {waifu_id}.", reply_to=extract_message_id(message))
    else:
        await safe_send(client, message.chat.id, "❌ Failed to register drop (DB error).", reply_to=extract_message_id(message))


@app.on_message(filters.command("unregisterdrop"))
async def unregisterdrop_cmd(client, message: Message):
    sender = message.from_user
    if not sender or not is_admin(sender.id):
        await safe_send(client, message.chat.id, "❌ You are not authorized. (admin/owner only)", reply_to=extract_message_id(message))
        return

    if not message.reply_to_message:
        await safe_send(client, message.chat.id, "❗ Reply to the drop message and use `/unregisterdrop`", reply_to=extract_message_id(message))
        return

    reply_msg = message.reply_to_message
    message_id = extract_message_id(reply_msg)
    if message_id is None:
        await safe_send(client, message.chat.id, "⚠️ Cannot determine the replied message ID.", reply_to=extract_message_id(message))
        return

    ok = unregister_drop(message.chat.id, message_id)
    if ok:
        await safe_send(client, message.chat.id, f"✅ Unregistered drop message (msg_id={message_id}).", reply_to=extract_message_id(message))
    else:
        await safe_send(client, message.chat.id, "❌ Failed to unregister drop (DB error).", reply_to=extract_message_id(message))
