import os
import json
import time
import hmac
import hashlib
import asyncio
import urllib.parse
import random
import logging
from aiohttp import web
from telegram import Update, LabeledPrice
from telegram.ext import (
    Application, CommandHandler, MessageHandler, PreCheckoutQueryHandler,
    ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wordzy")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR") or ("/data" if os.path.isdir("/data") else ".")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
os.makedirs(DATA_DIR, exist_ok=True)
SUBS_FILE = os.path.join(DATA_DIR, "subscribers.json")
ENT_FILE = os.path.join(DATA_DIR, "entitlements.json")
CHARGES_FILE = os.path.join(DATA_DIR, "charges.json")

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
charges = set(jload(CHARGES_FILE, []))


def save_charges():
    jsave(CHARGES_FILE, sorted(charges))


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


LAST_SEEN = {}  # uid -> oxirgi signal vaqti (xotirada, faqat son uchun)
WHO = {}        # uid -> (username, ism) — faqat admin /online buyrug'i uchun, ochiq API da yo'q
ONLINE_WINDOW = 180  # 3 daqiqa ichida signal bergan foydalanuvchilar online hisoblanadi


def online_count():
    now = time.time()
    for k in [k for k, t in LAST_SEEN.items() if now - t > 3600]:
        del LAST_SEEN[k]
        WHO.pop(k, None)
    return sum(1 for t in LAST_SEEN.values() if now - t < ONLINE_WINDOW)


def active(uid):
    e = ent.get(str(uid))
    if e and e.get("exp", 0) > time.time():
        return e
    return None


# ---------- Telegram buyruqlari ----------

WELCOME = "Xush kelibsiz! Wordzy ilovasini ochish uchun pastdagi menyu tugmasini bosing."
BANNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.png")
banner_file_id = None  # Telegram bir marta yuklangach, keyingi safar shu id bilan yuboriladi


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global banner_file_id
    subs.add(update.effective_chat.id)
    save_subs()
    try:
        if banner_file_id:
            await update.message.reply_photo(photo=banner_file_id, caption=WELCOME)
        else:
            with open(BANNER, "rb") as f:
                msg = await update.message.reply_photo(photo=f, caption=WELCOME)
            banner_file_id = msg.photo[-1].file_id
    except Exception:
        log.exception("START banner send failed")
        await update.message.reply_text(WELCOME)


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    paid = sum(1 for uid in ent if active(uid))
    await update.message.reply_text(
        f"Obunachilar soni: {len(subs)} ta\nFaol pullik foydalanuvchilar: {paid} ta\nHozir online: {online_count()} ta"
    )


