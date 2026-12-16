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

CHAT_SETTINGS = {}
DEFAULT_SETTINGS = {
    "enabled": True,
    "threshold": 0.65,
    "mute_minutes": 5,
    "alert_delete_sec": 5,  # Notification disappears after exactly 5 seconds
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


def styled_button(text: str, callback_data: str = None, url: str = None, style: str = None) -> InlineKeyboardButton:
    kwargs = {}
    if callback_data:
        kwargs["callback_data"] = callback_data
    if url:
        kwargs["url"] = url
    if style:
        kwargs["api_kwargs"] = {"style": style}
    return InlineKeyboardButton(text, **kwargs)


def record_log(user_name: str, user_id: int, action: str, item_type: str, score: float = 0.0):
    ts = datetime.now().strftime("%H:%M")
    safe_name = html.escape(user_name[:18])
    score_str = f" · {int(score * 100)}%" if score > 0 else ""
    entry = f"[{ts}] {action} — {safe_name} ({user_id}) · {item_type}{score_str}"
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


# --- Color-Coded Keyboards ---

def get_main_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            styled_button("📊 Live Status", callback_data="nav_status", style="primary"),
            styled_button("📜 Audit Logs", callback_data="nav_logs"),
        ],
        [
            styled_button("🎛️ Sensitivity Mode", callback_data="nav_settings"),
            styled_button("📘 Guide & Rules", callback_data="nav_help"),
        ],
        [
            styled_button(
                "➕ Add Guardian to Group",
                url=f"https://t.me/{bot_username}?startgroup=true",
                style="success",
            )
        ],
    ])


def get_settings_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    cfg = get_cfg(chat_id)
    if cfg["enabled"]:
        toggle_btn = styled_button("🟢 Protection: ACTIVE (Tap to Pause)", callback_data="act_toggle", style="success")
    else:
        toggle_btn = styled_button("🔴 Protection: PAUSED (Tap to Enable)", callback_data="act_toggle", style="danger")

    return InlineKeyboardMarkup([
        [toggle_btn],
        [
            styled_button("🔴 Strict · 45%", callback_data="thresh_0.45", style="danger"),
            styled_button("🟢 Balanced · 65%", callback_data="thresh_0.65", style="success"),
            styled_button("🔵 Normal · 80%", callback_data="thresh_0.80", style="primary"),
        ],
        [styled_button("‹ Back to Control Panel", callback_data="nav_main")],
    ])


def get_back_keyboard(refresh_target: str = None) -> InlineKeyboardMarkup:
    row = []
    if refresh_target:
        row.append(styled_button("🔄 Refresh", callback_data=refresh_target, style="primary"))
    row.append(styled_button("‹ Control Panel", callback_data="nav_main"))
    return InlineKeyboardMarkup([row])


# --- Clean HTML Blockquote Typography ---

def get_mode_badge(thresh: float) -> str:
    if thresh <= 0.50:
        return "🔴 Strict (45%)"
    elif thresh <= 0.70:
        return "🟢 Balanced (65%)"
    return "🔵 Normal (80%)"


def render_main_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    status = "🟢 ACTIVE" if cfg["enabled"] else "🔴 PAUSED"
    mode_label = get_mode_badge(cfg["threshold"])
    return (
        "🛡️ <b>PRIVACY HUB  |  NSFW GUARDIAN</b>\n"
        "<blockquote>"
        "Real-time 18+ media, sticker, GIF, and explicit link protection engine.\n\n"
        f"• <b>System Status:</b> {status}\n"
        f"• <b>Sensitivity Mode:</b> {mode_label}\n"
        f"• <b>Members (1st):</b> Delete + {cfg['mute_minutes']}m Mute\n"
        "• <b>Members (2nd):</b> Delete + Group Kick\n"
        "• <b>Admins:</b> Delete + Warning Only (No Kick/Ban)\n"
        f"• <b>Alert Timer:</b> Auto-clears in {cfg['alert_delete_sec']}s"
        "</blockquote>\n"
        "⚡ <i>Select a module below to configure or monitor activity:</i>"
    )


