import os
import re
import io
import time
import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler

import numpy as np
from PIL import Image
from telegram import (
    Update,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# In-memory configuration & logs
CHAT_SETTINGS = {}
DEFAULT_SETTINGS = {
    "enabled": True,
    "threshold": 0.65,  # Skin/NSFW sensitivity (0.1 = strict, 1.0 = lenient)
    "mute_minutes": 5,
    "auto_delete_sec": 10,
}

USER_STRIKES = {}  # {(chat_id, user_id): int}
MOD_LOGS = deque(maxlen=50)
STATS = {
    "scanned_media": 0,
    "scanned_text": 0,
    "deleted": 0,
    "muted": 0,
    "kicked": 0,
}

NSFW_TEXT_PATTERNS = [
    r"\b(nsfw|porn|pornhub|xvideos|xnxx|xxx|nude|nudes|sex|18\+|boobs|tits|dick|cock|pussy|fuck|fucking|bitch|slut|whore|hentai|onlyfans|camgirl|stripchat)\b",
    r"(t\.me/\+|https?://\S*(porn|xxx|sex|nude|18\+|onlyfans)\S*)",
]


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"NSFW Guard Ultra-Fast Bot is Active!")

    def log_message(self, format, *args):
        return


def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()


def get_cfg(chat_id: int) -> dict:
    if chat_id not in CHAT_SETTINGS:
        CHAT_SETTINGS[chat_id] = DEFAULT_SETTINGS.copy()
    return CHAT_SETTINGS[chat_id]


def record_log(chat_title: str, user_name: str, user_id: int, action: str, item_type: str, score: float = 0.0):
    ts = datetime.now().strftime("%H:%M:%S")
    score_str = f" ({score:.2f})" if score > 0 else ""
    entry = f"[{ts}] {action} | {user_name} [{user_id}] | {item_type}{score_str} in {chat_title}"
    MOD_LOGS.appendleft(entry)


async def auto_delete_later(message, delay: int = 10):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


def analyze_image_nsfw_score(image_bytes: bytes) -> float:
    """
    Ultra-fast (<15ms) YCbCr + HSV skin-tone & exposure density detector
    tuned for Render Free Tier without heavy RAM spikes.
    """
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        # Resize to 160x160 for millisecond processing
        img = img.resize((160, 160), Image.Resampling.BILINEAR)
        arr = np.asarray(img, dtype=np.float32)

        R = arr[:, :, 0]
        G = arr[:, :, 1]
        B = arr[:, :, 2]

        # RGB & YCbCr skin-tone rules
        Y = 0.299 * R + 0.587 * G + 0.114 * B
        Cb = 128 - 0.168736 * R - 0.331264 * G + 0.5 * B
        Cr = 128 + 0.5 * R - 0.418688 * G - 0.081312 * B

        rgb_cond = (R > 95) & (G > 40) & (B > 20) & (R > G) & (R > B) & (np.abs(R - G) > 15)
        ycbcr_cond = (Y > 80) & (Cb >= 77) & (Cb <= 127) & (Cr >= 133) & (Cr <= 173)

        skin_mask = rgb_cond & ycbcr_cond
        # Focus slightly higher weight on center frame where subjects appear
        center_mask = skin_mask[25:135, 25:135]

        total_ratio = float(np.mean(skin_mask))
        center_ratio = float(np.mean(center_mask))

        # Weighted NSFW exposure score (0.0 to 1.0)
        score = min(1.0, (total_ratio * 0.65) + (center_ratio * 0.75))
        return round(score, 3)
    except Exception as e:
        logger.error(f"Image analysis error: {e}")
        return 0.0


# --- UI Keyboards & Texts ---

def get_main_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📊 Live Status", callback_data="nav_status"),
            InlineKeyboardButton("📜 Action Logs", callback_data="nav_logs"),
        ],
        [
            InlineKeyboardButton("🎯 Sensitivity (/nsfw)", callback_data="nav_settings"),
            InlineKeyboardButton("📖 Rules & Help", callback_data="nav_help"),
        ],
        [
            InlineKeyboardButton(
                "➕ Add Bot to Group",
                url=f"https://t.me/{bot_username}?startgroup=true",
            )
        ],
    ])


