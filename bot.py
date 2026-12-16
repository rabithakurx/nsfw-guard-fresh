import os
import re
import io
import html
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

# Auto-fetches Bot's own DP (Privacy Hub NSFW Logo) as dashboard banner
BANNER_FILE_ID = os.environ.get("BANNER_FILE_ID", "").strip()

# Two clean modes: Strict (0.45) & Normal (0.75)
STRICT_THRESHOLD = 0.45
NORMAL_THRESHOLD = 0.75

CHAT_SETTINGS = {}
DEFAULT_SETTINGS = {
    "enabled": True,
    "threshold": NORMAL_THRESHOLD,
    "mute_minutes": 5,
    "alert_delete_sec": 5,
}

USER_STRIKES = {}
MOD_LOGS = deque(maxlen=50)
STATS = {
    "scanned_media": 0,
    "scanned_text": 0,
    "deleted": 0,
    "muted": 0,
    "kicked": 0,
    "admin_warns": 0,
}

NSFW_TEXT_PATTERNS = [
    r"\b(nsfw|porn|pornhub|xvideos|xnxx|xxx|nude|nudes|sex|18\+|boobs|tits|dick|cock|pussy|fuck|fucking|bitch|slut|whore|hentai|onlyfans|camgirl|stripchat)\b",
    r"(t\.me/\+|https?://\S*(porn|xxx|sex|nude|18\+|onlyfans)\S*)",
]

# Small-caps converter matching "ɴsғᴡ ɢᴜᴀʀᴅɪᴀɴ"
SMALL_CAPS_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)


def sc(text: str) -> str:
    """Converts English letters to clean small-caps font while preserving HTML tags & commands."""
    parts = re.split(r"(<[^>]+>|/[a-zA-Z0-9_]+)", text)
    out = []
    for part in parts:
        if part.startswith("<") or part.startswith("/"):
            out.append(part)
        else:
            out.append(part.translate(SMALL_CAPS_MAP))
    return "".join(out)


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Privacy Hub NSFW Guardian is Online.")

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


def record_log(user_name: str, user_id: int, action: str, item_type: str, score: float = 0.0):
    ts = datetime.now().strftime("%H:%M")
    safe_name = html.escape(user_name[:18])
    score_str = f" · {int(score * 100)}%" if score > 0 else ""
    entry = f"[{ts}] {sc(action)} — {safe_name} ({user_id}) · {sc(item_type)}{score_str}"
    MOD_LOGS.appendleft(entry)


async def auto_delete_later(message, delay: int = 5):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


def analyze_image_nsfw_score(image_bytes: bytes) -> float:
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img = img.resize((160, 160), Image.Resampling.BILINEAR)
        arr = np.asarray(img, dtype=np.float32)

        R = arr[:, :, 0]
        G = arr[:, :, 1]
        B = arr[:, :, 2]

        Y = 0.299 * R + 0.587 * G + 0.114 * B
        Cb = 128 - 0.168736 * R - 0.331264 * G + 0.5 * B
        Cr = 128 + 0.5 * R - 0.418688 * G - 0.081312 * B

        rgb_cond = (R > 95) & (G > 40) & (B > 20) & (R > G) & (R > B) & (np.abs(R - G) > 15)
        ycbcr_cond = (Y > 80) & (Cb >= 77) & (Cb <= 127) & (Cr >= 133) & (Cr <= 173)

        skin_mask = rgb_cond & ycbcr_cond
        center_mask = skin_mask[25:135, 25:135]

        total_ratio = float(np.mean(skin_mask))
        center_ratio = float(np.mean(center_mask))

        score = min(1.0, (total_ratio * 0.65) + (center_ratio * 0.75))
        return round(score, 3)
    except Exception as e:
        logger.error(f"Image scan error: {e}")
        return 0.0


# --- Clean Transparent Keyboards (Strict / Normal with ✓) ---