def render_status_text(chat_id: int) -> str:
    cfg = get_cfg(chat_id)
    state = "🟢 Online & Protecting" if cfg["enabled"] else "🔴 Paused"
    mode_label = get_mode_badge(cfg["threshold"])
    return (
        "📊 <b>SYSTEM TELEMETRY  |  LIVE STATUS</b>\n"
        "<blockquote>"
        f"• <b>Guard State:</b> {state}\n"
        f"• <b>Active Level:</b> {mode_label}\n"
        f"• <b>Mute Penalty:</b> {cfg['mute_minutes']} Minutes\n\n"
        "<b>Real-Time Moderation Metrics</b>\n"
        f"• <b>Media Scanned:</b> <code>{STATS['scanned_media']}</code>\n"
        f"• <b>Messages Scanned:</b> <code>{STATS['scanned_text']}</code>\n"
        f"• <b>18+ Items Removed:</b> <code>{STATS['deleted']}</code>\n"
        f"• <b>Members Muted:</b> <code>{STATS['muted']}</code>\n"
        f"• <b>Members Kicked:</b> <code>{STATS['kicked']}</code>\n"
        f"• <b>Admin Warnings:</b> <code>{STATS['admin_warns']}</code>"
        "</blockquote>"
    )


def render_logs_text() -> str:
    if not MOD_LOGS:
        return (
            "📜 <b>MODERATION AUDIT LOGS</b>\n"
            "<blockquote>"
            "No policy violations recorded yet. All monitored chats are clean."
            "</blockquote>"
        )
    lines = "\n".join([f"• <code>{entry}</code>" for entry in list(MOD_LOGS)[:12]])
    return (
        "📜 <b>MODERATION AUDIT LOGS  |  RECENT 12</b>\n"
        f"<blockquote>{lines}</blockquote>"
    )


def render_help_text() -> str:
    return (
        "📘 <b>SETUP &amp; ENFORCEMENT GUIDE</b>\n"
        "<blockquote>"
        "<b>1. Required Group Permissions</b>\n"
        "Promote the bot to <b>Admin</b> with <code>Delete Messages</code> and <code>Ban Users</code> enabled.\n\n"
        "<b>2. Enforcement Rules</b>\n"
        "• <b>Members (1st Offense):</b> Deleted immediately + <b>5-minute mute</b>.\n"
        "• <b>Members (2nd Offense):</b> Deleted immediately + <b>kicked from group</b>.\n"
        "• <b>Group Admins:</b> Content deleted + formal warning (never muted, kicked, or banned).\n\n"
        "<b>3. Sensitivity Presets</b>\n"
        "• 🔴 <b>Strict (45%):</b> Maximum protection against skin exposure.\n"
        "• 🟢 <b>Balanced (65%):</b> Optimal for daily group moderation.\n"
        "• 🔵 <b>Normal (80%):</b> Flags only explicit 18+ content.\n\n"
        "<b>4. Commands</b>\n"
        "<code>/start</code> · <code>/nsfw 0.65</code> · <code>/status</code> · <code>/logs</code> · <code>/setbanner</code>"
        "</blockquote>"
    )


