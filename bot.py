import os
import re
import html
import base64
import tempfile
import asyncio
import logging
import threading
from datetime import datetime, timedelta, timezone
from collections import deque
from http.server import HTTPServer, BaseHTTPRequestHandler

import cv2
import httpx
import numpy as np
from PIL import Image
from nudenet import NudeDetector
from telegram import (
    Update,
    BotCommand,
    BotCommandScopeChat,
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

logger.info("Loading NudeNet AI Vision Model...")
AI_DETECTOR = NudeDetector()
logger.info("NudeNet AI Vision Model loaded successfully!")

BOT_OWNER_ID: int = int(os.environ.get("OWNER_ID", "8707763476").strip())
BANNER_FILE_ID = os.environ.get("BANNER_FILE_ID", "").strip()
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()

STRICT_THRESHOLD = 0.28
NORMAL_THRESHOLD = 0.45

STRICT_LABELS = {
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "FEMALE_BREAST_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
    "FEMALE_BREAST_COVERED",
    "BELLY_EXPOSED",
}

NORMAL_LABELS = {
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "FEMALE_BREAST_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
}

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
    r"\b(nsfw|porn|pornhub|xvideos|xnxx|xhamster|redtube|youporn|xxx|nude|nudes|naked|sex|sexy|18\+|boobs|boob|tits|tit|nipple|nipples|dick|cock|penis|pussy|vagina|fuck|fucking|fucked|fucker|bitch|slut|whore|hentai|onlyfans|camgirl|stripchat|chaturbate|blowjob|handjob|cum|cumming|orgasm|horny|erotic|erotica|masturbat\w*|bdsm|fetish|milf|threesome|incest|rape|cp|csam|kiss|kissing|french\s*kiss|lip\s*lock|makeout|making\s*out|smooch)\b",
    r"\b(chut|lund|lavda|lauda|gaand|gand|bhosdi\w*|madarchod|behenchod|randi|chudai|chodna|chodu|mutth\w*|hastmaithun|nangi|nanga|suhagrat|sex\s*chat|video\s*call\s*service|paid\s*girl|call\s*girl|escort|chumma|chummi)\b",
    r"(t\.me/\+|https?://\S*(porn|xxx|sex|nude|18\+|onlyfans|adult|desi\s*mms|leaked)\S*)",
]

SMALL_CAPS_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇғɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)


def sc(text: str) -> str:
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
        self.wfile.write(b"Privacy Hub Hybrid AI NSFW & Intimacy Guardian is Online.")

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


def is_bot_owner(user_id: int) -> bool:
    return user_id == BOT_OWNER_ID


