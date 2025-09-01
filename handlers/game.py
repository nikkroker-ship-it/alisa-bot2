# handlers/game.py
"""
Mini games with rewards.

Commands:
    /dart       -> Throw a dart 🎯 (+500 💎 on win)
    /football   -> Kick a football ⚽️ (+500 💎 on win)
    /basketball -> Shoot a basketball 🏀 (+500 💎 on win)
    /dice       -> Roll a dice 🎲 (+500 💎 on win)

Rules:
 - 50/50 win chance
 - Reward on win: +500 crystals (credited via db.add_crystals(user_id, given=500))
 - 2 minute cooldown per user across all games
 - Uses existing database (adds a small table game_cooldowns to track last play)
"""

from datetime import datetime, timedelta
import random

try:
    from main import app
except Exception:
    # fallback if your project exposes `app` from config
    from config import app

from pyrogram import filters
from database import Database

db = Database()

# create cooldown table if not exists
db.cursor.execute("""
CREATE TABLE IF NOT EXISTS game_cooldowns (
    user_id INTEGER PRIMARY KEY,
    last_play_iso TEXT
)
""")
db.conn.commit()

COOLDOWN_SECONDS = 2 * 60  # 2 minutes
REWARD = 500


def _can_play(user_id: int):
    """Return (allowed: bool, seconds_left: int)."""
    db.cursor.execute("SELECT last_play_iso FROM game_cooldowns WHERE user_id = ?", (user_id,))
    row = db.cursor.fetchone()
    if not row or not row[0]:
        return True, 0
    try:
        last = datetime.fromisoformat(row[0])
    except Exception:
        # bad data -> allow and reset
        return True, 0
    diff = datetime.utcnow() - last
    left = COOLDOWN_SECONDS - int(diff.total_seconds())
    if left <= 0:
        return True, 0
    return False, left


def _set_play_time(user_id: int):
    now_iso = datetime.utcnow().isoformat()
    db.cursor.execute("INSERT OR REPLACE INTO game_cooldowns (user_id, last_play_iso) VALUES (?, ?)", (user_id, now_iso))
    db.conn.commit()


def _credit_user(user_id: int, amount: int):
    """
    Credit crystals to user.
    We use existing db.add_crystals(user_id, given=amount) to keep consistent with other handlers.
    """
    db.add_crystals(user_id, given=amount)
    db.log_event("game_reward", user_id=user_id, details=f"amount={amount}")


def _get_user_total(user_id: int):
    """Return user's total crystals (daily+weekly+monthly+given)."""
    daily, weekly, monthly, total, last_claim, given = db.get_crystals(user_id)
    # get_crystals returns (daily, weekly, monthly, total, last_claim, given)
    return total


async def _play_game_handler(client, message, game_name: str, emoji: str):
    user = message.from_user
    user_id = user.id

    # ensure user row exists
    db.add_user(user_id, username=user.username if hasattr(user, "username") else None, first_name=user.first_name if hasattr(user, "first_name") else None)

    allowed, left = _can_play(user_id)
    if not allowed:
        minutes = left // 60
        seconds = left % 60
        await message.reply_text(f"⏳ You are on cooldown. Try again in {minutes}m {seconds}s.")
        return

    # 50/50 chance
    win = random.choice([True, False])

    _set_play_time(user_id)  # set cooldown immediately

    if win:
        _credit_user(user_id, REWARD)
        new_total = _get_user_total(user_id)
        await message.reply_text(f"{emoji} You played *{game_name}* — 🎉 You won! +{REWARD} 💎\nYour new balance: {new_total:,} 💎")
    else:
        # loss: no reward, just tell user
        new_total = _get_user_total(user_id)
        await message.reply_text(f"{emoji} You played *{game_name}* — 😢 You lost this round. Better luck next time!\nYour balance: {new_total:,} 💎")


# Individual command handlers
@app.on_message(filters.command("dart"))
async def dart_handler(client, message):
    await _play_game_handler(client, message, "Dart", "🎯")


@app.on_message(filters.command("football"))
async def football_handler(client, message):
    await _play_game_handler(client, message, "Football", "⚽️")


@app.on_message(filters.command("basketball"))
async def basketball_handler(client, message):
    await _play_game_handler(client, message, "Basketball", "🏀")


@app.on_message(filters.command("dice"))
async def dice_handler(client, message):
    await _play_game_handler(client, message, "Dice", "🎲")