async def online_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Faqat admin: hozir online turganlarning username/ismi va ID si."""
    if update.effective_user.id != ADMIN_ID:
        return
    now = time.time()
    rows = []
    for uid, t in LAST_SEEN.items():
        if now - t < ONLINE_WINDOW:
            uname, name = WHO.get(uid, ("", ""))
            who = f"@{uname}" if uname else (name or "(nomsiz)")
            rows.append(f"{who} — {uid}")
    if not rows:
        return await update.message.reply_text("Hozir online foydalanuvchi yo'q.")
    text = f"Hozir online: {len(rows)} ta\n" + "\n".join(rows)
    for i in range(0, len(text), 4000):
        await update.message.reply_text(text[i:i + 4000])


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
    try:
        plan, uid = sp.invoice_payload.split("|")
        p = PLANS[plan]
        log.info("PAYMENT uid=%s plan=%s charge=%s", uid, plan, sp.telegram_payment_charge_id)
        if sp.telegram_payment_charge_id in charges:
            log.info("PAYMENT duplicate charge %s ignored", sp.telegram_payment_charge_id)
        else:
            now = int(time.time())
            if sp.subscription_expiration_date:
                exp = int(sp.subscription_expiration_date)
            else:
                base = max(now, int(ent.get(uid, {}).get("exp", 0)))
                exp = base + p["days"] * 86400
            ent[uid] = {"plan": plan, "exp": exp}
            charges.add(sp.telegram_payment_charge_id)
            save_ent()
            save_charges()
            log.info("PAYMENT saved uid=%s exp=%s", uid, exp)
        await update.message.reply_text("To'lov qabul qilindi. Wordzy pullik imkoniyatlari faollashdi!")
    except Exception as e:
        log.exception("PAYMENT handler failed")
        if ADMIN_ID:
            try:
                await context.bot.send_message(ADMIN_ID, f"XATO: to'lovni qayta ishlashda xato: {e}\npayload={sp.invoice_payload}\ncharge={sp.telegram_payment_charge_id}")
            except Exception:
                pass
        await update.message.reply_text("To'lov qabul qilindi, lekin obuna faollashtirishda xato yuz berdi. Admin bilan bog'laning.")


async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /grant <user_id> <weekly|monthly|yearly> — qo'lda obuna berish."""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        uid, plan = context.args[0], context.args[1]
        p = PLANS[plan]
    except Exception:
        await update.message.reply_text("Foydalanish: /grant <user_id> <weekly|monthly|yearly>")
        return
    base = max(int(time.time()), int(ent.get(uid, {}).get("exp", 0)))
    ent[uid] = {"plan": plan, "exp": base + p["days"] * 86400}
    save_ent()
    log.info("GRANT uid=%s plan=%s", uid, plan)
    await update.message.reply_text(f"Berildi: {uid} → {plan}")


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /check <user_id> — foydalanuvchi holatini ko'rish."""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        uid = context.args[0]
    except Exception:
        await update.message.reply_text("Foydalanish: /check <user_id>")
        return
    e = active(uid)
    await update.message.reply_text(f"{uid}: " + (f"{e['plan']}, tugash: {e['exp']}" if e else "bepul yoki obuna muddati tugagan"))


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
    try:
        link = await APP.bot.create_invoice_link(**kwargs)
    except Exception as e:
        log.exception("INVOICE failed")
        return cors(web.json_response({"error": f"invoice: {e.__class__.__name__}"}, status=502))
    return cors(web.json_response({"link": link}))


@web.middleware
async def cors_mw(request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = e
    except Exception:
        log.exception("API error on %s", request.path)
        resp = web.json_response({"error": "server"}, status=500)
    return cors(resp)


async def description_loop():
    """Bot tavsifidagi online sonini har 10 daqiqada yangilaydi."""
    while True:
        try:
            n = online_count()
            await APP.bot.set_my_short_description(short_description=f"Wordzy: hozir online {n} ta foydalanuvchi")
        except Exception:
            log.exception("DESCRIPTION update failed")
        await asyncio.sleep(600)


# ---------- Online duel ----------
WORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "words.json")
BANK = jload(WORDS_FILE, [])  # [[en, uz, level], ...]
DUEL_Q = 5          # savollar soni
Q_TIME = 12         # har savolga soniya
MATCH_LIMIT = 150   # butun o'yin uchun maksimal soniya
# o'yin kaliti: (ko'rinadigan nom, savollar soni, yo'nalish)
GAMES = {"en2uz": ("EN → UZ", 5, "en2uz"),
         "uz2en": ("UZ → EN", 5, "uz2en"),
         "pen": ("Penalti (EN → UZ, 10 zarba)", 10, "en2uz"),
         "spr": ("Sprint (EN → UZ, 25 savol)", 25, "en2uz")}
QUEUE = {}          # uid -> (ism, vaqt, o'yin turi)
MATCHES = {}        # mid -> o'yin
USER_MATCH = {}     # uid -> mid
_mid = [0]


def _questions(direction, n):
    out = []
    for en, uz, _lv in random.sample(BANK, n):
        if direction == "uz2en":
            prompt, correct = uz, en
            pool = [w[0] for w in random.sample(BANK, 12) if w[0] != en]
        else:
            prompt, correct = en, uz
            pool = [w[1] for w in random.sample(BANK, 12) if w[1] != uz]
        opts = list(dict.fromkeys(pool))[:3] + [correct]
        random.shuffle(opts)
        out.append({"prompt": prompt, "o": opts, "a": opts.index(correct), "ans": correct})
    return out