def get_main_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(sc("📊 live status"), callback_data="nav_status"),
            InlineKeyboardButton(sc("📜 action logs"), callback_data="nav_logs"),
        ],
        [
            InlineKeyboardButton(sc("🎛️ mode settings"), callback_data="nav_settings"),
            InlineKeyboardButton(sc("📘 guide & rules"), callback_data="nav_help"),
        ],
        [
            InlineKeyboardButton(
                sc("➕ add guardian to group"),
                url=f"https://t.me/{bot_username}?startgroup=true",
            )
        ],
    ])


def get_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    cfg = get_cfg(chat_id)
    is_strict = cfg["threshold"] <= 0.55

    toggle_text = sc("✓ protection: active") if cfg["enabled"] else sc("✕ protection: paused")
    strict_label = sc("✓ strict") if is_strict else sc("strict")
    normal_label = sc("✓ normal") if not is_strict else sc("normal")

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle_text, callback_data="act_toggle")],
        [
            InlineKeyboardButton(strict_label, callback_data="mode_strict"),
            InlineKeyboardButton(normal_label, callback_data="mode_normal"),
        ],
        [InlineKeyboardButton(sc("‹ back to dashboard"), callback_data="nav_main")],
    ])


def get_back_keyboard(refresh_target: str = None) -> InlineKeyboardMarkup:
    row = []
    if refresh_target:
        row.append(InlineKeyboardButton(sc("↻ refresh"), callback_data=refresh_target))
    row.append(InlineKeyboardButton(sc("‹ dashboard"), callback_data="nav_main"))
    return InlineKeyboardMarkup([row])


# --- Blockquote Messages in ɴsғᴡ ɢᴜᴀʀᴅɪᴀɴ Font ---

def get_mode_text(thresh: float) -> str:
    return sc("strict (45%)") if thresh <= 0.55 else sc("normal (75%)")


def render_main_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    status = sc("active") if cfg["enabled"] else sc("paused")
    mode_label = get_mode_text(cfg["threshold"])
    return sc(
        "🛡️ <b>privacy hub  |  nsfw guardian</b>\n"
        "<blockquote>"
        "real-time 18+ media, sticker, gif, and explicit link moderation engine.\n\n"
        f"• <b>system status:</b> <code>{status}</code>\n"
        f"• <b>filter mode:</b> <code>{mode_label}</code>\n"
        f"• <b>members (1st):</b> delete + {cfg['mute_minutes']}m mute\n"
        "• <b>members (2nd):</b> delete + group kick\n"
        "• <b>group admins:</b> delete + warning only\n"
        f"• <b>alert timer:</b> vanishes in {cfg['alert_delete_sec']}s"
        "</blockquote>\n"
        "⚡ <i>select an option below to configure or inspect activity:</i>"
    )


def render_status_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    state = sc("online & protecting") if cfg["enabled"] else sc("paused")
    mode_label = get_mode_text(cfg["threshold"])
    return sc(
        "📊 <b>system telemetry  |  live status</b>\n"
        "<blockquote>"
        f"• <b>guard state:</b> {state}\n"
        f"• <b>active mode:</b> {mode_label}\n"
        f"• <b>mute duration:</b> {cfg['mute_minutes']} minutes\n\n"
        "<b>moderation metrics</b>\n"
        f"• <b>media scanned:</b> <code>{STATS['scanned_media']}</code>\n"
        f"• <b>messages scanned:</b> <code>{STATS['scanned_text']}</code>\n"
        f"• <b>18+ items removed:</b> <code>{STATS['deleted']}</code>\n"
        f"• <b>members muted:</b> <code>{STATS['muted']}</code>\n"
        f"• <b>members kicked:</b> <code>{STATS['kicked']}</code>\n"
        f"• <b>admin warnings:</b> <code>{STATS['admin_warns']}</code>"
        "</blockquote>"
    )


def render_logs_text() -> str:
    if not MOD_LOGS:
        return sc(
            "📜 <b>moderation audit logs</b>\n"
            "<blockquote>"
            "no policy violations recorded yet. all monitored chats are clean."
            "</blockquote>"
        )
    lines = "\n".join([f"• <code>{entry}</code>" for entry in list(MOD_LOGS)[:12]])
    return (
        sc("📜 <b>moderation audit logs  |  recent 12</b>\n")
        + f"<blockquote>{lines}</blockquote>"
    )


