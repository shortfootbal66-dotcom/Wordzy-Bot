import os
import json
import asyncio
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
DB = "subscribers.json"


def load_subs():
    try:
        with open(DB, encoding="utf-8") as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_subs(subs):
    with open(DB, "w", encoding="utf-8") as f:
        json.dump(sorted(subs), f)


subs = load_subs()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs.add(update.effective_chat.id)
    save_subs(subs)
    await update.message.reply_text(
        "Xush kelibsiz! Wordzy ilovasini ochish uchun pastdagi menyu tugmasini bosing."
    )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(f"Obunachilar soni: {len(subs)} ta")


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    ok = 0
    fail = 0
    for chat_id in list(subs):
        try:
            await update.message.copy(chat_id=chat_id)
            ok += 1
        except Exception:
            fail += 1
            subs.discard(chat_id)
        await asyncio.sleep(0.05)
    save_subs(subs)
    await update.message.reply_text(f"Yuborildi: {ok} ta. Xato (bloklagan): {fail} ta.")


def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, broadcast))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