def _player(uid, name):
    return {"uid": uid, "name": name, "score": 0, "lk": -1}  # lk: noto'g'ri javob bergan savol indeksi


def _new_match(a, b, game):
    _mid[0] += 1
    mid = str(_mid[0])
    now = time.time()
    _label, n, direction = GAMES[game]
    m = {"id": mid, "game": game, "status": "running", "start": now, "q": _questions(direction, n),
         "n": n, "limit": n * Q_TIME + 30,
         "cur": 0, "qstart": now, "last": None,
         "p": [_player(a[0], a[1]), _player(b[0], b[1])]}
    MATCHES[mid] = m
    USER_MATCH[a[0]] = mid
    USER_MATCH[b[0]] = mid
    return m


def _resolve(m, at, winner):
    """Joriy savolni yopadi. winner=None bo'lsa hech kim topmagan."""
    i = m["cur"]
    if winner:
        for p in m["p"]:
            if p["uid"] == winner:
                p["score"] += 1
    m["last"] = {"i": i, "win": winner, "ans": m["q"][i]["ans"]}
    m["cur"] += 1
    m["qstart"] = at
    if m["cur"] >= m["n"] or at - m["start"] > m["limit"]:
        m["status"] = "done"


def _tick(m, now):
    """Vaqti tugagan savollarni o'tkazib yuboradi (hech kim topmagan)."""
    while m["status"] == "running" and now - m["qstart"] > Q_TIME:
        _resolve(m, m["qstart"] + Q_TIME, None)
    if m["status"] == "running" and now - m["start"] > m["limit"]:
        m["status"] = "done"


def _gc(now):
    for uid in [u for u, (_, ts, _g) in QUEUE.items() if now - ts > 60]:
        del QUEUE[uid]
    for mid in [k for k, m in MATCHES.items() if m["status"] == "done" and now - m["start"] > 900]:
        del MATCHES[mid]
    for uid in [u for u, mid in USER_MATCH.items() if mid not in MATCHES]:
        del USER_MATCH[uid]


def _me_op(m, uid):
    me = next(p for p in m["p"] if p["uid"] == uid)
    op = next(p for p in m["p"] if p["uid"] != uid)
    return me, op