def render_help_text() -> str:
    return sc(
        "📘 <b>setup &amp; enforcement guide</b>\n"
        "<blockquote>"
        "<b>1. required group permissions</b>\n"
        "promote the bot to <b>admin</b> with <code>delete messages</code> and <code>ban users</code> enabled.\n\n"
        "<b>2. enforcement policy</b>\n"
        "• <b>members (1st offense):</b> deleted immediately + <b>5-minute mute</b>.\n"
        "• <b>members (2nd offense):</b> deleted immediately + <b>kicked from group</b>.\n"
        "• <b>group admins:</b> content deleted + formal warning (never muted or kicked).\n\n"
        "<b>3. filter modes</b>\n"
        "• <b>strict:</b> high-sensitivity protection against borderline skin exposure.\n"
        "• <b>normal:</b> balanced detection for explicit 18+ content.\n\n"
        "<b>4. commands</b>\n"
        "/start · /nsfw · /status · /logs · /setbanner"
        "</blockquote>"
    )


async def post_init(application: Application):
    global BANNER_FILE_ID
    await application.bot.set_my_commands([
        BotCommand("start", sc("open nsfw guardian dashboard")),
        BotCommand("nsfw", sc("switch between strict & normal mode")),
        BotCommand("status", sc("view live moderation metrics")),
        BotCommand("logs", sc("inspect recent enforcement logs")),
        BotCommand("help", sc("view setup guide & rules")),
    ])
    if not BANNER_FILE_ID:
        try:
            me = await application.bot.get_me()
            photos = await application.bot.get_user_profile_photos(me.id, limit=1)
            if photos and photos.photos:
                BANNER_FILE_ID = photos.photos[0][-1].file_id
                logger.info("Loaded Bot's Privacy Hub NSFW logo as banner.")
        except Exception as e:
            logger.warning(f"Could not fetch bot profile photo: {e}")


