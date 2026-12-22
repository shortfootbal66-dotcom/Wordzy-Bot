import os
import json
import time
import hmac
import hashlib
import asyncio
import urllib.parse
from aiohttp import web
from telegram import Update, LabeledPrice
from telegram.ext import (
    Application, CommandHandler, MessageHandler, PreCheckoutQueryHandler,
    ContextTypes, filters,
)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR") or ("/data" if os.path.isdir("/data") else ".")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
os.makedirs(DATA_DIR, exist_ok=True)
SUBS_FILE = os.path.join(DATA_DIR, "subscribers.json")
ENT_FILE = os.path.join(DATA_DIR, "entitlements.json")

# Telegram Stars narxlari (XTR). Oylik — avtomatik yangilanadigan obuna (30 kun).
PLANS = {
    "weekly": {"title": "Wordzy haftalik", "stars": 30, "days": 7},
    "monthly": {"title": "Wordzy oylik", "stars": 80, "days": 30, "sub": True},
    "yearly": {"title": "Wordzy yillik", "stars": 600, "days": 365},
}
SUB_PERIOD = 2592000  # 30 kun, sekundda — Telegram obunasi faqat shu davr bilan ishlaydi


def jload(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def jsave(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


subs = set(jload(SUBS_FILE, []))
ent = jload(ENT_FILE, {})  # {"<uid>": {"plan": "...", "exp": unix}}
APP = None


def save_subs():
    jsave(SUBS_FILE, sorted(subs))


def save_ent():
    jsave(ENT_FILE, ent)


def verify_init(init_data):
    """Telegram Mini App initData imzosini tekshiradi. Foydalanuvchi dict yoki None qaytaradi."""
    if not init_data:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        recv_hash = parsed.pop("hash", None)
        if not recv_hash:
            return None
        check = "\n".join(f"{k}={parsed[k]}" for k in sorted(parsed))
        secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, recv_hash):
            return None
        if time.time() - int(parsed.get("auth_date", "0")) > 86400:
            return None
        return json.loads(parsed["user"])
    except Exception:
        return None


def active(uid):
    e = ent.get(str(uid))
    if e and e.get("exp", 0) > time.time():
        return e
    return None


# ---------- Telegram buyruqlari ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs.add(update.effective_chat.id)
    save_subs()
    await update.message.reply_text(
        "Xush kelibsiz! Wordzy ilovasini ochish uchun pastdagi menyu tugmasini bosing."
    )


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    paid = sum(1 for uid in ent if active(uid))
    await update.message.reply_text(
        f"Obunachilar soni: {len(subs)} ta\nFaol pullik foydalanuvchilar: {paid} ta"
    )


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    ok = fail = 0
    for chat_id in list(subs):
        try:
            await update.message.copy(chat_id=chat_id)
            ok += 1
        except Exception:
            fail += 1
            subs.discard(chat_id)
        await asyncio.sleep(0.05)
    save_subs()
    await update.message.reply_text(f"Yuborildi: {ok} ta. Xato (bloklagan): {fail} ta.")


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    plan = q.invoice_payload.split("|")[0]
    await q.answer(ok=plan in PLANS)


async def paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sp = update.message.successful_payment
    plan, uid = sp.invoice_payload.split("|")
    p = PLANS[plan]
    now = int(time.time())
    if sp.subscription_expiration_date:
        exp = int(sp.subscription_expiration_date)
    else:
        base = max(now, int(ent.get(uid, {}).get("exp", 0)))
        exp = base + p["days"] * 86400
    ent[uid] = {"plan": plan, "exp": exp}
    save_ent()
    await update.message.reply_text("To'lov qabul qilindi. Wordzy pullik imkoniyatlari faollashdi!")


# ---------- HTTP API (Mini App uchun) ----------

def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGIN
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


async def options(request):
    return cors(web.Response(status=204))


async def api_me(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return cors(web.json_response({"error": "auth"}, status=401))
    e = active(u["id"])
    return cors(web.json_response({
        "plan": e["plan"] if e else "free",
        "exp": e["exp"] if e else 0,
    }))


async def api_invoice(request):
    try:
        body = await request.json()
    except Exception:
        return cors(web.json_response({"error": "bad json"}, status=400))
    u = verify_init(body.get("initData", ""))
    plan = body.get("plan")
    if not u or plan not in PLANS:
        return cors(web.json_response({"error": "bad request"}, status=400))
    p = PLANS[plan]
    kwargs = dict(
        title=p["title"],
        description=f"{p['days']} kunlik kirish",
        payload=f"{plan}|{u['id']}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(p["title"], p["stars"])],
    )
    if p.get("sub"):
        kwargs["subscription_period"] = SUB_PERIOD
    link = await APP.bot.create_invoice_link(**kwargs)
    return cors(web.json_response({"link": link}))


def build_web():
    w = web.Application()
    w.router.add_get("/api/me", api_me)
    w.router.add_post("/api/invoice", api_invoice)
    w.router.add_route("OPTIONS", "/api/{tail:.*}", options)
    return w


async def main():
    global APP
    APP = Application.builder().token(TOKEN).build()
    APP.add_handler(CommandHandler("start", start))
    APP.add_handler(CommandHandler("stats", stats))
    APP.add_handler(PreCheckoutQueryHandler(precheckout))
    APP.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, paid))
    APP.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.SUCCESSFUL_PAYMENT, broadcast))
    await APP.initialize()
    await APP.start()
    await APP.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    runner = web.AppRunner(build_web())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"Bot ishga tushdi, port {PORT}, ma'lumotlar: {DATA_DIR}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