def get_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    cfg = get_cfg(chat_id)
    toggle_label = "🟢 Guard: ON (Tap to Pause)" if cfg["enabled"] else "🔴 Guard: OFF (Tap to Enable)"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle_label, callback_data="act_toggle")],
        [
            InlineKeyboardButton("🔥 Strict (0.45)", callback_data="thresh_0.45"),
            InlineKeyboardButton("⚖️ Balanced (0.65)", callback_data="thresh_0.65"),
            InlineKeyboardButton("🛡️ Lenient (0.80)", callback_data="thresh_0.80"),
        ],
        [InlineKeyboardButton("🔙 Back to Control Panel", callback_data="nav_main")],
    ])


def get_back_keyboard(refresh_target: str = None) -> InlineKeyboardMarkup:
    row = []
    if refresh_target:
        row.append(InlineKeyboardButton("🔄 Refresh", callback_data=refresh_target))
    row.append(InlineKeyboardButton("🔙 Main Menu", callback_data="nav_main"))
    return InlineKeyboardMarkup([row])


def render_main_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    status = "🟢 ACTIVE" if cfg["enabled"] else "🔴 PAUSED"
    return (
        "🛡️ **NSFW GUARD PRO — CONTROL PANEL**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "Real-time 18+ image, sticker, GIF & text moderation engine.\n\n"
        f"• **System Status:** {status}\n"
        f"• **NSFW Threshold:** `{cfg['threshold']}`\n"
        "• **1st Offense:** `Instant Delete + 5 Min Mute`\n"
        "• **2nd Offense:** `Instant Delete + Instant Kick`\n"
        "• **Alert Cleanup:** `Auto-deletes in 10s`\n\n"
        "👇 **Use the buttons below to inspect logs or adjust sensitivity:**"
    )


def render_status_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    state = "🟢 Online & Scanning" if cfg["enabled"] else "🔴 Disabled"
    return (
        "📊 **LIVE MODERATION STATUS & STATS**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Chat Guard:** {state}\n"
        f"• **Current Threshold:** `{cfg['threshold']}`\n"
        f"• **Mute Duration:** `{cfg['mute_minutes']} Minutes`\n\n"
        "⚡ **Real-Time Counters:**\n"
        f"• **Images / Stickers Scanned:** `{STATS['scanned_media']}`\n"
        f"• **Text Messages Scanned:** `{STATS['scanned_text']}`\n"
        f"• **18+ Content Deleted:** `{STATS['deleted']}`\n"
        f"• **Users Muted (1st Strike):** `{STATS['muted']}`\n"
        f"• **Users Kicked (2nd Strike):** `{STATS['kicked']}`"
    )


def render_logs_text() -> str:
    if not MOD_LOGS:
        return (
            "📜 **MODERATION & ACTION LOGS**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n"
            "_No violations logged yet. Everything is clean!_"
        )
    lines = "\n".join([f"• `{entry}`" for entry in list(MOD_LOGS)[:15]])
    return (
        "📜 **RECENT VIOLATION LOGS (Last 15)**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{lines}"
    )


def render_help_text() -> str:
    return (
        "📖 **HOW THIS BOT WORKS**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "**1. Required Group Permissions:**\n"
        "Add this bot as **Admin** with:\n"
        "• `Delete Messages`\n"
        "• `Ban Users` (required to Mute & Kick offenders)\n\n"
        "**2. Automatic Enforcement:**\n"
        "• **1st Violation:** Media/text is deleted in milliseconds, and user is **Muted for 5 minutes**.\n"
        "• **2nd Violation:** Media/text is deleted in milliseconds, and user is **Kicked from the group**.\n\n"
        "**3. Commands:**\n"
        "• `/start` — Open button control panel\n"
        "• `/nsfw 0.65` — Adjust sensitivity (`0.1` strict to `1.0` lenient)\n"
        "• `/status` — View live scan & action counts\n"
        "• `/logs` — View recent muted & kicked users"
    )


async def post_init(application: Application):
    await application.bot.set_my_commands([
        BotCommand("start", "Open full button control panel"),
        BotCommand("nsfw", "Set sensitivity threshold (e.g. /nsfw 0.65)"),
        BotCommand("status", "View live stats & protection state"),
        BotCommand("logs", "Check recent deleted, muted & kicked logs"),
        BotCommand("help", "Setup guide & rules"),
    ])