# --- Command & Callback Handlers ---

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    me = await context.bot.get_me()
    caption = render_main_text(chat_id)
    markup = get_main_keyboard(me.username)

    if BANNER_FILE_ID:
        try:
            await update.message.reply_photo(
                photo=BANNER_FILE_ID,
                caption=caption,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
        except Exception as e:
            logger.warning(f"Banner send failed: {e}")

    await update.message.reply_text(caption, reply_markup=markup, parse_mode="HTML")


async def cmd_setbanner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global BANNER_FILE_ID
    reply = update.message.reply_to_message
    if not reply or not reply.photo:
        await update.message.reply_text(
            sc("<blockquote>reply to any image with /setbanner to update the dashboard banner.</blockquote>"),
            parse_mode="HTML",
        )
        return
    BANNER_FILE_ID = reply.photo[-1].file_id
    await update.message.reply_text(
        sc("<blockquote>✓ banner updated successfully. send /start to preview.</blockquote>"),
        parse_mode="HTML",
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text(
        render_status_text(chat_id),
        reply_markup=get_back_keyboard("nav_status"),
        parse_mode="HTML",
    )


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        render_logs_text(),
        reply_markup=get_back_keyboard("nav_logs"),
        parse_mode="HTML",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        render_help_text(),
        reply_markup=get_back_keyboard(),
        parse_mode="HTML",
    )


async def cmd_nsfw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    cfg = get_cfg(chat_id)

    if not context.args:
        await update.message.reply_text(
            sc(
                "🎛️ <b>sensitivity mode</b>\n"
                "<blockquote>"
                f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n"
                "• <b>strict:</b> catches borderline skin &amp; 18+ media.\n"
                "• <b>normal:</b> catches explicit 18+ media &amp; links."
                "</blockquote>\n"
                "<i>tap below to select your mode:</i>"
            ),
            reply_markup=get_settings_keyboard(chat_id),
            parse_mode="HTML",
        )
        return

    arg = context.args[0].lower()
    if arg == "strict":
        cfg["threshold"] = STRICT_THRESHOLD
        cfg["enabled"] = True
        m = await update.message.reply_text(sc("<blockquote>✓ <b>mode set to:</b> strict</blockquote>"), parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    elif arg == "normal":
        cfg["threshold"] = NORMAL_THRESHOLD
        cfg["enabled"] = True
        m = await update.message.reply_text(sc("<blockquote>✓ <b>mode set to:</b> normal</blockquote>"), parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    elif arg == "on":
        cfg["enabled"] = True
        m = await update.message.reply_text(sc("<blockquote>✓ <b>nsfw guardian:</b> active</blockquote>"), parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    elif arg == "off":
        cfg["enabled"] = False
        m = await update.message.reply_text(sc("<blockquote>✕ <b>nsfw guardian:</b> paused</blockquote>"), parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    else:
        await update.message.reply_text(
            sc("<blockquote>use /nsfw strict or /nsfw normal</blockquote>"),
            parse_mode="HTML",
        )


async def update_panel_message(query, text: str, markup: InlineKeyboardMarkup):
    if query.message.photo:
        await query.edit_message_caption(caption=text, reply_markup=markup, parse_mode="HTML")
    else:
        await query.edit_message_text(text=text, reply_markup=markup, parse_mode="HTML")


async def on_button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat.id
    data = query.data
    cfg = get_cfg(chat_id)

    if data == "nav_main":
        me = await context.bot.get_me()
        await update_panel_message(query, render_main_text(chat_id), get_main_keyboard(me.username))
    elif data == "nav_status":
        await update_panel_message(query, render_status_text(chat_id), get_back_keyboard("nav_status"))
    elif data == "nav_logs":
        await update_panel_message(query, render_logs_text(), get_back_keyboard("nav_logs"))
    elif data == "nav_help":
        await update_panel_message(query, render_help_text(), get_back_keyboard())
    elif data == "nav_settings":
        txt = sc(
            "🎛️ <b>sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure.\n"
            "• <b>normal:</b> balanced protection for daily groups."
            "</blockquote>\n"
            "<i>tap an option below to apply:</i>"
        )
        await update_panel_message(query, txt, get_settings_keyboard(chat_id))
    elif data == "act_toggle":
        cfg["enabled"] = not cfg["enabled"]
        await query.edit_message_reply_markup(reply_markup=get_settings_keyboard(chat_id))
    elif data == "mode_strict":
        cfg["threshold"] = STRICT_THRESHOLD
        cfg["enabled"] = True
        txt = sc(
            "🎛️ <b>sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure.\n"
            "• <b>normal:</b> balanced protection for daily groups."
            "</blockquote>\n"
            "✓ <i>strict mode selected.</i>"
        )
        await update_panel_message(query, txt, get_settings_keyboard(chat_id))
    elif data == "mode_normal":
        cfg["threshold"] = NORMAL_THRESHOLD
        cfg["enabled"] = True
        txt = sc(
            "🎛️ <b>sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure.\n"
            "• <b>normal:</b> balanced protection for daily groups."
            "</blockquote>\n"
            "✓ <i>normal mode selected.</i>"
        )
        await update_panel_message(query, txt, get_settings_keyboard(chat_id))


# --- Ultra-Fast Enforcement Engine ---

async def is_user_admin(chat_id: int, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


async def enforce_punishment(message, context: ContextTypes.DEFAULT_TYPE, item_type: str, score: float = 0.0):
    chat = message.chat
    chat_id = chat.id
    user = message.from_user
    if not user:
        return

    user_id = user.id
    user_name = user.full_name
    cfg = get_cfg(chat_id)

    # 1. Instant Delete (Members & Admins)
    try:
        await message.delete()
        STATS["deleted"] += 1
    except Exception as e:
        logger.error(f"Delete failed: {e}")
        return

    # 2. Admin Warning Rule (Delete + Warn Only, Never Mute/Kick/Ban)
    is_admin = False
    if chat.type in ("group", "supergroup"):
        is_admin = await is_user_admin(chat_id, user_id, context)

    if is_admin:
        STATS["admin_warns"] += 1
        record_log(user_name, user_id, "admin warn", item_type, score)

        alert = await chat.send_message(
            sc("🛡️ <b>admin moderation notice</b>\n")
            + "<blockquote>"
            + sc("• <b>admin:</b> ") + f"{user.mention_html()}\n"
            + sc(f"• <b>removed:</b> <code>{html.escape(item_type)}</code>\n")
            + sc("• <b>status:</b> ⚠️ formal warning issued\n")
            + sc("• <b>note:</b> <i>restricted content auto-removed. admin rights unchanged.</i>")
            + "</blockquote>\n"
            + sc("⏱️ <i>this notice vanishes in 5 seconds.</i>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(alert, cfg["alert_delete_sec"]))
        return

    # 3. Regular Member Two-Strike Policy: 1st = 5m Mute, 2nd = Kick
    strike_key = (chat_id, user_id)
    strikes = USER_STRIKES.get(strike_key, 0) + 1
    USER_STRIKES[strike_key] = strikes

    action_label = "deleted"
    header_title = sc("🚨 <b>18+ content removed</b>")
    status_block = sc("• <b>action:</b> content removed (<code>strike 1/2</code>)")

    if chat.type in ("group", "supergroup"):
        if strikes == 1:
            try:
                until = datetime.now(timezone.utc) + timedelta(minutes=cfg["mute_minutes"])
                await context.bot.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=user_id,
                    permissions=ChatPermissions(can_send_messages=False),
                    until_date=until,
                )
                STATS["muted"] += 1
                action_label = "muted 5m"
                status_block = sc(
                    f"• <b>penalty:</b> 🔇 muted for <b>{cfg['mute_minutes']} minutes</b> (<code>strike 1/2</code>)\n"
                    "• <b>warning:</b> <i>next violation will result in an instant kick.</i>"
                )
            except Exception as e:
                logger.error(f"Mute failed: {e}")
                status_block = sc("• <b>action:</b> removed <i>(grant 'ban users' permission to mute)</i>")
        else:
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
                STATS["kicked"] += 1
                USER_STRIKES[strike_key] = 0
                action_label = "kicked"
                header_title = sc("⛔ <b>repeat violation  |  user kicked</b>")
                status_block = sc("• <b>penalty:</b> 👢 kicked from the group (<code>strike 2/2</code>)")
            except Exception as e:
                logger.error(f"Kick failed: {e}")
                status_block = sc("• <b>action:</b> removed <i>(grant 'ban users' permission to kick)</i>")

    record_log(user_name, user_id, action_label, item_type, score)

    alert = await chat.send_message(
        f"{header_title}\n"
        "<blockquote>"
        + sc("• <b>user:</b> ") + f"{user.mention_html()}\n"
        + sc(f"• <b>violation:</b> <code>{html.escape(item_type)}</code>\n")
        + f"{status_block}"
        + "</blockquote>\n"
        + sc("⏱️ <i>this notification vanishes in 5 seconds.</i>"),
        parse_mode="HTML",
    )
    asyncio.create_task(auto_delete_later(alert, cfg["alert_delete_sec"]))


async def handle_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    chat_id = message.chat.id
    cfg = get_cfg(chat_id)
    if not cfg["enabled"]:
        return

    text_data = message.text or message.caption or ""
    if text_data:
        STATS["scanned_text"] += 1
        lower_txt = text_data.lower()
        for pat in NSFW_TEXT_PATTERNS:
            if re.search(pat, lower_txt):
                await enforce_punishment(message, context, "restricted text / link")
                return

    file_obj = None
    media_type = "image"

    if message.photo:
        file_obj = message.photo[1] if len(message.photo) > 1 else message.photo[0]
        media_type = "18+ photo"
    elif message.sticker and not message.sticker.is_animated and not message.sticker.is_video:
        file_obj = message.sticker
        media_type = "nsfw sticker"
    elif message.animation and message.animation.thumbnail:
        file_obj = message.animation.thumbnail
        media_type = "nsfw gif"
    elif message.video and message.video.thumbnail:
        file_obj = message.video.thumbnail
        media_type = "18+ video"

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

    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("setbanner", cmd_setbanner))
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

    logger.info("Privacy Hub NSFW Guardian (Small-Caps + Strict/Normal Checkmark UI) is live...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