async def can_manage_chat(chat, user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if is_bot_owner(user_id):
        return True
    if chat.type == "private":
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


def record_log(chat_title: str, user_name: str, user_id: int, action: str, item_type: str, score: float = 0.0):
    ts = datetime.now().strftime("%H:%M")
    safe_chat = html.escape((chat_title or "Chat")[:14])
    safe_name = html.escape(user_name[:16])
    score_str = f" · {int(score * 100)}%" if score > 0 else ""
    entry = f"[{ts}] {safe_chat} | {sc(action)} — {safe_name} ({user_id}) · {sc(item_type)}{score_str}"
    MOD_LOGS.appendleft(entry)


async def auto_delete_later(message, delay: int = 5):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


def detect_nudenet_frame(img_path: str, is_strict: bool) -> float:
    try:
        detections = AI_DETECTOR.detect(img_path)
        target_classes = STRICT_LABELS if is_strict else NORMAL_LABELS
        max_conf = 0.0
        for item in detections:
            label = item.get("class", "")
            conf = float(item.get("score", 0.0))
            if label in target_classes and conf > max_conf:
                max_conf = conf
        return round(max_conf, 3)
    except Exception as e:
        logger.error(f"NudeNet detect error: {e}")
        return 0.0


async def detect_clip_intimacy_and_nsfw(img_path: str) -> float:
    """
    Uses Free HuggingFace CLIP Vision Zero-Shot API to detect lip-to-lip kissing,
    romantic intimacy, makeout scenes, and suggestive 18+ content that NudeNet misses.
    """
    if not HF_TOKEN:
        return 0.0
    try:
        with open(img_path, "rb") as f:
            b64_img = base64.b64encode(f.read()).decode("utf-8")

        headers = {"Authorization": f"Bearer {HF_TOKEN}"}
        payload = {
            "inputs": b64_img,
            "parameters": {
                "candidate_labels": [
                    "two people kissing lip to lip romantically",
                    "sexual intimacy nudity or adult 18+ content",
                    "normal safe everyday photo or meme",
                ]
            },
        }
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.post(
                "https://router.huggingface.co/hf-inference/models/openai/clip-vit-base-patch32",
                headers=headers,
                json=payload,
            )
            if resp.status_code == 200:
                results = resp.json()
                if isinstance(results, list):
                    unsafe_score = 0.0
                    for r in results:
                        lbl = r.get("label", "")
                        sc_val = float(r.get("score", 0.0))
                        if "kissing" in lbl or "nudity" in lbl:
                            unsafe_score += sc_val
                    return round(min(1.0, unsafe_score), 3)
    except Exception as e:
        logger.warning(f"HF CLIP check skipped: {e}")
    return 0.0


def extract_frames_sync(file_path: str, is_video: bool) -> list[str]:
    """Extracts 1 clean JPG for static images or 5 evenly spaced JPG frames for GIFs/Videos."""
    frames = []
    try:
        if not is_video:
            img = Image.open(file_path).convert("RGBA")
            bg = Image.new("RGBA", img.size, (20, 20, 25, 255))
            rgb = Image.alpha_composite(bg, img).convert("RGB")
            jpg_path = file_path + "_clean.jpg"
            rgb.save(jpg_path, "JPEG", quality=90)
            frames.append(jpg_path)
        else:
            cap = cv2.VideoCapture(file_path)
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if total_frames <= 0:
                total_frames = 15
            # Sample 5 frames across start, 25%, 50%, 75%, and end so mid-GIF kissing is always caught
            indices = sorted(set([
                0,
                max(0, total_frames // 4),
                max(0, total_frames // 2),
                max(0, (3 * total_frames) // 4),
                max(0, total_frames - 2),
            ]))
            for idx in indices:
                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                ret, frame = cap.read()
                if ret and frame is not None:
                    frame_path = f"{file_path}_f{idx}.jpg"
                    cv2.imwrite(frame_path, frame)
                    frames.append(frame_path)
            cap.release()
    except Exception as e:
        logger.error(f"Frame extraction error: {e}")
    return frames


async def evaluate_media_file(file_path: str, is_video: bool, is_strict: bool) -> float:
    frames = await asyncio.to_thread(extract_frames_sync, file_path, is_video)
    best_score = 0.0
    try:
        for idx, frame_path in enumerate(frames):
            # 1. Local NudeNet check on every extracted frame
            nude_score = await asyncio.to_thread(detect_nudenet_frame, frame_path, is_strict)
            if nude_score > best_score:
                best_score = nude_score
            if best_score >= 0.50:
                break

            # 2. Cloud CLIP Kissing/Intimacy check on key frames (start, middle, 75%)
            if HF_TOKEN and idx in (0, len(frames) // 2, len(frames) - 1):
                clip_score = await detect_clip_intimacy_and_nsfw(frame_path)
                if clip_score > best_score:
                    best_score = clip_score
                if best_score >= 0.65:
                    break
    finally:
        for p in frames:
            if os.path.exists(p):
                try:
                    os.remove(p)
                except Exception:
                    pass
    return best_score


# --- Keyboards ---

def get_bot_owner_keyboard(bot_username: str) -> InlineKeyboardMarkup:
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


def get_group_control_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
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
    is_strict = cfg["threshold"] <= 0.35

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


# --- Blockquote Views ---

def get_mode_text(thresh: float) -> str:
    return sc("strict") if thresh <= 0.35 else sc("normal")


def render_dashboard_text(chat_id: int, is_global_owner: bool) -> str:
    cfg = get_cfg(chat_id)
    status = sc("active") if cfg["enabled"] else sc("paused")
    mode_label = get_mode_text(cfg["threshold"])
    ai_mode = sc("nudenet + clip kissing ai") if HF_TOKEN else sc("nudenet local ai")
    role_note = (
        sc("🔒 <i>bot owner panel — private logs &amp; controls active.</i>")
        if is_global_owner
        else sc("🛡️ <i>group owner/admin controls — regular members are restricted.</i>")
    )
    return sc(
        "🛡️ <b>privacy hub  |  nsfw guardian</b>\n"
        "<blockquote>"
        "ai-powered real-time 18+ photo, video sticker, gif &amp; intimacy moderation.\n\n"
        f"• <b>system status:</b> <code>{status}</code>\n"
        f"• <b>filter mode:</b> <code>{mode_label}</code>\n"
        f"• <b>vision engine:</b> <code>{ai_mode}</code>\n"
        f"• <b>members (1st):</b> delete + {cfg['mute_minutes']}m mute\n"
        "• <b>members (2nd):</b> delete + group kick\n"
        "• <b>group admins:</b> delete + warning only\n"
        f"• <b>alert timer:</b> vanishes in {cfg['alert_delete_sec']}s"
        "</blockquote>\n"
        f"{role_note}"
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
            "📜 <b>private owner audit logs</b>\n"
            "<blockquote>"
            "no policy violations recorded yet. all monitored chats are clean."
            "</blockquote>"
        )
    lines = "\n".join([f"• <code>{entry}</code>" for entry in list(MOD_LOGS)[:12]])
    return (
        sc("📜 <b>private owner audit logs  |  recent 12</b>\n")
        + f"<blockquote>{lines}</blockquote>"
    )


def render_help_text() -> str:
    return sc(
        "📘 <b>setup &amp; enforcement guide</b>\n"
        "<blockquote>"
        "<b>1. required group permissions</b>\n"
        "add the bot to your group and promote it to <b>admin</b> with <code>delete messages</code> and <code>ban users</code> enabled.\n\n"
        "<b>2. enforcement policy</b>\n"
        "• <b>members (1st offense):</b> deleted immediately + <b>5-minute mute</b>.\n"
        "• <b>members (2nd offense):</b> deleted immediately + <b>kicked from group</b>.\n"
        "• <b>group admins:</b> content deleted + formal warning (never muted or kicked).\n\n"
        "<b>3. group owner / admin commands</b>\n"
        "/start · /nsfw · /check · /help"
        "</blockquote>"
    )


async def fetch_bot_banner_if_needed(bot) -> str:
    global BANNER_FILE_ID
    if BANNER_FILE_ID:
        return BANNER_FILE_ID
    try:
        me = await bot.get_me()
        photos = await bot.get_user_profile_photos(me.id, limit=1)
        if photos and photos.photos:
            BANNER_FILE_ID = photos.photos[0][-1].file_id
    except Exception as e:
        logger.warning(f"Could not fetch bot profile photo: {e}")
    return BANNER_FILE_ID


async def post_init(application: Application):
    await fetch_bot_banner_if_needed(application.bot)
    await application.bot.set_my_commands([
        BotCommand("start", sc("open nsfw guardian")),
        BotCommand("nsfw", sc("group owner: strict / normal mode")),
        BotCommand("check", sc("verify bot group permissions")),
        BotCommand("help", sc("setup guide & rules")),
    ])
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", sc("open owner control panel")),
                BotCommand("nsfw", sc("switch strict / normal mode")),
                BotCommand("logs", sc("view private audit logs")),
                BotCommand("status", sc("view live telemetry")),
                BotCommand("setbanner", sc("update global banner")),
                BotCommand("check", sc("check group permissions")),
            ],
            scope=BotCommandScopeChat(chat_id=BOT_OWNER_ID),
        )
    except Exception as e:
        logger.warning(f"Owner command scope pending first DM: {e}")


# --- Command & Callback Handlers ---

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    me = await context.bot.get_me()

    owner_flag = is_bot_owner(user.id)
    caption = render_dashboard_text(chat.id, owner_flag)
    markup = get_bot_owner_keyboard(me.username) if owner_flag else get_group_control_keyboard(me.username)

    banner = await fetch_bot_banner_if_needed(context.bot)
    if banner:
        try:
            await update.message.reply_photo(
                photo=banner,
                caption=caption,
                reply_markup=markup,
                parse_mode="HTML",
            )
            return
        except Exception as e:
            logger.warning(f"Banner send failed: {e}")

    await update.message.reply_text(caption, reply_markup=markup, parse_mode="HTML")


async def cmd_setbanner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_bot_owner(update.effective_user.id):
        m = await update.message.reply_text(
            sc("<blockquote>⛔ <b>access denied:</b> only the bot owner can change the global banner.</blockquote>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(m, 4))
        return

    global BANNER_FILE_ID
    reply = update.message.reply_to_message
    if not reply or not reply.photo:
        await update.message.reply_text(
            sc("<blockquote>reply to any image with /setbanner to update the banner for all users.</blockquote>"),
            parse_mode="HTML",
        )
        return
    BANNER_FILE_ID = reply.photo[-1].file_id
    await update.message.reply_text(
        sc("<blockquote>✓ global banner updated for all users and groups. send /start to preview.</blockquote>"),
        parse_mode="HTML",
    )


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_bot_owner(update.effective_user.id):
        m = await update.message.reply_text(
            sc("<blockquote>⛔ <b>access denied:</b> audit logs are private to the bot owner.</blockquote>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(m, 4))
        return

    await update.message.reply_text(
        render_logs_text(),
        reply_markup=get_back_keyboard("nav_logs"),
        parse_mode="HTML",
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_bot_owner(update.effective_user.id):
        m = await update.message.reply_text(
            sc("<blockquote>⛔ <b>access denied:</b> global telemetry is private to the bot owner.</blockquote>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(m, 4))
        return

    chat_id = update.effective_chat.id
    await update.message.reply_text(
        render_status_text(chat_id),
        reply_markup=get_back_keyboard("nav_status"),
        parse_mode="HTML",
    )


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user

    if chat.type == "private":
        await update.message.reply_text(
            sc("<blockquote>add me to your group and run /check there to verify permissions.</blockquote>"),
            parse_mode="HTML",
        )
        return

    if not await can_manage_chat(chat, user.id, context):
        m = await update.message.reply_text(
            sc("<blockquote>⛔ <b>restricted:</b> only the group owner or admins can run /check.</blockquote>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(m, 4))
        return

    me = await context.bot.get_me()
    member = await context.bot.get_chat_member(chat.id, me.id)
    is_admin = member.status in ("administrator", "creator")
    can_del = getattr(member, "can_delete_messages", False)
    can_ban = getattr(member, "can_restrict_members", False)

    msg = await update.message.reply_text(
        sc(
            "🔍 <b>group permission diagnostic</b>\n"
            "<blockquote>"
            f"• <b>admin status:</b> {'✓ yes' if is_admin else '✕ no (promote bot to admin!)'}\n"
            f"• <b>delete messages:</b> {'✓ enabled' if can_del else '✕ missing'}\n"
            f"• <b>ban / mute users:</b> {'✓ enabled' if can_ban else '✕ missing'}"
            "</blockquote>"
        ),
        parse_mode="HTML",
    )
    asyncio.create_task(auto_delete_later(msg, 10))


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        render_help_text(),
        reply_markup=get_back_keyboard(),
        parse_mode="HTML",
    )


async def cmd_nsfw(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    cfg = get_cfg(chat.id)

    if chat.type in ("group", "supergroup"):
        if not await can_manage_chat(chat, user.id, context):
            m = await update.message.reply_text(
                sc("<blockquote>⛔ <b>restricted:</b> only the group owner or admins can change mode settings.</blockquote>"),
                parse_mode="HTML",
            )
            asyncio.create_task(auto_delete_later(m, 4))
            return
    elif not is_bot_owner(user.id):
        m = await update.message.reply_text(
            sc("<blockquote>use /nsfw inside your own group to configure your group's protection mode.</blockquote>"),
            parse_mode="HTML",
        )
        asyncio.create_task(auto_delete_later(m, 5))
        return

    if not context.args:
        await update.message.reply_text(
            sc(
                "🎛️ <b>group sensitivity mode</b>\n"
                "<blockquote>"
                f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n"
                "• <b>strict:</b> catches borderline exposure, kissing &amp; 18+ media.\n"
                "• <b>normal:</b> catches explicit 18+ media &amp; links."
                "</blockquote>\n"
                "<i>tap below to select mode for this group:</i>"
            ),
            reply_markup=get_settings_keyboard(chat.id),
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
    user_id = query.from_user.id
    chat = query.message.chat
    chat_id = chat.id
    data = query.data
    cfg = get_cfg(chat_id)

    if data in ("nav_logs", "nav_status") and not is_bot_owner(user_id):
        await query.answer("⛔ Bot Owner Only: Global logs are private.", show_alert=True)
        return

    if data in ("nav_settings", "act_toggle", "mode_strict", "mode_normal"):
        if chat.type in ("group", "supergroup"):
            allowed = await can_manage_chat(chat, user_id, context)
            if not allowed:
                await query.answer(
                    "⛔ Group Owner / Admin Only: Regular members cannot change settings.",
                    show_alert=True,
                )
                return
        elif not is_bot_owner(user_id):
            await query.answer(
                "ℹ️ Add this bot to your group to configure your group's settings.",
                show_alert=True,
            )
            return

    await query.answer()
    owner_flag = is_bot_owner(user_id)

    if data == "nav_main":
        me = await context.bot.get_me()
        markup = get_bot_owner_keyboard(me.username) if owner_flag else get_group_control_keyboard(me.username)
        await update_panel_message(query, render_dashboard_text(chat_id, owner_flag), markup)
    elif data == "nav_status":
        await update_panel_message(query, render_status_text(chat_id), get_back_keyboard("nav_status"))
    elif data == "nav_logs":
        await update_panel_message(query, render_logs_text(), get_back_keyboard("nav_logs"))
    elif data == "nav_help":
        await update_panel_message(query, render_help_text(), get_back_keyboard())
    elif data == "nav_settings":
        txt = sc(
            "🎛️ <b>group sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure &amp; kissing.\n"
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
            "🎛️ <b>group sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure &amp; kissing.\n"
            "• <b>normal:</b> balanced protection for daily groups."
            "</blockquote>\n"
            "✓ <i>strict mode selected.</i>"
        )
        await update_panel_message(query, txt, get_settings_keyboard(chat_id))
    elif data == "mode_normal":
        cfg["threshold"] = NORMAL_THRESHOLD
        cfg["enabled"] = True
        txt = sc(
            "🎛️ <b>group sensitivity mode</b>\n"
            "<blockquote>"
            f"• <b>active mode:</b> <code>{get_mode_text(cfg['threshold'])}</code>\n\n"
            "• <b>strict:</b> maximum security against borderline exposure &amp; kissing.\n"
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
    chat_title = chat.title or "Private"
    user = message.from_user
    if not user:
        return

    user_id = user.id
    user_name = user.full_name
    cfg = get_cfg(chat_id)

    try:
        await message.delete()
        STATS["deleted"] += 1
    except Exception as e:
        logger.error(f"Delete failed in chat {chat_id}: {e}")
        return

    is_admin = False
    if chat.type in ("group", "supergroup"):
        is_admin = await is_user_admin(chat_id, user_id, context)

    if is_admin:
        STATS["admin_warns"] += 1
        record_log(chat_title, user_name, user_id, "admin warn", item_type, score)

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

    record_log(chat_title, user_name, user_id, action_label, item_type, score)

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

    text_parts = [message.text or "", message.caption or ""]
    if message.sticker and message.sticker.set_name:
        text_parts.append(message.sticker.set_name)
    if message.forward_origin:
        origin_chat = getattr(message.forward_origin, "chat", None)
        if origin_chat and getattr(origin_chat, "title", None):
            text_parts.append(origin_chat.title)

    combined_text = " ".join(text_parts).strip()
    if combined_text:
        STATS["scanned_text"] += 1
        lower_txt = combined_text.lower()
        for pat in NSFW_TEXT_PATTERNS:
            if re.search(pat, lower_txt):
                label = "forwarded 18+ content" if message.forward_origin else "restricted text / link"
                await enforce_punishment(message, context, label)
                return

    # Always download full GIF (.mp4) & Video Sticker (.webm) instead of static first-frame thumbnail
    file_obj = None
    media_type = "image"
    is_video_stream = False
    suffix = ".jpg"

    if message.photo:
        file_obj = message.photo[1] if len(message.photo) > 1 else message.photo[0]
        media_type = "18+ photo"
    elif message.sticker:
        if message.sticker.is_video:
            file_obj = message.sticker
            media_type = "nsfw video sticker"
            is_video_stream = True
            suffix = ".webm"
        elif message.sticker.is_animated:
            if message.sticker.thumbnail:
                file_obj = message.sticker.thumbnail
                media_type = "nsfw animated sticker"
                suffix = ".webp"
        else:
            file_obj = message.sticker
            media_type = "nsfw sticker"
            suffix = ".webp"
    elif message.animation:
        # Download full animation stream (not just thumbnail!) so multi-frame kissing/NSFW is caught
        if (message.animation.file_size or 0) <= 8 * 1024 * 1024:
            file_obj = message.animation
            media_type = "nsfw gif"
            is_video_stream = True
            suffix = ".mp4"
        elif message.animation.thumbnail:
            file_obj = message.animation.thumbnail
            media_type = "nsfw gif"
    elif message.video:
        if (message.video.file_size or 0) <= 8 * 1024 * 1024:
            file_obj = message.video
            media_type = "18+ video"
            is_video_stream = True
            suffix = ".mp4"
        elif message.video.thumbnail:
            file_obj = message.video.thumbnail
            media_type = "18+ video"
    elif message.document:
        mime = (message.document.mime_type or "").lower()
        if mime.startswith("image/"):
            file_obj = message.document
            media_type = "18+ image file"
        elif message.document.thumbnail:
            file_obj = message.document.thumbnail
            media_type = "18+ media file"

    if file_obj:
        STATS["scanned_media"] += 1
        tmp_path = None
        try:
            tg_file = await context.bot.get_file(file_obj.file_id)
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp_path = tmp.name
            await tg_file.download_to_drive(tmp_path)

            is_strict = cfg["threshold"] <= 0.35
            score = await evaluate_media_file(tmp_path, is_video_stream, is_strict)
            logger.info(f"AI Scan [{media_type}] in {chat_id} -> score={score} (threshold={cfg['threshold']})")

            if score >= cfg["threshold"]:
                await enforce_punishment(message, context, media_type, score)
        except Exception as e:
            logger.error(f"Media scan error: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass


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
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("setbanner", cmd_setbanner))
    app.add_handler(CommandHandler("nsfw", cmd_nsfw))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CallbackQueryHandler(on_button_click))
    app.add_handler(
        MessageHandler(
            (
                filters.TEXT
                | filters.CAPTION
                | filters.PHOTO
                | filters.Sticker.ALL
                | filters.ANIMATION
                | filters.VIDEO
                | filters.Document.ALL
            )
            & ~filters.COMMAND,
            handle_incoming,
        )
    )

    logger.info(f"Privacy Hub Hybrid AI NSFW & Kissing Guardian live (Owner: {BOT_OWNER_ID})...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