async def api_duel_join(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    game = body.get("game") if body.get("game") in GAMES else "en2uz"
    _gc(now)
    mid = USER_MATCH.get(uid)
    if mid and MATCHES.get(mid, {}).get("status") == "running":
        return web.json_response({"status": "matched"})
    if mid:
        USER_MATCH.pop(uid, None)  # tugagan o'yin xotirasini tozalash
    if uid in QUEUE and QUEUE[uid][2] == game:
        return web.json_response({"status": "waiting"})
    QUEUE.pop(uid, None)
    name = u.get("first_name", "Player")
    for oid, (oname, _ts, og) in list(QUEUE.items()):
        if og == game and oid != uid:
            del QUEUE[oid]
            _new_match((oid, oname), (uid, name), game)
            return web.json_response({"status": "matched"})
    QUEUE[uid] = (name, now, game)
    return web.json_response({"status": "waiting"})


async def api_duel_state(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    mid = USER_MATCH.get(uid)
    if not mid or mid not in MATCHES:
        return web.json_response({"status": "waiting" if uid in QUEUE else "idle"})
    m = MATCHES[mid]
    _tick(m, now)
    me, op = _me_op(m, uid)
    cur = m["cur"]
    out = {
        "status": m["status"],
        "total": m["n"],
        "game": GAMES[m["game"]][0],
        "mode": m["game"],
        "me": {"score": me["score"], "locked": me["lk"] == cur},
        "op": {"name": op["name"], "score": op["score"], "locked": op["lk"] == cur},
        "q": None, "last": None, "result": None,
    }
    last = m["last"]
    if last:
        res = "none" if not last["win"] else ("me" if last["win"] == uid else "op")
        out["last"] = {"i": last["i"], "res": res, "ans": last["ans"]}
    if m["status"] == "running":
        q = m["q"][cur]
        out["q"] = {"i": cur, "prompt": q["prompt"], "o": q["o"],
                    "left": max(0, round(Q_TIME - (now - m["qstart"]), 1))}
    else:
        out["result"] = ("win" if me["score"] > op["score"] else
                         "lose" if me["score"] < op["score"] else "draw")
        out["review"] = [{"prompt": q["prompt"], "ans": q["ans"]} for q in m["q"]]
    return web.json_response(out)


async def api_duel_answer(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    mid = USER_MATCH.get(uid)
    if not mid or mid not in MATCHES:
        return web.json_response({"error": "no_match"}, status=409)
    m = MATCHES[mid]
    _tick(m, now)
    if m["status"] != "running":
        return web.json_response({"error": "finished"}, status=409)
    try:
        qi = int(body.get("qi", -1))
    except (TypeError, ValueError):
        qi = -1
    if qi != m["cur"]:
        return web.json_response({"error": "late"}, status=409)  # savol allaqachon yopilgan
    me, op = _me_op(m, uid)
    if me["lk"] == m["cur"]:
        return web.json_response({"error": "locked"}, status=409)
    if body.get("choice") == m["q"][m["cur"]]["a"]:
        _resolve(m, now, uid)  # birinchi to'g'ri javob: savol yopiladi
        return web.json_response({"ok": True, "correct": True, "won": True})
    me["lk"] = m["cur"]
    if op["lk"] == m["cur"]:
        _resolve(m, now, None)  # ikkalasi ham xato
    return web.json_response({"ok": True, "correct": False, "won": False})


async def api_duel_cancel(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    QUEUE.pop(uid, None)
    mid = USER_MATCH.get(uid)
    if mid and MATCHES.get(mid, {}).get("status") == "done":
        USER_MATCH.pop(uid, None)
    return web.json_response({"ok": True})


async def api_online(request):
    """Ochiq son: faqat umumiy online soni, foydalanuvchi ma'lumoti yo'q."""
    return web.json_response({"online": online_count()})


async def api_ping(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    LAST_SEEN[str(u["id"])] = time.time()
    WHO[str(u["id"])] = (u.get("username") or "", u.get("first_name") or "")
    return web.json_response({"ok": True, "online": online_count()})


def build_web():
    w = web.Application(middlewares=[cors_mw])
    w.router.add_get("/api/me", api_me)
    w.router.add_post("/api/invoice", api_invoice)
    w.router.add_post("/api/ping", api_ping)
    w.router.add_get("/api/online", api_online)
    w.router.add_post("/api/duel/join", api_duel_join)
    w.router.add_get("/api/duel/state", api_duel_state)
    w.router.add_post("/api/duel/answer", api_duel_answer)
    w.router.add_post("/api/duel/cancel", api_duel_cancel)
    w.router.add_route("OPTIONS", "/api/{tail:.*}", options)
    return w


async def main():
    global APP
    APP = Application.builder().token(TOKEN).build()
    APP.add_handler(CommandHandler("start", start))
    APP.add_handler(CommandHandler("stats", stats))
    APP.add_handler(CommandHandler("online", online_list))
    APP.add_handler(CommandHandler("grant", grant))
    APP.add_handler(CommandHandler("check", check))
    APP.add_handler(PreCheckoutQueryHandler(precheckout))
    APP.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, paid))
    APP.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.SUCCESSFUL_PAYMENT, broadcast))
    await APP.initialize()
    await APP.start()
    await APP.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    runner = web.AppRunner(build_web())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("STARTUP port=%s data=%s subs=%d entitlements=%d charges=%d", PORT, DATA_DIR, len(subs), len(ent), len(charges))
    print(f"Bot ishga tushdi, port {PORT}, ma'lumotlar: {DATA_DIR}", flush=True)
    asyncio.create_task(description_loop())
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