# --- Command & Button Handlers ---

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    me = await context.bot.get_me()
    await update.message.reply_text(
        render_main_text(chat_id),
        reply_markup=get_main_keyboard(me.username),
        parse_mode="Markdown",
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        render_status_text(chat_id),
        reply_markup=get_back_keyboard("nav_status"),
        parse_mode="Markdown",
    )


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        render_logs_text(),
        reply_markup=get_back_keyboard("nav_logs"),
        parse_mode="Markdown",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        render_help_text(),
        reply_markup=get_back_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_nsfw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    cfg = get_cfg(chat_id)

    if not context.args:
        await update.message.reply_text(
            f"🎯 **NSFW Sensitivity Threshold:** `{cfg['threshold']}`\n"
            "Tap a preset below or type `/nsfw 0.65` (`0.1` = strict, `1.0` = lenient):",
            reply_markup=get_settings_keyboard(chat_id),
            parse_mode="Markdown",
        )
        return

    arg = context.args[0].lower()
    if arg == "on":
        cfg["enabled"] = True
        m = await update.message.reply_text("🟢 **NSFW Guard ENABLED.**", parse_mode="Markdown")
        asyncio.create_task(auto_delete_later(m, 10))
    elif arg == "off":
        cfg["enabled"] = False
        m = await update.message.reply_text("🔴 **NSFW Guard PAUSED.**", parse_mode="Markdown")
        asyncio.create_task(auto_delete_later(m, 10))
    else:
        try:
            val = float(arg)
            if 0.1 <= val <= 1.0:
                cfg["threshold"] = val
                cfg["enabled"] = True
                m = await update.message.reply_text(
                    f"✅ **Threshold updated to `{val}`** _(Auto-deletes in 10s)_",
                    parse_mode="Markdown",
                )
                asyncio.create_task(auto_delete_later(m, 10))
            else:
                await update.message.reply_text("⚠️ Enter a value between `0.1` and `1.0`.", parse_mode="Markdown")
        except ValueError:
            await update.message.reply_text("⚠️ Invalid input. Example: `/nsfw 0.65`", parse_mode="Markdown")


async def on_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    data = query.data
    cfg = get_cfg(chat_id)

    if data == "nav_main":
        me = await context.bot.get_me()
        await query.edit_message_text(
            render_main_text(chat_id),
            reply_markup=get_main_keyboard(me.username),
            parse_mode="Markdown",
        )
    elif data == "nav_status":
        await query.edit_message_text(
            render_status_text(chat_id),
            reply_markup=get_back_keyboard("nav_status"),
            parse_mode="Markdown",
        )
    elif data == "nav_logs":
        await query.edit_message_text(
            render_logs_text(),
            reply_markup=get_back_keyboard("nav_logs"),
            parse_mode="Markdown",
        )
    elif data == "nav_help":
        await query.edit_message_text(
            render_help_text(),
            reply_markup=get_back_keyboard(),
            parse_mode="Markdown",
        )
    elif data == "nav_settings":
        await query.edit_message_text(
            "🎯 **ADJUST NSFW SENSITIVITY THRESHOLD**\n"
            "━━━━━━━━━━━━━━━━━━━━━━━\n"
            "Lower threshold = catches more skin/NSFW strictly.\n"
            "Higher threshold = flags only explicit exposure.",
            reply_markup=get_settings_keyboard(chat_id),
            parse_mode="Markdown",
        )
    elif data == "act_toggle":
        cfg["enabled"] = not cfg["enabled"]
        await query.edit_message_reply_markup(reply_markup=get_settings_keyboard(chat_id))
    elif data.startswith("thresh_"):
        val = float(data.split("_")[1])
        cfg["threshold"] = val
        cfg["enabled"] = True
        await query.edit_message_reply_markup(reply_markup=get_settings_keyboard(chat_id))


# --- Ultra-Fast Enforcement Engine ---