async def post_init(application: Application):
    global BANNER_FILE_ID
    await application.bot.set_my_commands([
        BotCommand("start", "Open Privacy Hub control dashboard"),
        BotCommand("nsfw", "Configure sensitivity mode (Strict / Balanced / Normal)"),
        BotCommand("status", "View live moderation metrics"),
        BotCommand("logs", "Inspect recent enforcement logs"),
        BotCommand("help", "View setup guide & rules"),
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
            "<blockquote>Reply to any image with <code>/setbanner</code> to update the dashboard banner.</blockquote>",
            parse_mode="HTML",
        )
        return
    BANNER_FILE_ID = reply.photo[-1].file_id
    await update.message.reply_text(
        "<blockquote>✅ Banner updated successfully. Send <code>/start</code> to preview.</blockquote>",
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
            "🎛️ <b>SENSITIVITY &amp; PROTECTION LEVEL</b>\n"
            "<blockquote>"
            f"• <b>Current Mode:</b> {get_mode_badge(cfg['threshold'])}\n"
            "• <b>🔴 Strict (45%):</b> High security, catches borderline skin.\n"
            "• <b>🟢 Balanced (65%):</b> Recommended for active groups.\n"
            "• <b>🔵 Normal (80%):</b> Flags only explicit 18+ content."
            "</blockquote>\n"
            "<i>Tap a color preset below to apply instantly:</i>",
            reply_markup=get_settings_keyboard(chat_id),
            parse_mode="HTML",
        )
        return

    arg = context.args[0].lower()
    if arg == "on":
        cfg["enabled"] = True
        m = await update.message.reply_text("<blockquote>🟢 <b>NSFW Guardian:</b> ACTIVE</blockquote>", parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    elif arg == "off":
        cfg["enabled"] = False
        m = await update.message.reply_text("<blockquote>🔴 <b>NSFW Guardian:</b> PAUSED</blockquote>", parse_mode="HTML")
        asyncio.create_task(auto_delete_later(m, 5))
    else:
        try:
            val = float(arg)
            if 0.1 <= val <= 1.0:
                cfg["threshold"] = val
                cfg["enabled"] = True
                m = await update.message.reply_text(
                    f"<blockquote>✅ <b>Sensitivity Updated:</b> <code>{val}</code> ({int(val*100)}%)</blockquote>",
                    parse_mode="HTML",
                )
                asyncio.create_task(auto_delete_later(m, 5))
            else:
                await update.message.reply_text("<blockquote>⚠️ Enter a value between <code>0.1</code> and <code>1.0</code>.</blockquote>", parse_mode="HTML")
        except ValueError:
            await update.message.reply_text("<blockquote>⚠️ Invalid format. Example: <code>/nsfw 0.65</code></blockquote>", parse_mode="HTML")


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
        txt = (
            "🎛️ <b>SENSITIVITY &amp; PROTECTION LEVEL</b>\n"
            "<blockquote>"
            f"• <b>Active Mode:</b> {get_mode_badge(cfg['threshold'])}\n\n"
            "🔴 <b>Strict (45%):</b> Blocks borderline exposure.\n"
            "🟢 <b>Balanced (65%):</b> Recommended for daily groups.\n"
            "🔵 <b>Normal (80%):</b> Flags only explicit 18+ media."
            "</blockquote>\n"
            "<i>Select a preset level below:</i>"
        )
        await update_panel_message(query, txt, get_settings_keyboard(chat_id))
    elif data == "act_toggle":
        cfg["enabled"] = not cfg["enabled"]
        await query.edit_message_reply_markup(reply_markup=get_settings_keyboard(chat_id))
    elif data.startswith("thresh_"):
        val = float(data.split("_")[1])
        cfg["threshold"] = val
        cfg["enabled"] = True
        txt = (
            "🎛️ <b>SENSITIVITY &amp; PROTECTION LEVEL</b>\n"
            "<blockquote>"
            f"• <b>Active Mode:</b> {get_mode_badge(cfg['threshold'])}\n\n"
            "🔴 <b>Strict (45%):</b> Blocks borderline exposure.\n"
            "🟢 <b>Balanced (65%):</b> Recommended for daily groups.\n"
            "🔵 <b>Normal (80%):</b> Flags only explicit 18+ media."
            "</blockquote>\n"
            "✅ <i>Preset updated successfully.</i>"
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

    # 1. Instant Delete (Applies to both Regular Members & Admins)
    try:
        await message.delete()
        STATS["deleted"] += 1
    except Exception as e:
        logger.error(f"Delete failed: {e}")
        return

    # 2. Check if sender is Group Admin or Owner
    is_admin = False
    if chat.type in ("group", "supergroup"):
        is_admin = await is_user_admin(chat_id, user_id, context)

    if is_admin:
        # Admins are NEVER muted, kicked, or banned — only warned cleanly
        STATS["admin_warns"] += 1
        record_log(user_name, user_id, "ADMIN WARN", item_type, score)

        alert = await chat.send_message(
            "🛡️ <b>ADMIN MODERATION NOTICE</b>\n"
            "<blockquote>"
            f"• <b>Admin:</b> {user.mention_html()}\n"
            f"• <b>Removed:</b> <code>{html.escape(item_type)}</code>\n"
            "• <b>Status:</b> ⚠️ Formal Warning Issued\n"
            "• <b>Note:</b> <i>Restricted media was auto-removed. Admin privileges remain intact.</i>"
            "</blockquote>\n"
            "⏱️ <i>This notice will disappear in 5 seconds.</i>",
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(alert, cfg["alert_delete_sec"]))
        return

    # 3. Regular Member Two-Strike Policy: 1st = 5m Mute, 2nd = Kick
    strike_key = (chat_id, user_id)
    strikes = USER_STRIKES.get(strike_key, 0) + 1
    USER_STRIKES[strike_key] = strikes

    action_label = "DELETED"
    header_title = "🚨 <b>18+ CONTENT DETECTED &amp; REMOVED</b>"
    status_block = "• <b>Action:</b> Content removed (<code>Strike 1/2</code>)"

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
                action_label = "MUTED 5M"
                status_block = (
                    f"• <b>Penalty:</b> 🔇 Muted for <b>{cfg['mute_minutes']} Minutes</b> (<code>Strike 1/2</code>)\n"
                    "• <b>Warning:</b> <i>Next violation will result in an immediate group kick.</i>"
                )
            except Exception as e:
                logger.error(f"Mute failed: {e}")
                status_block = "• <b>Action:</b> Removed <i>(Enable 'Ban Users' permission for mute)</i>"
        else:
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=user_id)
                STATS["kicked"] += 1
                USER_STRIKES[strike_key] = 0
                action_label = "KICKED"
                header_title = "⛔ <b>REPEAT VIOLATION  |  USER KICKED</b>"
                status_block = "• <b>Penalty:</b> 👢 Removed from the group (<code>Strike 2/2</code>)"
            except Exception as e:
                logger.error(f"Kick failed: {e}")
                status_block = "• <b>Action:</b> Removed <i>(Enable 'Ban Users' permission for kick)</i>"

    record_log(user_name, user_id, action_label, item_type, score)

    alert = await chat.send_message(
        f"{header_title}\n"
        "<blockquote>"
        f"• <b>User:</b> {user.mention_html()}\n"
        f"• <b>Violation:</b> <code>{html.escape(item_type)}</code>\n"
        f"{status_block}"
        "</blockquote>\n"
        "⏱️ <i>This notification will vanish in 5 seconds.</i>",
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
                await enforce_punishment(message, context, "Restricted Text / Link")
                return

    file_obj = None
    media_type = "Image"

    if message.photo:
        file_obj = message.photo[1] if len(message.photo) > 1 else message.photo[0]
        media_type = "18+ Photo"
    elif message.sticker and not message.sticker.is_animated and not message.sticker.is_video:
        file_obj = message.sticker
        media_type = "NSFW Sticker"
    elif message.animation and message.animation.thumbnail:
        file_obj = message.animation.thumbnail
        media_type = "NSFW GIF"
    elif message.video and message.video.thumbnail:
        file_obj = message.video.thumbnail
        media_type = "18+ Video"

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

    logger.info("Privacy Hub NSFW Guardian (Admin Warn + 5s Auto-Vanish Alerts) is live...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
