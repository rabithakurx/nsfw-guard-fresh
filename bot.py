import os
import re
import asyncio
import logging
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

CHAT_THRESHOLDS = {}
DEFAULT_THRESHOLD = 0.7

BAD_WORDS = [
    r"\b(nsfw|porn|xxx|nude|sex|18\+|boobs|dick|pussy|fuck)\b"
]

class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"NSFW Guard Fresh Bot is Running!")

def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

async def auto_delete_message(message, delay: int = 10):
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception as e:
        logger.warning(f"Auto-delete failed: {e}")

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "✅ **NSFW Guard Bot सक्रिय है!**\n\n"
        "• थ्रेशोल्ड बदलने के लिए: `/nsfw 0.7`\n"
        "• अनुचित मैसेज तुरंत डिलीट होंगे और चेतावनी 10 सेकंड में हट जाएगी।",
        parse_mode="Markdown"
    )

async def set_nsfw_threshold(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not context.args:
        current = CHAT_THRESHOLDS.get(chat_id, DEFAULT_THRESHOLD)
        await update.message.reply_text(
            f"वर्तमान थ्रेशोल्ड: `{current}`\nबदलने के लिए लिखें: `/nsfw 0.5`",
            parse_mode="Markdown"
        )
        return

    try:
        val = float(context.args[0])
        if 0.1 <= val <= 1.0:
            CHAT_THRESHOLDS[chat_id] = val
            msg = await update.message.reply_text(f"✅ NSFW थ्रेशोल्ड **{val}** पर सेट हो गया है।", parse_mode="Markdown")
            asyncio.create_task(auto_delete_message(msg, 10))
        else:
            await update.message.reply_text("⚠️ कृपया `0.1` से `1.0` के बीच का नंबर डालें।", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ सही फॉर्मेट: `/nsfw 0.7`", parse_mode="Markdown")

async def check_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return

    text = update.message.text.lower()
    for pattern in BAD_WORDS:
        if re.search(pattern, text):
            try:
                await update.message.delete()
                user_mention = update.message.from_user.mention_html()
                warn_msg = await update.message.chat.send_message(
                    f"⚠️ {user_mention}, यहाँ अनुचित शब्द भेजना मना है।\n<i>(10 सेकंड में हट जाएगा)</i>",
                    parse_mode="HTML"
                )
                asyncio.create_task(auto_delete_message(warn_msg, 10))
            except Exception as e:
                logger.error(f"Delete error: {e}")
            break

def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        logger.error("CRITICAL: BOT_TOKEN missing!")
        return

    threading.Thread(target=run_health_server, daemon=True).start()

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("nsfw", set_nsfw_threshold))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, check_message))

    logger.info("Bot polling started successfully...")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