async def enforce_punishment(message, context: ContextTypes.DEFAULT_TYPE, item_type: str, score: float = 0.0):
    chat = message.chat
    chat_id = chat.id
    user = message.from_user
    if not user:
        return

    user_id = user.id
    user_name = user.full_name
    chat_title = chat.title or "Private Chat"
    cfg = get_cfg(chat_id)

    # 1. INSTANT DELETE FIRST (0ms wait)
    try:
        await message.delete()
        STATS["deleted"] += 1
    except Exception as e:
        logger.error(f"Delete failed (check admin rights): {e}")
        return

    # 2. TRACK STRIKES: 1st = 5-min Mute, 2nd = Kick
    strike_key = (chat_id, user_id)
    strikes = USER_STRIKES.get(strike_key, 0) + 1
    USER_STRIKES[strike_key] = strikes

    action_label = "DELETED"
    status_line = "⚠️ **Warning (1/2):** Content removed."

    if chat.type in ("group", "supergroup"):
        if strikes == 1:
            # First offense -> Mute for 5 minutes
            try:
                until = datetime.now(timezone.utc) + timedelta(minutes=cfg["mute_minutes"])
                await context.bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=user_id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until,
                )
                STATS["muted"] += 1
                action_label = "MUTED (5m)"
                status_line = (
                    f"🔇 **1st Offense:** Muted for **{cfg['mute_minutes']} minutes**.\n"
                    "❗ _Next violation will result in an immediate KICK._"
                )
            except Exception as e:
                logger.error(f"Mute failed: {e}")
                status_line = "⚠️ **1st Offense:** Deleted (Grant 'Ban Users' admin right to mute)."
        else:
            # Second offense -> Kick from group
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
                STATS["kicked"] += 1
                USER_STRIKES[strike_key] = 0  # Reset strikes after kick
                action_label = "KICKED (2nd Strike)"
                status_line = "👢 **2nd Offense:** User has been **KICKED** from the group."
            except Exception as e:
                logger.error(f"Kick failed: {e}")
                status_line = "⚠️ **2nd Offense:** Deleted (Grant 'Ban Users' admin right to kick)."

    record_log(chat_title, user_name, user_id, action_label, item_type, score)

    alert = await chat.send_message(
        f"🚫 **18+ / NSFW {item_type} Removed Instantly**\n"
        f"• **User:** {user.mention_markdown()}\n"
        f"{status_line}\n"
        f"_(Auto-deleting notice in 10s)_",
        parse_mode="Markdown",
    )
    asyncio.create_task(auto_delete_later(alert, cfg["auto_delete_sec"]))


async def handle_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    if not cfg["enabled"]:
        return

    # Check text / caption first (fastest check)
    text_data = message.text or message.caption or ""
    if text_data:
        STATS["scanned_text"] += 1
        lower_txt = text_data.lower()
        for pat in NSFW_TEXT_PATTERNS:
            if re.search(pat, lower_txt):
                await enforce_punishment(message, context, "Text/Link")
                return

    # Check Photos, Stickers, GIFs/Videos thumbnails
    file_obj = None
    media_type = "Image"

    if message.photo:
        # Pick smallest/medium photo size for instant download (<50KB) & millisecond scan
        file_obj = message.photo[1] if len(message.photo) > 1 else message.photo[0]
        media_type = "Photo"
    elif message.sticker and not message.sticker.is_animated and not message.sticker.is_video:
        file_obj = message.sticker
        media_type = "Sticker"
    elif message.animation and message.animation.thumbnail:
        file_obj = message.animation.thumbnail
        media_type = "GIF"
    elif message.video and message.video.thumbnail:
        file_obj = message.video.thumbnail
        media_type = "Video"

    if file_obj:
        STATS["scanned_media"] += 1
        try:
            tg_file = await context.bot.get_file(file_obj.file_id)
            img_bytes = await tg_file.download_as_bytearray()
            score = analyze_image_nsfw_score(bytes(img_bytes))
            if score >= cfg["threshold"]:
                await enforce_punishment(message, context, media_type, score)
        except Exception as e:
            logger.error(f"Media scan error: {e}")


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        logger.error("CRITICAL: BOT_TOKEN missing in Environment Variables!")
        return

    threading.Thread(target=run_health_server, daemon=True).start()

    # concurrent_updates=True ensures zero queue delay when multiple images arrive at once
    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("nsfw", cmd_nsfw))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_button_click))
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION | filters.PHOTO | filters.Sticker.ALL | filters.ANIMATION | filters.VIDEO)
            & ~filters.COMMAND,
            handle_incoming,
        )
    )

    logger.info("NSFW Guard Ultra-Fast Bot is live and polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
