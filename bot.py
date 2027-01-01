import os
import json
import time
import hmac
import hashlib
import asyncio
import urllib.parse
import random
from datetime import datetime, timedelta, timezone
# Barcha vaqtlar Toshkent (UTC+5) bo'yicha ko'rsatilsin
os.environ["TZ"] = os.environ.get("BOT_TZ", "Asia/Tashkent")
if hasattr(time, "tzset"):
    time.tzset()
import logging
from aiohttp import web
from telegram import Update, LabeledPrice, BotCommand, BotCommandScopeChat, BotCommandScopeDefault
from telegram.error import Forbidden, NetworkError, TimedOut
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, PreCheckoutQueryHandler,
    CallbackQueryHandler, ContextTypes, filters, ApplicationHandlerStop,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("wordzy")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
# Bot egasining Telegram ID si: Pro/VIP barcha cheklovlari server tomondan ochiladi.
OWNER_ID = int(os.environ.get("OWNER_ID", "7166100081"))
PORT = int(os.environ.get("PORT", "8080"))
DATA_DIR = os.environ.get("DATA_DIR") or ("/data" if os.path.isdir("/data") else ".")
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
os.makedirs(DATA_DIR, exist_ok=True)
SUBS_FILE = os.path.join(DATA_DIR, "subscribers.json")
ENT_FILE = os.path.join(DATA_DIR, "entitlements.json")
CHARGES_FILE = os.path.join(DATA_DIR, "charges.json")
PAYLOG_FILE = os.path.join(DATA_DIR, "payments.json")  # [{t, uid, plan, stars, charge, exp}] — so'nggi 500 ta
USERS_FILE = os.path.join(DATA_DIR, "users.json")  # doimiy: uid -> {username, name, first_seen}
RATING_FILE = os.path.join(DATA_DIR, "ratings.json")  # uid -> {"r","w","l","d","name"}
REFS_FILE = os.path.join(DATA_DIR, "referrals.json")  # {"by": {new_uid: ref_uid}, "count": {...}, "days": {...}}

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
USERS = jload(USERS_FILE, {})
_users_dirty = [False]


def fix_legacy_first_seen():
    """Eski first_seen (UTC deb hisoblanadi) ni epoch + Toshkent vaqtiga o'tkazadi. Bir marta ishlaydi."""
    import calendar
    changed = False
    for rec in USERS.values():
        if "first_ts" in rec or not rec.get("first_seen"):
            continue
        try:
            ep = calendar.timegm(time.strptime(rec["first_seen"], "%Y-%m-%d %H:%M"))
        except ValueError:
            continue
        rec["first_ts"] = ep
        rec["first_seen"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(ep))
        changed = True
    if changed:
        jsave(USERS_FILE, USERS)
    return changed


def remember_user(uid, username, name):
    """Foydalanuvchini doimiy ro'yxatga oladi (faqat o'zgarganda diskka yozadi)."""
    uid = str(uid)
    rec = USERS.get(uid)
    new = {"username": username or "", "name": name or ""}
    if rec is None:
        new["first_ts"] = int(time.time())
        new["first_seen"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(new["first_ts"]))
        USERS[uid] = {**new}
        _users_dirty[0] = True
    elif rec.get("username") != new["username"] or rec.get("name") != new["name"]:
        rec.update(new)
        _users_dirty[0] = True
    if _users_dirty[0]:
        jsave(USERS_FILE, USERS)
        _users_dirty[0] = False
ent = jload(ENT_FILE, {})  # {"<uid>": {"plan": "...", "exp": unix}}
REFS = jload(REFS_FILE, {"by": {}, "count": {}, "days": {}})
RATINGS = jload(RATING_FILE, {})
RATING_START = 1000
RATING_K = 32
LEAVE_GRACE = 15   # shuncha soniya so'rov yubormasa, duel tark etilgan hisoblanadi
REF_GROUP = 5            # har 5 ta yangi do'st uchun
REF_DAYS_PER_GROUP = 3   # taklif qilgan odamga 3 kun Pro
REF_MAX_DAYS = 30         # bitta odam ko'pi bilan shuncha bonus kun oladi
APP = None
charges = set(jload(CHARGES_FILE, []))
PAYLOG = jload(PAYLOG_FILE, [])
REFUNDS_FILE = os.path.join(DATA_DIR, "refunds.json")
REFUNDS = set(jload(REFUNDS_FILE, []))
RSTATE_FILE = os.path.join(DATA_DIR, "report_state.json")
RSTATE = jload(RSTATE_FILE, {})
MISS_FILE = os.path.join(DATA_DIR, "misses.json")      # so'z -> noto'g'ri javoblar soni
FAST_FILE = os.path.join(DATA_DIR, "fast.json")        # uid -> {"n": javoblar, "f": juda tez to'g'rilar}
DUELLOG_FILE = os.path.join(DATA_DIR, "duellog.json")  # [{t, game, names, winners, forfeit, deltas}]
PROMO_FILE = os.path.join(DATA_DIR, "promo.json")      # {"mult": 2, "until": ts}
REMIND_FILE = os.path.join(DATA_DIR, "reminders.json") # {"on": bool, "sent": {uid: ts}, "pro_sent": {uid: exp}}
MISS = jload(MISS_FILE, {})
BAN_FILE = os.path.join(DATA_DIR, "banned.json")
MAINT_FILE = os.path.join(DATA_DIR, "maintenance.json")
ALOG_FILE = os.path.join(DATA_DIR, "actions.json")
BANNED = set(jload(BAN_FILE, []))
MAINT = jload(MAINT_FILE, {"on": False, "msg": ""})
ALOG = jload(ALOG_FILE, [])
PROG_FILE = os.path.join(DATA_DIR, "progress.json")  # uid -> {"last": ts, "sum": {...}, "t": sync_ts}
PROG = jload(PROG_FILE, {})
ERRQ = []   # xato xabarlari navbati (adminga guruhlab yuboriladi)
FAST = jload(FAST_FILE, {})
DUELLOG = jload(DUELLOG_FILE, [])
PROMO = jload(PROMO_FILE, {})
REMIND = jload(REMIND_FILE, {"on": False, "sent": {}, "pro_sent": {}})


def save_charges():
    jsave(CHARGES_FILE, sorted(charges))


def save_subs():
    jsave(SUBS_FILE, sorted(subs))


def save_ent():
    jsave(ENT_FILE, ent)


def save_refs():
    jsave(REFS_FILE, REFS)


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


def is_owner(uid):
    try:
        return int(uid) == OWNER_ID
    except (TypeError, ValueError):
        return False


def is_admin(uid):
    try:
        return int(uid) in {ADMIN_ID, OWNER_ID}
    except (TypeError, ValueError):
        return False


def active(uid):
    # Egasi doimiy Owner VIP: obuna muddati va to'lov tekshiruviga bog'liq emas.
    if is_owner(uid):
        return {"plan": "owner", "exp": 4102444800, "owner": True}
    e = ent.get(str(uid))
    if e and e.get("exp", 0) > time.time():
        return e
    return None


# ---------- Telegram buyruqlari ----------

WELCOME = "Xush kelibsiz! Wordzy ilovasini ochish uchun pastdagi menyu tugmasini bosing."
BANNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.png")
banner_file_id = None  # Telegram bir marta yuklangach, keyingi safar shu id bilan yuboriladi


def _promo_days():
    """Aksiya faol bo'lsa, taklif bonusi ko'paytiriladi."""
    if PROMO.get("until", 0) > time.time() and PROMO.get("mult", 1) > 1:
        return REF_DAYS_PER_GROUP * int(PROMO["mult"])
    return REF_DAYS_PER_GROUP


def grant_referral(ref, new):
    """Yangi foydalanuvchi taklif havolasi orqali kirsa, taklif qilgan odamga bonus kun. Bir marta."""
    if new in REFS["by"] or ref == new:
        return None
    REFS["by"][new] = ref
    REFS["count"][ref] = REFS["count"].get(ref, 0) + 1
    granted = 0
    # Har REF_GROUP ta do'stda bir marta REF_DAYS_PER_GROUP kun; jami REF_MAX_DAYS dan oshmaydi.
    if REFS["count"][ref] % REF_GROUP == 0 and REFS["days"].get(ref, 0) + REF_DAYS_PER_GROUP <= REF_MAX_DAYS:
        cur = ent.get(ref, {})
        base = max(int(time.time()), int(cur.get("exp", 0)))
        gd = _promo_days()
        ent[ref] = {**cur, "plan": cur.get("plan") or "referral", "exp": base + gd * 86400}
        REFS["days"][ref] = REFS["days"].get(ref, 0) + gd
        granted = gd
        save_ent()
    save_refs()
    log.info("REFERRAL ref=%s new=%s granted_days=%s", ref, new, granted)
    return granted


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global banner_file_id
    subs.add(update.effective_chat.id)
    save_subs()
    eu = update.effective_user
    if eu:
        is_new = str(eu.id) not in USERS
        if is_new and context.args and context.args[0].startswith("ref_"):
            ref = context.args[0][4:]
            if ref.isdigit():
                granted = grant_referral(ref, str(eu.id))
                try:
                    cnt = REFS["count"].get(ref, 0)
                    if granted:
                        text = f"🎉 Do'stingiz Wordzy'ga qo'shildi! {REF_GROUP} ta do'st to'ldi — sizga +{granted} kun Pro berildi."
                    else:
                        left = REF_GROUP - cnt % REF_GROUP
                        text = f"🎉 Do'stingiz Wordzy'ga qo'shildi! Jami taklif: {cnt}. Yana {left} ta do'st qo'shsangiz +{REF_DAYS_PER_GROUP} kun Pro olasiz."
                    await context.bot.send_message(int(ref), text)
                except Exception:
                    log.exception("REFERRAL notify failed")
        remember_user(eu.id, eu.username, eu.first_name)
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
    if not is_admin(update.effective_user.id):
        return
    paid = sum(1 for uid in ent if active(uid))
    await update.message.reply_text(
        f"Obunachilar soni: {len(subs)} ta\nFaol pullik foydalanuvchilar: {paid} ta\nHozir online: {online_count()} ta"
    )


async def online_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Faqat admin: hozir online turganlarning username/ismi va ID si."""
    if not is_admin(update.effective_user.id):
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


async def users_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Faqat admin: botga kirgan (yoki ilovani ochgan) barcha foydalanuvchilar."""
    if not is_admin(update.effective_user.id):
        return
    rows = []
    for uid, r in sorted(USERS.items(), key=lambda kv: kv[1].get("first_seen", "")):
        who = f"@{r['username']}" if r.get("username") else (r.get("name") or "(nomsiz)")
        rows.append(f"{who} — {uid} — {r.get('first_seen', '')}")
    # Yangi ro'yxatdan oldin botga kirganlar: faqat chat ID si ma'lum (username yo'q)
    old = [str(c) for c in sorted(subs) if str(c) not in USERS]
    for cid in old:
        rows.append(f"(username noma'lum) — {cid} — eski obunachi")
    if not rows:
        return await update.message.reply_text("Hali saqlangan foydalanuvchi yo'q.")
    head = (f"Jami: {len(rows)} ta (username bilan: {sum(1 for r in USERS.values() if r.get('username'))} ta, "
            f"faqat ID: {len(old)} ta)\n")
    text = head + "\n".join(rows)
    for i in range(0, len(text), 4000):
        await update.message.reply_text(text[i:i + 4000])


async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    ok = fail = 0
    for chat_id in list(subs):
        try:
            await update.message.copy(chat_id=chat_id)
            ok += 1
        except Forbidden:
            fail += 1
            subs.discard(chat_id)  # bot bloklangan yoki chat yo'q
        except Exception:
            fail += 1  # vaqtinchalik xato: obunachini o'chirmaymiz
        await asyncio.sleep(0.05)
    save_subs()
    await update.message.reply_text(f"Yuborildi: {ok} ta. Xato (bloklagan): {fail} ta.")


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    plan = q.invoice_payload.split("|")[0]
    await q.answer(ok=plan in PLANS)


def apply_payment(uid, plan, charge_id, sub_exp=None):
    """Bitta to'lovni bir marta qo'llaydi. Yangi muddat (exp) yoki None (allaqachon qo'llangan) qaytaradi."""
    uid, charge_id = str(uid), str(charge_id)
    if charge_id in charges or plan not in PLANS:
        return None
    now = int(time.time())
    if sub_exp:
        exp = int(sub_exp)
    else:
        base = max(now, int(ent.get(uid, {}).get("exp", 0)))
        exp = base + PLANS[plan]["days"] * 86400
    ent[uid] = {"plan": plan, "exp": exp, "charge": charge_id}
    charges.add(charge_id)
    save_ent()
    save_charges()
    PAYLOG.append({"t": now, "uid": uid, "plan": plan, "stars": PLANS[plan].get("stars", 0), "charge": charge_id, "exp": exp})
    del PAYLOG[:-500]
    jsave(PAYLOG_FILE, PAYLOG)
    log.info("PAYMENT applied uid=%s plan=%s exp=%s charge=%s", uid, plan, exp, charge_id)
    return exp


def fmt_exp(exp):
    tz = timezone(timedelta(hours=5))  # Toshkent vaqti
    return datetime.fromtimestamp(int(exp), tz).strftime("%d.%m.%Y %H:%M")


RECON_AT = {}  # uid -> oxirgi tekshiruv vaqti (spamdan himoya)


def _tx_ts(d):
    """PTB StarTransaction.date ni datetime qiladi, lekin ba'zi versiyalarda int bo'lishi mumkin."""
    if isinstance(d, datetime):
        return d.timestamp()
    return float(d or 0)


async def reconcile(uid):
    """Telegram yulduz tranzaksiyalarini tekshirib, to'lovi bor-u Pro ochilmagan foydalanuvchiga Pro beradi."""
    uid = str(uid)
    now = time.time()
    if now - RECON_AT.get(uid, 0) < 15:
        return False
    RECON_AT[uid] = now
    try:
        res = await APP.bot.get_star_transactions(limit=100)
    except Exception:
        log.exception("RECONCILE get_star_transactions failed")
        return False
    applied = False
    for t in res.transactions:
        try:
            src = t.source
            payload = getattr(src, "invoice_payload", None)
            if not payload or "|" not in payload or t.amount <= 0:
                continue
            plan, _ = payload.split("|", 1)
            payer = getattr(getattr(src, "user", None), "id", None)
            if str(payer) != uid or plan not in PLANS or now - _tx_ts(t.date) > 3 * 86400:
                continue
            if apply_payment(uid, plan, t.id):
                log.info("RECONCILE granted uid=%s plan=%s charge=%s", uid, plan, t.id)
                applied = True
        except Exception:
            log.exception("RECONCILE item failed")
    return applied


async def paid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sp = update.message.successful_payment
    payer = str(update.effective_user.id)
    try:
        plan, pay_uid = sp.invoice_payload.split("|", 1)
        if plan not in PLANS:
            raise ValueError(f"noma'lum tarif: {plan}")
        if pay_uid != payer:
            # Invoys havola orqali boshqa odamga yuborilgan bo'lishi mumkin: to'lagan odamga Pro beramiz
            log.warning("PAYMENT payer %s differs from invoice owner %s", payer, pay_uid)
        # SuccessfulPayment'da subscription_expiration_date yo'q (PTB 21.6): muddatni tarif kunlari bo'yicha hisoblaymiz
        exp = apply_payment(payer, plan, sp.telegram_payment_charge_id,
                            sub_exp=getattr(sp, "subscription_expiration_date", None))
        if exp is None:
            exp = int(ent.get(payer, {}).get("exp", 0))
        title = PLANS[plan]["title"]
        await update.message.reply_text(
            f"✅ To'lov qabul qilindi!\nTarif: {title}\nPro {fmt_exp(exp)} gacha faol.")
    except Exception as e:
        log.exception("PAYMENT handler failed")
        if ADMIN_ID:
            try:
                await context.bot.send_message(ADMIN_ID, f"XATO: to'lovni qayta ishlashda xato: {e}\npayload={sp.invoice_payload}\ncharge={sp.telegram_payment_charge_id}")
            except Exception:
                pass
        await update.message.reply_text("To'lov qabul qilindi, lekin obuna faollashtirishda xato yuz berdi. Admin bilan bog'laning.")


def _uname(uid):
    rec = USERS.get(str(uid), {})
    return rec.get("name") or (("@" + rec["username"]) if rec.get("username") else "") or f"ID {uid}"


def _admin_summary():
    rate = sorted(RATINGS.items(), key=lambda kv: (-kv[1]["r"], -kv[1]["w"]))[:10]
    refs = sorted(REFS["count"].items(), key=lambda kv: -kv[1])[:10]
    rooms = []
    for code, rm in ROOMS.items():
        host = rm.get("host", "")
        rooms.append({"code": code, "host": _uname(host), "members": len(rm.get("members", {}))})
    pays = list(reversed(PAYLOG[-20:]))
    pro_now = sum(1 for k in ent if active(k))
    return {
        "users": len(USERS), "pro": pro_now, "rated": len(RATINGS),
        "duels": sum(v["w"] + v["l"] + v["d"] for v in RATINGS.values()) // 2,
        "rating_top": [{"name": _uname(k), "r": v["r"], "w": v["w"], "l": v["l"], "d": v["d"]} for k, v in rate],
        "ref_top": [{"name": _uname(k), "count": c, "days": REFS["days"].get(k, 0)} for k, c in refs],
        "rooms": rooms,
        "payments": [{"t": time.strftime("%d.%m %H:%M", time.localtime(x["t"])), "name": _uname(x["uid"]), "plan": x["plan"], "stars": x.get("stars", 0)} for x in pays],
    }


async def admin_rating(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /reyting — eng yaxshi o'yinchilar va duel statistikasi."""
    if not is_admin(update.effective_user.id):
        return
    d = _admin_summary()
    lines = [f"🏅 Reyting (jami {d['rated']} o'yinchi, {d['duels']} ta duel)"]
    for i, r in enumerate(d["rating_top"], 1):
        lines.append(f"{i}. {r['name']} — {r['r']} · {r['w']}W {r['l']}L {r['d']}D")
    await update.message.reply_text("\n".join(lines) if len(lines) > 1 else "Hali reyting yo'q.")


async def admin_referrals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /takliflar — eng ko'p do'st taklif qilganlar."""
    if not is_admin(update.effective_user.id):
        return
    d = _admin_summary()
    lines = ["👥 Taklif statistikasi"]
    for i, r in enumerate(d["ref_top"], 1):
        lines.append(f"{i}. {r['name']} — {r['count']} do'st · bonus {r['days']} kun")
    await update.message.reply_text("\n".join(lines) if len(lines) > 1 else "Hali taklif yo'q.")


async def admin_rooms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /xonalar — faol jonli dars xonalari."""
    if not is_admin(update.effective_user.id):
        return
    d = _admin_summary()
    lines = [f"🎥 Faol xonalar: {len(d['rooms'])}"]
    for r in d["rooms"]:
        lines.append(f"• {r['code']} — ustoz: {r['host']} · {r['members']} kishi")
    await update.message.reply_text("\n".join(lines))


async def admin_payments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /tolovlar — so'nggi to'lovlar jurnali."""
    if not is_admin(update.effective_user.id):
        return
    d = _admin_summary()
    if not d["payments"]:
        await update.message.reply_text("Hali to'lovlar yo'q.")
        return
    lines = ["💫 So'nggi to'lovlar"]
    for x in d["payments"]:
        lines.append(f"{x['t']} · {x['name']} · {x['plan']} · {x['stars']}⭐")
    await update.message.reply_text("\n".join(lines))


def _tashkent_today():
    return datetime.now(timezone(timedelta(hours=5))).strftime("%Y-%m-%d")


def daily_report_text():
    y = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    new_users = sum(1 for r in USERS.values() if str(r.get("first_seen", "")).startswith(y))
    pays = [x for x in PAYLOG if time.strftime("%Y-%m-%d", time.localtime(x["t"])) == y and not x.get("refund")]
    stars = sum(int(x.get("stars", 0)) for x in pays)
    rated_duels = sum(v["w"] + v["l"] + v["d"] for v in RATINGS.values()) // 2
    pro_now = sum(1 for k in ent if active(k))
    return (
        f"📊 Kunlik hisobot ({y})\n"
        f"• Yangi foydalanuvchi: {new_users}\n"
        f"• To'lovlar: {len(pays)} ta, {stars}⭐\n"
        f"• Jami foydalanuvchi: {len(USERS)}\n"
        f"• Faol Pro: {pro_now}\n"
        f"• Jami reytingli duel: {rated_duels}"
    )


async def daily_report_loop():
    """Har kuni soat 09:00 (Toshkent) da adminga hisobot. Bir kunda bir marta."""
    while True:
        try:
            now = datetime.now(timezone(timedelta(hours=5)))
            if now.hour >= 9 and RSTATE.get("last") != _tashkent_today():
                await APP.bot.send_message(ADMIN_ID, daily_report_text())
                await send_backup(APP.bot, ADMIN_ID)
                RSTATE["last"] = _tashkent_today()
                jsave(RSTATE_FILE, RSTATE)
        except Exception:
            log.exception("DAILY REPORT failed")
        await asyncio.sleep(600)


async def admin_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /user <id> — foydalanuvchi to'liq profili."""
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0])
    except Exception:
        await update.message.reply_text("Foydalanish: /user <user_id>")
        return
    rec = USERS.get(uid, {})
    e = active(uid)
    plan = PLANS[e["plan"]]["title"] if e and e.get("plan") in PLANS else ("Taklif bonusi" if e else "yo'q")
    exp = fmt_exp(e["exp"]) if e else "—"
    rt = _rating_of(uid)
    pays = [x for x in PAYLOG if x["uid"] == uid and not x.get("refund")]
    by = REFS["by"].get(uid)
    lines = [
        f"👤 {_uname(uid)}" + (f" (@{rec['username']})" if rec.get("username") else ""),
        f"ID: {uid}",
        f"Birinchi kirgan: {time.strftime('%d.%m.%Y %H:%M', time.localtime(rec['first_ts'])) if rec.get('first_ts') else rec.get('first_seen', '—')}",
        f"Tarif: {plan} · muddat: {exp}",
        f"Reyting: {rt['r']} · {rt['w']}W {rt['l']}L {rt['d']}D",
        f"Takliflar: {REFS['count'].get(uid, 0)} do'st · bonus {REFS['days'].get(uid, 0)} kun",
        f"Kim taklif qilgan: {_uname(by) if by else '—'}",
        f"To'lovlar: {len(pays)} ta, {sum(int(x.get('stars', 0)) for x in pays)}⭐",
    ] + _activity_lines(uid)
    await update.message.reply_text("\n".join(lines)[:4000])


async def admin_refund(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /refund <charge_id> — yulduzlarni qaytarish va Pro ni o'chirish."""
    if not is_admin(update.effective_user.id):
        return
    try:
        cid = str(context.args[0])
    except Exception:
        await update.message.reply_text("Foydalanish: /refund <charge_id>  (charge_id ni /tolovlar dan oling)")
        return
    if cid in REFUNDS:
        await update.message.reply_text("Bu to'lov allaqachon qaytarilgan.")
        return
    rec = next((x for x in PAYLOG if x.get("charge") == cid and not x.get("refund")), None)
    if not rec:
        await update.message.reply_text("Bunday to'lov topilmadi. charge_id ni /tolovlar jurnalidan oling.")
        return
    uid = str(rec["uid"])
    try:
        ok = await context.bot.refund_star_payment(user_id=int(uid), telegram_payment_charge_id=cid)
    except Exception as ex:
        log.exception("REFUND failed charge=%s", cid)
        await update.message.reply_text(f"Qaytarishda xatolik: {ex}")
        return
    if not ok:
        await update.message.reply_text("Telegram qaytarishni rad etdi.")
        return
    REFUNDS.add(cid)
    jsave(REFUNDS_FILE, sorted(REFUNDS))
    PAYLOG.append({"t": int(time.time()), "uid": uid, "plan": rec["plan"], "stars": -int(rec.get("stars", 0)), "charge": cid, "refund": True})
    jsave(PAYLOG_FILE, PAYLOG)
    e = ent.get(uid)
    revoked = False
    if e and e.get("charge") == cid:
        ent.pop(uid, None)
        save_ent()
        revoked = True
    alog(update.effective_user.id, f"qaytarish {uid} {rec.get('stars', 0)}⭐")
    log.info("REFUND uid=%s charge=%s revoked=%s", uid, cid, revoked)
    try:
        await context.bot.send_message(int(uid), "↩️ Sizning to'lovingiz qaytarildi." + (" Pro obuna o'chirildi." if revoked else ""))
    except Exception:
        log.exception("REFUND notify failed")
    await update.message.reply_text(f"Qaytarildi: {uid} · {rec['stars']}⭐" + (" · Pro o'chirildi" if revoked else " · Pro (boshqa to'lovdan) saqlandi"))


def _day_of(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


async def admin_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /dashboard — hozirgi holat, bir qarashda."""
    if not is_admin(update.effective_user.id):
        return
    today = _day_of(time.time())
    new_today = sum(1 for r in USERS.values() if str(r.get("first_seen", "")).startswith(today))
    pays_today = [x for x in PAYLOG if _day_of(x["t"]) == today and not x.get("refund")]
    running = sum(1 for m in MATCHES.values() if m["status"] == "running")
    pro_now = sum(1 for k in ent if active(k))
    promo = f"\n🎁 Aksiya: x{PROMO['mult']} ({fmt_exp(PROMO['until'])} gacha)" if PROMO.get("until", 0) > time.time() else ""
    await update.message.reply_text(
        "📟 Dashboard\n"
        f"• Hozir online: {online_count()}\n"
        f"• Faol duellar: {running}\n"
        f"• Faol jonli dars xonalari: {len(ROOMS)}\n"
        f"• Bugun yangi: {new_today} · to'lov: {len(pays_today)} ta, {sum(int(x.get('stars', 0)) for x in pays_today)}⭐\n"
        f"• Jami: {len(USERS)} foydalanuvchi, {pro_now} Pro"
        + promo)


async def admin_weekly(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /haftalik — oxirgi 7 kun: yangi foydalanuvchilar va to'lovlar."""
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(weekly_chart_text(), parse_mode="HTML")


def weekly_chart_text():
    """Oxirgi 7 kun: har bir kun bir qatorda — yangi foydalanuvchilar va to'langan Stars."""
    days = [_day_of(time.time() - 86400 * i) for i in range(6, -1, -1)]
    newu = {d: sum(1 for r in USERS.values() if str(r.get("first_seen", "")).startswith(d)) for d in days}
    stars = {d: sum(int(x.get("stars", 0)) for x in PAYLOG if _day_of(x["t"]) == d and not x.get("refund")) for d in days}
    lines = ["📈 <b>Oxirgi 7 kun</b>", ""]
    for d in days:
        lines.append(f"{d[5:]}: {newu[d]} ta yangi · {stars[d]} ⭐")
    lines.append("")
    lines.append(f"<b>Jami:</b> {sum(newu.values())} ta yangi · {sum(stars.values())} ⭐")
    return "\n".join(lines)


async def admin_misses(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /xatolar — eng ko'p xato qilingan so'zlar."""
    if not is_admin(update.effective_user.id):
        return
    top = sorted(MISS.items(), key=lambda kv: -kv[1])[:20]
    if not top:
        await update.message.reply_text("Hali xato yozuvlari yo'q.")
        return
    await update.message.reply_text("❌ Eng ko'p xato qilingan so'zlar\n" + "\n".join(f"{i}. {w} — {n}" for i, (w, n) in enumerate(top, 1)))


async def admin_suspicious(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /shubhali — juda tez javob beradigan (bot ehtimoli) foydalanuvchilar. Bloklamaydi, faqat ko'rsatadi."""
    if not is_admin(update.effective_user.id):
        return
    rows = []
    for uid, r in FAST.items():
        if r["n"] >= 10 and r["f"] / r["n"] >= 0.6:
            rows.append((r["f"] / r["n"], uid, r["n"]))
    rows.sort(reverse=True)
    if not rows:
        await update.message.reply_text("Shubhali faollik topilmadi.")
        return
    lines = ["🚩 Shubhali (juda tez to'g'ri javoblar)"]
    for ratio, uid, n in rows[:10]:
        lines.append(f"• {_uname(uid)} ({uid}) — {round(ratio * 100)}% tez, {n} javob")
    lines.append("Eslatma: bu faqat belgi. Qaror o'zingizniki.")
    await update.message.reply_text("\n".join(lines))


async def admin_promo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /aksiya <ko'paytirgich> <soat> yoki /aksiya off — taklif bonusini vaqtincha oshirish."""
    if not is_admin(update.effective_user.id):
        return
    args = context.args or []
    if not args or args[0] == "off":
        PROMO.clear()
        jsave(PROMO_FILE, PROMO)
        await update.message.reply_text("Aksiya o'chirildi.")
        return
    try:
        mult, hours = int(args[0]), float(args[1])
        assert 2 <= mult <= 5 and 0 < hours <= 168
    except Exception:
        await update.message.reply_text("Foydalanish: /aksiya <2-5> <soat (1-168)>  yoki  /aksiya off")
        return
    alog(update.effective_user.id, f"aksiya x{mult} {hours:g}s")
    PROMO.clear(); PROMO.update({"mult": mult, "until": time.time() + hours * 3600})
    jsave(PROMO_FILE, PROMO)
    await update.message.reply_text(f"Aksiya yoqildi: taklif bonusi x{mult}, {hours:g} soat.")


async def admin_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /eslatma on|off — uzoq kirmaganlarga va Pro muddati tugayotganlarga avtomatik eslatma."""
    if not is_admin(update.effective_user.id):
        return
    arg = (context.args or [""])[0]
    if arg not in ("on", "off"):
        state = "yoqilgan" if REMIND["on"] else "o‘chirilgan"
        await update.message.reply_text(f"Hozir: {state}. Foydalanish: /eslatma on|off")
        return
    REMIND["on"] = arg == "on"
    jsave(REMIND_FILE, REMIND)
    await update.message.reply_text("Eslatmalar yoqildi." if REMIND["on"] else "Eslatmalar o'chirildi.")


async def admin_gazette_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /gazeta — haftalik duel gazetasini hozir ko'rish."""
    if not is_admin(update.effective_user.id):
        return
    await update.message.reply_text(gazette_text())


def gazette_text():
    week = [d for d in DUELLOG if time.time() - d["t"] < 7 * 86400]
    if not week:
        return "📰 Bu hafta duel bo'lmadi."
    wins, plays, gains = {}, {}, {}
    for d in week:
        for n in d["names"]:
            plays[n] = plays.get(n, 0) + 1
            gains[n] = gains.get(n, 0) + d["deltas"].get(n, 0)
        for n in d["winners"]:
            wins[n] = wins.get(n, 0) + 1
    def best(dct):
        return max(dct.items(), key=lambda kv: kv[1]) if dct else ("—", 0)
    w, wn = best(wins); p, pn = best(plays); g, gv = best(gains)
    return (
        "📰 Wordzy duel gazetasi (so'nggi 7 kun)\n"
        f"🎮 Jami duel: {len(week)}\n"
        f"🏆 Eng ko'p g'alaba: {w} — {wn}\n"
        f"⚔️ Eng faol: {p} — {pn} duel\n"
        f"📈 Eng katta reyting o'sishi: {g} — {gv:+d}"
    )


async def gazette_loop():
    """Har yakshanba soat 20:00 (Toshkent) da gazetani adminga yuboradi, haftada bir marta."""
    while True:
        try:
            now = datetime.now(timezone(timedelta(hours=5)))
            key = now.strftime("%G-W%V")
            if now.weekday() == 6 and now.hour >= 20 and RSTATE.get("gazette") != key:
                await APP.bot.send_message(ADMIN_ID, gazette_text())
                RSTATE["gazette"] = key
                jsave(RSTATE_FILE, RSTATE)
        except Exception:
            log.exception("GAZETTE failed")
        await asyncio.sleep(900)


async def reminders_loop():
    """Har kuni 11:00 (Toshkent) da, faqat /eslatma on bo'lsa, eslatma yuboradi."""
    while True:
        try:
            now = datetime.now(timezone(timedelta(hours=5)))
            key = now.strftime("%Y-%m-%d")
            if REMIND["on"] and now.hour >= 11 and RSTATE.get("remind") != key:
                sent = 0
                cutoff = _day_of(time.time() - 7 * 86400)
                for uid, rec in list(USERS.items()):
                    if sent >= 40:
                        break
                    seen = rec.get("seen")
                    last = REMIND["sent"].get(uid, 0)
                    if seen and seen < cutoff and time.time() - last > 14 * 86400:
                        try:
                            await APP.bot.send_message(int(uid), "👋 Sizni sog'indik! Bugun 5 daqiqa o'rganing: kartochka yoki duel bilan so'z yodlang.")
                            REMIND["sent"][uid] = time.time(); sent += 1
                        except Exception:
                            pass
                for uid, e in list(ent.items()):
                    left = e.get("exp", 0) - time.time()
                    if active(uid) and 0 < left < 3 * 86400 and REMIND["pro_sent"].get(uid) != e.get("exp"):
                        try:
                            await APP.bot.send_message(int(uid), f"⏳ Pro obunangiz {fmt_exp(e['exp'])} da tugaydi. Davom etish uchun Wordzy ilovasini oching.")
                            REMIND["pro_sent"][uid] = e.get("exp")
                        except Exception:
                            pass
                jsave(REMIND_FILE, REMIND)
                RSTATE["remind"] = key
                jsave(RSTATE_FILE, RSTATE)
        except Exception:
            log.exception("REMINDERS failed")
        await asyncio.sleep(900)


# ---------------- Admin panel (tugmalar orqali boshqarish) ----------------
ADMIN_PENDING = {}   # admin uid -> {"a": amal, "uid": ...}
RF_TOKENS = {}       # qisqa token -> charge_id (callback_data 64 baytdan oshmasin)
LIST_Q = {"0": ""}   # qidiruv so'rovi token -> matn ("0" = filtrsiz)


class _Ctx:
    def __init__(self, args, bot):
        self.args = args
        self.bot = bot


def _back_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")]])


class _MsgWrap:
    """Natijani panel xabarining o'zida ko'rsatadi (birinchi javob), qolganlari oddiy xabar bo'ladi."""
    def __init__(self, m, edit=None):
        self.m = m
        self._edit = edit
        self._used = False

    async def reply_text(self, text, reply_markup=None, **kw):
        markup = reply_markup or _back_kb()
        if self._edit is not None and not self._used:
            self._used = True
            try:
                return await self._edit.edit_text(text, reply_markup=markup, **kw)
            except Exception:
                pass
        return await self.m.reply_text(text, reply_markup=markup, **kw)


ADMIN_TRAIL = {}  # admin uid -> [(chat_id, message_id)]: panel natijasi sifatida yuborilgan xabarlar


class _Rec:
    """Yuborilgan xabarlar ID sini yig'adi, shunda keyingi tugma bosilganda ularni o'chirish mumkin."""
    def __init__(self, m, trail):
        self.m = m
        self.trail = trail

    async def reply_text(self, text, **kw):
        sent = await self.m.reply_text(text, **kw)
        try:
            self.trail.append((sent.chat_id, sent.message_id))
        except Exception:
            pass
        return sent

    def __getattr__(self, name):
        return getattr(self.m, name)


class _QProxy:
    def __init__(self, q, trail):
        self._q = q
        self.from_user = q.from_user
        self.data = q.data
        self.message = _Rec(q.message, trail)

    async def answer(self, *a, **k):
        return await self._q.answer(*a, **k)

    async def edit_message_text(self, *a, **k):
        return await self._q.edit_message_text(*a, **k)


class _Shim:
    """Callback so'rovini oddiy buyruq kabi ko'rsatadi (mavjud funksiyalar qayta ishlatiladi)."""
    def __init__(self, q):
        self.effective_user = q.from_user
        self.message = _MsgWrap(q.message, edit=q.message)


def _panel_text():
    """Panel tepasidagi jonli raqamlar."""
    now = time.time()
    today = _tashkent_today()
    online = sum(1 for r in PROG.values() if r.get("last") and now - r["last"] < 90)
    new_today = sum(1 for r in USERS.values() if str(r.get("first_seen", "")).startswith(today))
    stars_today = sum(int(x.get("stars", 0)) for x in PAYLOG if _day_of(x["t"]) == today and not x.get("refund"))
    pro = sum(1 for k in ent if active(k))
    return ("🛠 <b>Admin panel</b>\n"
            f"👥 Foydalanuvchilar: {len(USERS)} · ⭐ Pro: {pro}\n"
            f"🟢 Hozir online: {online} · 🆕 Bugun yangi: {new_today}\n"
            f"💫 Bugungi Stars: {stars_today}\n\n"
            "Kerakli tugmani bosing:")


def _sup_back_kb(uid=None):
    rows = []
    if uid:
        rows.append([InlineKeyboardButton("✍️ Javob yozish", callback_data=f"adm:supr:{uid}")])
        rows.append([InlineKeyboardButton("🔄 Yangilash", callback_data=f"adm:supc:{uid}")])
    rows.append([InlineKeyboardButton("💬 Yordam ro'yxati", callback_data="adm:sup")])
    rows.append([InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")])
    return InlineKeyboardMarkup(rows)


def _sup_list():
    convs = [(msgs[-1]["t"], uid) for uid, msgs in SUPPORT.items() if msgs]
    convs.sort(reverse=True)
    if not convs:
        return "💬 Yordam xabarlari yo'q.", _sup_back_kb()
    rows, lines = [], ["💬 Yordam suhbatlari (eng yangisi birinchi):"]
    for t, uid in convs[:15]:
        n = UNREAD.get(uid, 0)
        name = _name_of(uid) or uid
        last = SUPPORT[uid][-1]["text"][:40]
        lines.append(f"{'🔴 ' if n else ''}{name}{' · ' + str(n) + ' yangi' if n else ''}: {last}")
        rows.append([InlineKeyboardButton(f"{'🔴 ' if n else ''}{name[:22]}{' (' + str(n) + ')' if n else ''}", callback_data=f"adm:supc:{uid}")])
    rows.append([InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _sup_conv(uid):
    uid = str(uid)
    msgs = SUPPORT.get(uid, [])[-10:]
    name = _name_of(uid) or "—"
    lines = [f"💬 {name} (ID {uid})", "—"]
    if not msgs:
        lines.append("Hali xabar yo'q.")
    for m in msgs:
        who = "👤 " + name if m["from"] == "user" else "🛠 Siz"
        lines.append(f"{who} · {time.strftime('%d.%m %H:%M', time.localtime(m['t']))}\n{m['text']}")
    return "\n".join(lines)


async def _edit_or_reply(q, text, kb):
    try:
        await q.edit_message_text(text, reply_markup=kb)
    except Exception:
        await q.message.reply_text(text, reply_markup=kb)


def _expiring_list(days=3):
    now = time.time()
    rows = [(e.get("exp", 0), k) for k, e in ent.items() if not is_owner(k) and now < e.get("exp", 0) <= now + days * 86400]
    return sorted(rows)


def _expiring_text(days=3):
    rows = _expiring_list(days)
    if not rows:
        return f"⏳ {days} kun ichida Pro muddati tugaydigan foydalanuvchi yo'q.", _back_kb()
    lines = [f"⏳ Pro muddati {days} kun ichida tugaydi: {len(rows)} ta"]
    lines += [f"• {_uname(k)} — {fmt_exp(exp)}" for exp, k in rows[:30]]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 Hammasiga eslatma yuborish", callback_data="adm:expsend")],
        [InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")],
    ])
    return "\n".join(lines), kb


def _inactive_list(days):
    cut = time.time() - days * 86400
    rows = []
    for uid, r in USERS.items():
        last = (PROG.get(uid) or {}).get("last") or r.get("first_ts") or 0
        if last and last < cut:
            rows.append((last, uid))
    return sorted(rows)


def _inactive_text(days):
    rows = _inactive_list(days)
    if not rows:
        return f"😴 {days} kundan beri kirmagan foydalanuvchi yo'q.", _back_kb()
    lines = [f"😴 {days} kundan beri kirmagan: {len(rows)} ta (eng eskisi birinchi)"]
    for last, uid in rows[:30]:
        lines.append(f"• {_uname(uid)} — {time.strftime('%d.%m.%Y', time.localtime(last))}")
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 Hammasiga eslatma yuborish", callback_data=f"adm:inactsend:{days}")],
        [InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")],
    ])
    return "\n".join(lines), kb


async def signup_digest_loop():
    """Har kuni 21:00 (Toshkent) da o'sha kuni ro'yxatdan o'tganlar jamlamasi."""
    while True:
        await asyncio.sleep(1800)
        try:
            now = datetime.now(timezone(timedelta(hours=5)))
            today = _tashkent_today()
            if now.hour < 21 or RSTATE.get("digest") == today:
                continue
            RSTATE["digest"] = today
            jsave(RSTATE_FILE, RSTATE)
            names = [(uid, r) for uid, r in USERS.items() if str(r.get("first_seen", "")).startswith(today)]
            if names:
                lines = [f"🆕 Bugun yangi foydalanuvchilar: {len(names)} ta"]
                for uid, r in names[:40]:
                    un = f" @{r['username']}" if r.get("username") else ""
                    lines.append(f"• {r.get('name') or '—'}{un} (ID {uid})")
                await APP.bot.send_message(ADMIN_ID, "\n".join(lines))
        except Exception:
            log.exception("signup digest failed")


def _panel_kb():
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("📟 Dashboard", callback_data="adm:dash"), b("📈 Haftalik", callback_data="adm:week")],
        [b("🏅 Reyting", callback_data="adm:rat"), b("👥 Takliflar", callback_data="adm:ref")],
        [b("👥 Foydalanuvchilar", callback_data="adm:users"), b("🟢 Online", callback_data="adm:onl")],
        [b("👀 Faollik (oxirgi)", callback_data="adm:faol")],
        [b("🎥 Xonalar", callback_data="adm:rooms")],
        [b("💫 To'lovlar / qaytarish", callback_data="adm:pays")],
        [b("❌ Xato so'zlar", callback_data="adm:miss"), b("🚩 Shubhali", callback_data="adm:sus")],
        [b("📰 Gazeta", callback_data="adm:gaz"), b("📜 Jurnal", callback_data="adm:jur")],
        [b("💾 Zaxira", callback_data="adm:bak"), b(("🛠 Texnik rejim: YOQIQ ✅" if MAINT.get("on") else "🛠 Texnik rejim: O‘CHIQ"), callback_data="adm:mnt")],
        [b("🚫 Ban", callback_data="adm:ask:ban"), b("✅ Blokni ochish", callback_data="adm:ask:unban")],
        [b("👤 Foydalanuvchi profili", callback_data="adm:ask:user")],
        [b("➕ Pro berish", callback_data="adm:ask:grant"), b("➖ Pro bekor qilish", callback_data="adm:ask:revoke")],
        [b("🎁 Taklif aksiyasi", callback_data="adm:promo"), b(("🔔 Eslatmalar: YOQIQ ✅" if REMIND.get("on") else "🔔 Eslatmalar: O‘CHIQ"), callback_data="adm:rem")],
        [b("⏳ Pro tugayotgan", callback_data="adm:exp"), b("😴 Nofaol (7 kun)", callback_data="adm:inact:7")],
        [b((f"💬 Yordam ({sum(UNREAD.values())} yangi)" if sum(UNREAD.values()) else "💬 Yordam"), callback_data="adm:sup")],
    ], )


async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    ADMIN_PENDING.pop(str(update.effective_user.id), None)
    await update.message.reply_text(_panel_text(), reply_markup=_panel_kb(), parse_mode="HTML")


def _user_rows(query=""):
    q = (query or "").lower().lstrip("@")
    items = []
    for uid, r in USERS.items():
        if q and not (q in uid or q in str(r.get("username", "")).lower() or q in str(r.get("name", "")).lower()):
            continue
        items.append((uid, r))
    items.sort(key=lambda kv: kv[1].get("first_seen", ""), reverse=True)
    return items


def _users_view(query, page):
    items = _user_rows(query)
    per = 10
    pages = max(1, -(-len(items) // per))
    page = max(0, min(page, pages - 1))
    tok = str(abs(hash(query)) % 10**8) if query else "0"
    LIST_Q[tok] = query
    text = f"👥 Foydalanuvchilar: {len(items)} ta" + (f" (qidiruv: {query})" if query else "") + f" · {page + 1}/{pages}"
    kb = []
    for uid, r in items[page * per:(page + 1) * per]:
        label = (("@" + r["username"]) if r.get("username") else (r.get("name") or "(nomsiz)"))
        kb.append([InlineKeyboardButton(f"{label} · {uid}", callback_data=f"adm:u:{uid}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"adm:pg:{tok}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"adm:pg:{tok}:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton("🔎 Qidirish", callback_data="adm:ask:search"),
               InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")])
    return text, InlineKeyboardMarkup(kb)


async def admin_pays_panel(update, context):
    """Oxirgi 5 ta to'lov: har biri uchun qaytarish tugmasi."""
    if not is_admin(update.effective_user.id):
        return
    recent = [x for x in PAYLOG if not x.get("refund") and x.get("charge") not in REFUNDS][-5:]
    if not recent:
        await update.message.reply_text("Qaytarish uchun to'lov yo'q.", reply_markup=_back_kb())
        return
    kb = []
    lines = ["💫 Oxirgi to'lovlar. Qaytarish uchun tugmani bosing:"]
    for x in reversed(recent):
        tok = str(len(RF_TOKENS) + 1)
        RF_TOKENS[tok] = x["charge"]
        lines.append(f"• {time.strftime('%d.%m %H:%M', time.localtime(x['t']))} · {_uname(x['uid'])} · {x['plan']} · {x.get('stars', 0)}⭐")
        kb.append([InlineKeyboardButton(f"↩️ {_uname(x['uid'])} — {x.get('stars', 0)}⭐", callback_data=f"adm:rf:{tok}")])
    kb.append([InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(kb))


async def admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Ruxsat yo'q", show_alert=True)
        return
    await q.answer()
    uid = str(q.from_user.id)
    # Oldingi natija xabarlarini o'chiramiz: admin chati toza turadi
    trail = ADMIN_TRAIL.setdefault(uid, [])
    for cid, mid in trail[:]:
        try:
            await context.bot.delete_message(chat_id=cid, message_id=mid)
        except Exception:
            pass
    trail.clear()
    q = _QProxy(q, trail)
    parts = q.data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""
    sh = _Shim(q)
    cx = _Ctx([], context.bot)
    reports = {"dash": admin_dashboard, "week": admin_weekly, "rat": admin_rating, "ref": admin_referrals,
               "rooms": admin_rooms, "miss": admin_misses, "sus": admin_suspicious, "gaz": admin_gazette_now,
               "onl": online_list, "faol": admin_activity}
    if act in reports:
        await reports[act](sh, cx)
    elif act == "panel":
        try:
            await q.edit_message_text(_panel_text(), reply_markup=_panel_kb(), parse_mode="HTML")
        except Exception:
            await q.message.reply_text(_panel_text(), reply_markup=_panel_kb(), parse_mode="HTML")
    elif act == "sup":
        t, kb = _sup_list()
        await _edit_or_reply(q, t, kb)
    elif act == "supc":
        _support_read(arg)
        await _edit_or_reply(q, _sup_conv(arg), _sup_back_kb(arg))
    elif act == "supr":
        ADMIN_PENDING[uid] = {"a": "supreply", "uid": arg}
        await q.message.reply_text(f"✍️ {_name_of(arg) or arg} ga javobingizni yozing (bekor qilish: /admin).", reply_markup=_sup_back_kb(arg))
    elif act == "exp":
        t, kb = _expiring_text(3)
        await q.message.reply_text(t, reply_markup=kb)
    elif act == "expsend":
        rows = [(exp, k) for exp, k in _expiring_list(3) if REMIND["pro_sent"].get(k) != exp]
        await _send_many(context.bot, [k for _, k in rows], "⏳ Pro obunangiz tez orada tugaydi. Davom etish uchun Wordzy ilovasini oching.", ADMIN_ID, "Pro muddat eslatmasi")
        for exp, k in rows:
            REMIND["pro_sent"][k] = exp
        jsave(REMIND_FILE, REMIND)
    elif act == "inact":
        t, kb = _inactive_text(int(arg or 7))
        await q.message.reply_text(t, reply_markup=kb)
    elif act == "inactsend":
        days = int(arg or 7)
        targets = [u for _, u in _inactive_list(days)][:300]
        await _send_many(context.bot, targets, "👋 Sizni sog'indik! Wordzy'da yangi so'zlar va o'yinlar sizni kutmoqda.", ADMIN_ID, f"{days} kun nofaol eslatma")
    elif act == "pays":
        await admin_pays_panel(sh, cx)
    elif act == "jur":
        await admin_journal(sh, cx)
    elif act == "bak":
        await send_backup(context.bot, q.from_user.id)
    elif act == "mnt":
        cx.args = ["off" if MAINT.get("on") else "on"]
        await admin_maint(sh, cx)
    elif act == "users":
        t, kb = _users_view("", 0)
        await q.message.reply_text(t, reply_markup=kb)
    elif act == "pg":
        t, kb = _users_view(LIST_Q.get(parts[2], ""), int(parts[3]))
        await q.message.reply_text(t, reply_markup=kb)
    elif act == "u":
        cx.args = [arg]
        await admin_user(sh, cx)
        await q.message.reply_text("Amal:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Pro berish", callback_data=f"adm:pick:{arg}")],
            [InlineKeyboardButton("➖ Pro bekor qilish", callback_data=f"adm:rvk:{arg}")],
            [InlineKeyboardButton("⬅️ Ro'yxat", callback_data="adm:users"), InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")],
        ]))
    elif act == "pick":
        ADMIN_PENDING[uid] = {"a": "grant", "uid": arg}
        await q.message.reply_text("Tarifni tanlang:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Haftalik · 7 kun", callback_data="adm:gp:weekly")],
            [InlineKeyboardButton("Oylik · 30 kun", callback_data="adm:gp:monthly")],
            [InlineKeyboardButton("Yillik · 365 kun", callback_data="adm:gp:yearly")],
        ]))
    elif act == "rvk":
        cx.args = [arg]
        await admin_revoke(sh, cx)
    elif act == "ask":
        ADMIN_PENDING[uid] = {"a": arg}
        prompts = {"ban": "🚫 Bloklanadigan foydalanuvchi ID sini yozing:",
                   "unban": "✅ Blokdan chiqariladigan foydalanuvchi ID sini yozing:",
                   "search": "🔎 Ism, @username yoki ID ning bir qismini yozing:",
                   "user": "👤 Foydalanuvchi ID sini yozing:",
                   "grant": "➕ Pro beriladigan foydalanuvchi ID sini yozing:",
                   "revoke": "➖ Pro bekor qilinadigan foydalanuvchi ID sini yozing:"}
        await q.message.reply_text(prompts.get(arg, "Yozing:") + "\n(bekor qilish: /admin)", reply_markup=_back_kb())
    elif act == "gp":
        st = ADMIN_PENDING.pop(uid, None)
        if not st or "uid" not in st or arg not in PLANS:
            await q.message.reply_text("Avval ➕ Pro berish tugmasini bosib ID yozing.", reply_markup=_back_kb())
            return
        cx.args = [st["uid"], arg]
        await grant(sh, cx)
    elif act == "promo":
        await q.message.reply_text("🎁 Taklif bonusini necha barobar va necha soatga oshiramiz?", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("x2 · 24 soat", callback_data="adm:pset:2:24"), InlineKeyboardButton("x2 · 72 soat", callback_data="adm:pset:2:72")],
            [InlineKeyboardButton("x3 · 24 soat", callback_data="adm:pset:3:24"), InlineKeyboardButton("x3 · 48 soat", callback_data="adm:pset:3:48")],
            [InlineKeyboardButton("⏹ Aksiyani o'chirish", callback_data="adm:pset:off:0")],
            [InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")],
        ]))
    elif act == "pset":
        cx.args = ["off"] if parts[2] == "off" else [parts[2], parts[3]]
        await admin_promo(sh, cx)
    elif act == "rem":
        REMIND["on"] = not REMIND["on"]
        jsave(REMIND_FILE, REMIND)
        await q.message.reply_text("🔔 Eslatmalar " + ("yoqildi" if REMIND["on"] else "o'chirildi") + ".", reply_markup=_back_kb())
    elif act == "rf":
        cid = RF_TOKENS.get(arg)
        if not cid:
            await q.message.reply_text("Bu tugma eskirgan. /admin dan qayta oching.")
            return
        await q.message.reply_text("⚠️ Qaytarilsinmi? Pro ham o'chadi.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Ha, qaytarish", callback_data=f"adm:rfy:{arg}")],
            [InlineKeyboardButton("✖️ Yo'q", callback_data="adm:panel")]]))
    elif act == "rfy":
        cid = RF_TOKENS.get(arg)
        if not cid:
            await q.message.reply_text("Bu tugma eskirgan. /admin dan qayta oching.")
            return
        cx.args = [cid]
        await admin_refund(sh, cx)
    else:
        await q.message.reply_text("Noma'lum tugma.", reply_markup=_back_kb())


async def admin_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Panel orqali so'ralgan ma'lumot (ID yoki charge_id). Boshqa xabarlar broadcast sifatida o'tadi."""
    uid = str(update.effective_user.id)
    st = ADMIN_PENDING.get(uid)
    if not st:
        return
    text = (update.message.text or "").strip()
    a = st["a"]
    if a == "supreply":
        ADMIN_PENDING.pop(uid, None)
        target = st["uid"]
        try:
            await context.bot.send_message(int(target), "💬 Admin javobi:\n" + text)
            _support_add(target, "admin", text)
            await update.message.reply_text("✅ Yuborildi.", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💬 Suhbatga qaytish", callback_data=f"adm:supc:{target}")],
                [InlineKeyboardButton("⬅️ Panel", callback_data="adm:panel")]]))
        except Exception as e:
            await update.message.reply_text(f"Yuborilmadi: {e}")
        raise ApplicationHandlerStop
    if a in ("ban", "unban"):
        ADMIN_PENDING.pop(uid, None)
        cx = _Ctx([text], context.bot)
        sh = _Shim(type("Q", (), {"from_user": update.effective_user, "message": update.message})())
        await (admin_ban if a == "ban" else admin_unban)(sh, cx)
        raise ApplicationHandlerStop
    if a == "search":
        ADMIN_PENDING.pop(uid, None)
        t, kb = _users_view(text, 0)
        await update.message.reply_text(t, reply_markup=kb)
        raise ApplicationHandlerStop
    if a == "grant":
        if not text.isdigit():
            await update.message.reply_text("ID faqat raqamlardan iborat bo'lishi kerak. Qaytadan yozing (bekor: /admin).")
            raise ApplicationHandlerStop
        st["uid"] = text
        await update.message.reply_text(f"ID: {text}. Tarifni tanlang:", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Haftalik · 7 kun", callback_data="adm:gp:weekly")],
            [InlineKeyboardButton("Oylik · 30 kun", callback_data="adm:gp:monthly")],
            [InlineKeyboardButton("Yillik · 365 kun", callback_data="adm:gp:yearly")],
        ]))
        raise ApplicationHandlerStop
    ADMIN_PENDING.pop(uid, None)
    cx = _Ctx([text], context.bot)
    sh = _Shim(type("Q", (), {"from_user": update.effective_user, "message": update.message})())
    if a == "user":
        await admin_user(sh, cx)
    elif a == "revoke":
        await admin_revoke(sh, cx)
    raise ApplicationHandlerStop


# ---------------- Zaxira, xato xabarlari, ban, texnik rejim, xabarlar, fikr, jurnal ----------------
async def send_backup(bot, chat_id):
    import io, zipfile
    buf = io.BytesIO()
    names = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fn in sorted(os.listdir(DATA_DIR)):
            if fn.endswith(".json"):
                z.write(os.path.join(DATA_DIR, fn), arcname=fn)
                names.append(fn)
    buf.seek(0)
    buf.name = f"wordzy_zaxira_{time.strftime('%Y%m%d_%H%M')}.zip"
    await bot.send_document(chat_id, document=buf, caption=f"💾 Zaxira: {len(names)} ta fayl")


async def admin_backup(update, context):
    if not is_admin(update.effective_user.id):
        return
    await send_backup(context.bot, update.effective_user.id)


class _ErrAlert(logging.Handler):
    """Xatolarni adminga yuboradi. Telegram bilan vaqtinchalik tarmoq uzilishlari spam qilmasin deb o'tkazib yuboriladi."""
    def emit(self, record):
        if record.levelno < logging.ERROR or len(ERRQ) >= 100:
            return
        exc = record.exc_info[1] if record.exc_info and record.exc_info[1] else None
        if exc is not None and isinstance(exc, (NetworkError, TimedOut)):
            return   # vaqtinchalik tarmoq uzilishi: faqat log faylida qoladi
        if exc is not None:
            detail = f"{type(exc).__name__}: {str(exc)[:200]}"
        else:
            detail = record.getMessage()[:200]
        ERRQ.append(f"{record.name} — {detail}")


async def on_error(update, context):
    """Ushlanmagan handler xatolari: to'liq iz log'ga yoziladi va adminga xabar boradi."""
    err = context.error
    kind = type(update).__name__ if update is not None else "-"
    if isinstance(err, (NetworkError, TimedOut)):
        log.warning("NETWORK (%s): %s", kind, err)
        return
    log.error("HANDLER ERROR (%s): %s: %s", kind, type(err).__name__, err, exc_info=err)


async def error_flush_loop():
    """Xatolarni har 60 soniyada bir xabarga jamlab adminga yuboradi (spam bo'lmasin)."""
    while True:
        await asyncio.sleep(600)
        if ERRQ:
            from collections import Counter
            total = len(ERRQ)
            counts = Counter(ERRQ[:200])
            ERRQ.clear()
            lines = [f"• {x}" + (f" (×{n})" if n > 1 else "") for x, n in counts.most_common(15)]
            try:
                await APP.bot.send_message(ADMIN_ID, f"🚨 So'nggi 10 daqiqada xatolar: {total} ta\n" + "\n".join(lines))
            except Exception:
                pass


async def admin_ban(update, context):
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0])
    except Exception:
        await update.message.reply_text("Foydalanish: /ban <user_id>")
        return
    BANNED.add(uid); jsave(BAN_FILE, sorted(BANNED)); alog(update.effective_user.id, f"ban {uid}")
    await update.message.reply_text(f"🚫 Bloklandi: {_uname(uid)} ({uid}). Duel va jonli darsga kira olmaydi.")


async def admin_unban(update, context):
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0])
    except Exception:
        await update.message.reply_text("Foydalanish: /unban <user_id>")
        return
    BANNED.discard(uid); jsave(BAN_FILE, sorted(BANNED)); alog(update.effective_user.id, f"unban {uid}")
    await update.message.reply_text(f"✅ Blok olib tashlandi: {uid}")


async def admin_maint(update, context):
    if not is_admin(update.effective_user.id):
        return
    args = context.args or []
    if not args or args[0] not in ("on", "off"):
        st = "yoqilgan" if MAINT.get("on") else "o‘chiq"
        await update.message.reply_text(f"Texnik rejim: {st}. Foydalanish: /texnik on [matn] | /texnik off")
        return
    if args[0] == "on":
        MAINT.update({"on": True, "msg": " ".join(args[1:]) or MAINT.get("msg") or ""})
        alog(update.effective_user.id, "texnik on")
        await update.message.reply_text("🛠 Texnik rejim yoqildi: duel va jonli dars vaqtincha yopiq.")
    else:
        MAINT.update({"on": False})
        alog(update.effective_user.id, "texnik off")
        await update.message.reply_text("✅ Texnik rejim o'chirildi.")
    jsave(MAINT_FILE, MAINT)


async def _send_many(bot, targets, text, admin_chat, label):
    ok = fail = 0
    for uid in targets:
        try:
            await bot.send_message(int(uid), text)
            ok += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)   # Telegram limitiga rioya qilish
    await bot.send_message(admin_chat, f"📨 {label}: yuborildi {ok}, yetmadi {fail} (bloklagan yoki boshqa xato).")


async def admin_msg_one(update, context):
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0]); text = " ".join(context.args[1:]).strip()
        assert text
    except Exception:
        await update.message.reply_text("Foydalanish: /xabar <user_id> <matn>")
        return
    try:
        await context.bot.send_message(int(uid), "📩 Admin xabari:\n" + text)
        alog(update.effective_user.id, f"xabar {uid}")
        await update.message.reply_text(f"✅ Yuborildi: {_uname(uid)}")
    except Exception as e:
        await update.message.reply_text(f"Yuborilmadi: {e}")


async def admin_msg_all(update, context):
    if not is_admin(update.effective_user.id):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await update.message.reply_text("Foydalanish: /hammaga <matn>")
        return
    alog(update.effective_user.id, "hammaga xabar")
    await update.message.reply_text(f"⏳ {len(USERS)} ta foydalanuvchiga yuborish boshlandi.")
    asyncio.create_task(_send_many(context.bot, list(USERS.keys()), "📣 " + text, update.effective_user.id, "Hammaga"))


async def admin_msg_pro(update, context):
    if not is_admin(update.effective_user.id):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await update.message.reply_text("Foydalanish: /hammaga_pro <matn>")
        return
    targets = [uid for uid in ent if active(uid)]
    alog(update.effective_user.id, "pro xabar")
    await update.message.reply_text(f"⏳ {len(targets)} ta Pro obunachiga yuborish boshlandi.")
    asyncio.create_task(_send_many(context.bot, targets, "⭐ " + text, update.effective_user.id, "Pro obunachilarga"))


SUPPORT_USERNAME = (os.environ.get("SUPPORT_USERNAME") or "").lstrip("@")


async def yordam(update, context):
    """Foydalanuvchi uchun yordam: savol yoki muammo bo'lsa kimga yozish."""
    lines = ["💬 <b>Yordam</b>", "", "Savol, taklif yoki muammo bo'lsa, shu yerga yozing:",
             "/fikr sizning xabaringiz", "Xabaringiz adminga yetkaziladi."]
    if SUPPORT_USERNAME:
        lines += ["", f"Shuningdek, to'g'ridan-to'g'ri: @{SUPPORT_USERNAME}"]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def feedback(update, context):
    """Har qanday foydalanuvchi: /fikr <matn> — xabar adminga boradi."""
    text = " ".join(context.args or []).strip()
    eu = update.effective_user
    if not text:
        await update.message.reply_text("Fikringizni shu tarzda yozing: /fikr sizning xabaringiz")
        return
    await context.bot.send_message(ADMIN_ID, f"💬 Fikr — {eu.first_name or ''} (@{eu.username or '-'}, {eu.id}):\n{text}\n\nJavob: /javob {eu.id} <matn>")
    await update.message.reply_text("Rahmat! Fikringiz adminga yuborildi.")


async def admin_reply(update, context):
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0]); text = " ".join(context.args[1:]).strip()
        assert text
    except Exception:
        await update.message.reply_text("Foydalanish: /javob <user_id> <matn>")
        return
    try:
        await context.bot.send_message(int(uid), "💬 Admin javobi:\n" + text)
        _support_add(uid, "admin", text)
        await update.message.reply_text("✅ Javob yuborildi.")
    except Exception as e:
        await update.message.reply_text(f"Yuborilmadi: {e}")


async def admin_journal(update, context):
    if not is_admin(update.effective_user.id):
        return
    if not ALOG:
        await update.message.reply_text("Jurnal bo'sh.")
        return
    lines = ["📜 So'nggi amallar"]
    for x in reversed(ALOG[-20:]):
        lines.append(f"{time.strftime('%d.%m %H:%M', time.localtime(x['t']))} · {x['who']} · {x['what']}")
    await update.message.reply_text("\n".join(lines))


# ---------------- Foydalanuvchi faolligi (admin uchun) ----------------
async def api_progress(request):
    """Ilova mashq va o'yin progressining qisqa xulosasini saqlaydi (to'liq matn emas)."""
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return cors(web.json_response({"error": "auth"}, status=401))
    summ = body.get("sum")
    if not isinstance(summ, dict) or len(json.dumps(summ)) > 60000:
        return cors(web.json_response({"error": "bad_input"}, status=400))
    uid = str(u["id"])
    rec = PROG.setdefault(uid, {})
    rec["sum"] = summ
    rec["t"] = time.time()
    rec["last"] = time.time()
    return cors(web.json_response({"ok": True}))


async def prog_flush_loop():
    """Faollik ma'lumotini har 5 daqiqada diskka yozadi (har bir so'rovda yozmaslik uchun)."""
    while True:
        await asyncio.sleep(300)
        try:
            jsave(PROG_FILE, PROG)
        except Exception:
            log.exception("PROG flush failed")


EX_NAMES = {"L": "🎧 Listening", "R": "📖 Reading", "W": "✍️ Writing"}
CEFR = ["A1", "A2", "B1", "B2", "C1", "C2"]
# Mini o'yinlar rekordi: kod -> (nom, formatlovchi)
GAME_REC = {
    "pen": ("⚽ Penalti", lambda v: f"{v} ta to'g'ri (10 dan)"),
    "spr": ("⚡ Sprint", lambda v: f"{v} ochko"),
    "mat": ("🧩 Juftlik", lambda v: f"{v} soniya"),
    "race": ("🏎️ Poyga", lambda v: f"{v}-o'rin"),
    "bask": ("🏀 Basketbol", lambda v: f"{v} ochko"),
}


def _progress_lines(sm):
    """Ilova sinxronizatsiyasidan: imtihon mashqlari, o'yin rekordlari va so'zlar soni."""
    out = []
    ex = (sm.get("ex_res_v1") or {}).get("val") or {}
    out.append("   📝 Imtihon mashqlari:")
    for k in ("L", "R", "W"):
        r = ex.get(k)
        parts = [v for v in r.values() if isinstance(v, dict)] if isinstance(r, dict) else []
        if not parts:
            out.append(f"      • {EX_NAMES[k]}: bajarilmagan")
            continue
        lv = max((v.get("lv", -1) for v in parts if isinstance(v.get("lv"), int)), default=-1)
        pc = [v["p"] for v in parts if isinstance(v.get("p"), (int, float))]
        lvl = CEFR[lv] if 0 <= lv < len(CEFR) else "—"
        out.append(f"      • {EX_NAMES[k]}: {len(parts)} qism · eng yaxshi daraja {lvl}" + (f" · eng yuqori {max(pc)}%" if pc else ""))
    lb = (sm.get("lb") or {}).get("val") or {}
    out.append("   🎮 O'yin rekordlari:")
    for code, (title, fmt) in GAME_REC.items():
        v = lb.get(code)
        out.append(f"      • {title}: " + (fmt(v) if v not in (None, 0, "") else "o'ynalmagan"))
    if sm.get("lk", {}).get("n") is not None:
        out.append(f"   📚 Bilgan so'zlar: {sm['lk']['n']} ta")
    if sm.get("ldaily", {}).get("n") is not None:
        out.append(f"   🗓 Kunlik chellenj: {sm['ldaily']['n']} kun")
    return out


def _activity_lines(uid):
    rec = PROG.get(str(uid), {})
    lines = []
    last = rec.get("last")
    if last:
        ago = time.time() - last
        status = "hozir online" if ago < 90 else "oxirgi marta"
        lines.append(f"🕒 {status}: {time.strftime('%d.%m.%Y %H:%M:%S', time.localtime(last))}")
    else:
        lines.append("🕒 Faollik hali yozilmagan")
    games = [d for d in DUELLOG if str(uid) in d.get("uids", [])]
    wins = 0
    for d in games:
        idx = d["uids"].index(str(uid))
        if d["names"][idx] in d.get("winners", []):
            wins += 1
    lines.append(f"⚔️ Duellar: {len(games)} ta, g'alaba: {wins}")
    for d in games[-5:][::-1]:
        lines.append(f"   • {time.strftime('%d.%m %H:%M', time.localtime(d['t']))} · {d['game']} · {' vs '.join(d['names'])}")
    sm = rec.get("sum") or {}
    if sm:
        lines.append("📚 Ilova progressi (oxirgi sinxronizatsiya " + time.strftime('%d.%m %H:%M', time.localtime(rec.get('t', 0))) + "):")
        lines.extend(_progress_lines(sm))
    else:
        lines.append("📚 Ilova progressi hali kelmagan (foydalanuvchi ilovani ochishi kerak)")
    return lines


def _name_of(uid):
    rec = USERS.get(str(uid), {})
    return rec.get("name") or ""


async def admin_activity(update, context):
    """Admin: /faol — eng oxirgi onlayn bo'lganlar, aniq vaqt bilan."""
    if not is_admin(update.effective_user.id):
        return
    rows = sorted(((r.get("last", 0), uid) for uid, r in PROG.items() if r.get("last")), reverse=True)[:20]
    if not rows:
        await update.message.reply_text("Hali faollik yozilmagan.")
        return
    lines = ["🟢 Oxirgi faollik (eng yangilari)"]
    for ts, uid in rows:
        ago = time.time() - ts
        mark = "🟢" if ago < 90 else "⚪"
        lines.append(f"{mark} {time.strftime('%d.%m %H:%M:%S', time.localtime(ts))} · {_uname(uid)} ({uid})")
    await update.message.reply_text("\n".join(lines))


async def admin_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /prooff <user_id> — Pro obunani bekor qilish."""
    if not is_admin(update.effective_user.id):
        return
    try:
        uid = str(context.args[0])
    except Exception:
        await update.message.reply_text("Foydalanish: /prooff <user_id>")
        return
    ent.pop(uid, None)
    save_ent()
    alog(update.effective_user.id, f"Pro bekor {uid}")
    log.info("REVOKE uid=%s", uid)
    await update.message.reply_text(f"Pro bekor qilindi: {uid}")



async def grant(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /grant <user_id> <weekly|monthly|yearly> — qo'lda obuna berish."""
    if not is_admin(update.effective_user.id):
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
    alog(update.effective_user.id, f"Pro berildi {uid} {plan}")
    log.info("GRANT uid=%s plan=%s", uid, plan)
    await update.message.reply_text(f"Berildi: {uid} → {plan}")


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin: /check <user_id> — foydalanuvchi holatini ko'rish."""
    if not is_admin(update.effective_user.id):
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
    uid = str(u["id"])
    if not is_owner(uid) and request.query.get("verify") == "1":
        await reconcile(uid)  # to'lov bo'lsa-yu Pro ochilmagan bo'lsa, Telegram'dan tekshiradi
    e = active(uid)
    plan = e["plan"] if e else "free"
    title = "Owner VIP · muddatsiz" if is_owner(uid) else ((PLANS[plan]["title"] if plan in PLANS else "Taklif bonusi") if e else "")
    return cors(web.json_response({
        "plan": plan,
        "exp": e["exp"] if e else 0,
        "title": title,
        "owner": is_owner(uid),
    }))


async def api_admin_summary(request):
    u = verify_init(request.query.get("initData", ""))
    if not u or not is_admin(str(u["id"])):
        return cors(web.json_response({"error": "forbidden"}, status=403))
    return cors(web.json_response(_admin_summary()))


async def api_admin_grant(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u or not is_admin(str(u["id"])):
        return cors(web.json_response({"error": "forbidden"}, status=403))
    uid = str(body.get("uid", "")).strip()
    plan = body.get("plan")
    if not uid.isdigit() or plan not in PLANS:
        return cors(web.json_response({"error": "bad_input"}, status=400))
    base = max(int(time.time()), int(ent.get(uid, {}).get("exp", 0)))
    ent[uid] = {"plan": plan, "exp": base + PLANS[plan]["days"] * 86400}
    save_ent()
    return cors(web.json_response({"ok": True, "exp": ent[uid]["exp"]}))


async def api_admin_revoke(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u or not is_admin(str(u["id"])):
        return cors(web.json_response({"error": "forbidden"}, status=403))
    uid = str(body.get("uid", "")).strip()
    ent.pop(uid, None)
    save_ent()
    return cors(web.json_response({"ok": True}))


async def api_referral(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return cors(web.json_response({"error": "auth"}, status=401))
    uid = str(u["id"])
    username = os.environ.get("BOT_USERNAME") or (getattr(APP.bot, "username", None) if APP else None)
    if not username:
        return cors(web.json_response({"error": "bot_username"}, status=503))
    return cors(web.json_response({
        "link": f"https://t.me/{username}?start=ref_{uid}",
        "count": REFS["count"].get(uid, 0),
        "days": REFS["days"].get(uid, 0),
        "cap": REF_MAX_DAYS,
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
    if is_owner(u["id"]):
        return cors(web.json_response({"error": "owner_vip_already_active"}, status=403))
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
        # PTB 21.6 da subscription_period parametri yo'q: Bot API maydonini api_kwargs orqali yuboramiz
        kwargs["api_kwargs"] = {"subscription_period": SUB_PERIOD}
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


# ---------- Online duel ----------
WORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "words.json")
BANK = jload(WORDS_FILE, [])  # [[en, uz, level], ...]
DUEL_Q = 5          # savollar soni
Q_TIME = 12         # har savolga soniya
MATCH_LIMIT = 150   # butun o'yin uchun maksimal soniya
# o'yin kaliti: (ko'rinadigan nom, savollar soni, yo'nalish)
GAMES = {
    "en2uz": ("EN → UZ", 5, "en2uz"),
    "uz2en": ("UZ → EN", 5, "uz2en"),
    "pen": ("Penalti", 10, "en2uz"),
    "spr": ("Sprint", 25, "en2uz"),
    "race": ("Poyga", 15, "en2uz"),
    "bask": ("Basketbol", 12, "en2uz"),
    "mat": ("Juftliklar jangi", 8, "en2uz"),
    "daily": ("Kunlik chellenj", 10, "en2uz"),
    "tour": ("Turnir", 18, "uz2en"),
}
PRO_DUEL_GAMES = {"spr", "race", "bask", "tour"}
QUEUE = {}          # uid -> (ism, vaqt, o'yin turi)
MATCHES = {}        # mid -> o'yin
USER_MATCH = {}     # uid -> mid
INVITES = {}        # token -> taklif
USER_INVITE = {}    # qabul qiluvchining uid -> token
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


def _normal_answer(value):
    """Javob matnini taqqoslash uchun xavfsiz va bir xil ko'rinishga keltiradi."""
    import re
    import unicodedata
    value = unicodedata.normalize("NFKC", str(value or "")).casefold().strip()
    value = value.replace("’", "'").replace("‘", "'").replace("`", "'")
    value = re.sub(r"\s+", " ", value)
    return value.strip(" .,!?:;\"'")


def _is_correct_choice(body, question):
    """Eski indeksli klientni ham, matn yuboradigan klientni ham qo'llab-quvvatlaydi."""
    choice = body.get("choice")
    try:
        if not isinstance(choice, bool) and int(choice) == int(question["a"]):
            return True
    except (TypeError, ValueError):
        pass
    supplied = body.get("choiceText", body.get("answerText", body.get("answer")))
    if supplied is None and isinstance(choice, str) and not choice.strip().lstrip("+-").isdigit():
        supplied = choice
    if supplied is None:
        return False
    return _normal_answer(supplied) == _normal_answer(question.get("ans", ""))


def _player(uid, name):
    return {"uid": uid, "name": name, "score": 0, "lk": -1}  # lk: noto'g'ri javob bergan savol indeksi


def _new_match(a, b=None, game=None):
    # a: [(uid, name), ...] yoki (uid, name); game: o'yin kaliti
    if game is None:
        game = b
        players = a if isinstance(a, list) else [a]
    else:
        players = [a, b]
    _mid[0] += 1
    mid = str(_mid[0])
    now = time.time()
    _label, n, direction = GAMES[game]
    m = {"id": mid, "game": game, "status": "running", "start": now, "q": _questions(direction, n),
         "n": n, "limit": n * Q_TIME + 30, "cur": 0, "qstart": now, "last": None,
         "p": [_player(str(x[0]), x[1]) for x in players], "answers": {}, "progress": {str(x[0]): 0 for x in players},
         "seen": {str(x[0]): now for x in players}, "left": [], "forfeit": None, "finished": False, "winners": None, "rdelta": {}}
    MATCHES[mid] = m
    for x in players:
        USER_MATCH[str(x[0])] = mid
    return m


def _resolve(m, at, winner):
    i = m["cur"]
    if winner:
        for p in m["p"]:
            if p["uid"] == winner:
                p["score"] += 1
    m["last"] = {"i": i, "win": winner, "ans": m["q"][i]["ans"]}
    m["cur"] += 1
    m["qstart"] = at
    m["answers"] = {}
    if m["cur"] >= m["n"] or at - m["start"] > m["limit"]:
        m["status"] = "done"


def alog(who, what):
    ALOG.append({"t": int(time.time()), "who": str(who), "what": what})
    del ALOG[:-300]
    jsave(ALOG_FILE, ALOG)


def _rating_of(uid):
    return RATINGS.get(uid, {"r": RATING_START, "w": 0, "l": 0, "d": 0})


def _record_answer(m, uid, correct, now):
    """Noto'g'ri so'zlarni va juda tez to'g'ri javoblarni yig'adi (admin tahlili uchun)."""
    q = m["q"][m["cur"]]
    if not correct:
        MISS[q["ans"]] = MISS.get(q["ans"], 0) + 1
        jsave(MISS_FILE, MISS)
    rec = FAST.setdefault(uid, {"n": 0, "f": 0})
    rec["n"] += 1
    if correct and now - m["qstart"] < 0.4:
        rec["f"] += 1
    if rec["n"] % 5 == 0 or (correct and now - m["qstart"] < 0.4):
        jsave(FAST_FILE, FAST)


def _finish(m, now):
    """Duel tugaganda bir marta chaqiriladi: g'olibni aniqlaydi va reytingni yangilaydi."""
    if m.get("finished"):
        return
    m["finished"] = True
    m["status"] = "done"
    players = m["p"]
    n = len(players)
    if n >= 2 and m.get("forfeit"):
        # 1v1 da tark etgan yutqazadi; ko'p o'yinchili o'yinda tark etgan oxirgi o'rinda qoladi.
        place = {p["uid"]: (2 if p["uid"] == m["forfeit"] else 1) for p in players}
    elif n >= 2:
        top = max(p["score"] for p in players)
        place = {p["uid"]: (1 if p["score"] == top else 2) for p in players}
    else:
        place = {p["uid"]: 1 for p in players}
    for p in players:
        if p["uid"] in m["left"] and not m.get("forfeit") and n > 2:
            place[p["uid"]] = n
    top_place = min(place.values())
    m["winners"] = [uid for uid, pl in place.items() if pl == top_place]
    if n >= 2:
        before = {p["uid"]: _rating_of(p["uid"])["r"] for p in players}
        for p in players:
            uid = p["uid"]
            delta = 0.0
            for q in players:
                if q["uid"] == uid:
                    continue
                ri, rj = before[uid], before[q["uid"]]
                exp = 1 / (1 + 10 ** ((rj - ri) / 400))
                score = 1.0 if place[uid] < place[q["uid"]] else (0.5 if place[uid] == place[q["uid"]] else 0.0)
                delta += RATING_K * (score - exp) / (n - 1)
            delta = int(round(delta))
            rec = _rating_of(uid)
            rec = {"r": max(0, rec["r"] + delta), "w": rec["w"], "l": rec["l"], "d": rec["d"], "name": p["name"]}
            if place[uid] == top_place and len(m["winners"]) == 1:
                rec["w"] += 1
            elif place[uid] == top_place:
                rec["d"] += 1
            else:
                rec["l"] += 1
            RATINGS[uid] = rec
            m["rdelta"][uid] = delta
        jsave(RATING_FILE, RATINGS)
        DUELLOG.append({"t": int(now), "game": m["game"], "uids": [p["uid"] for p in players], "names": [p["name"] for p in players],
                        "winners": [p["name"] for p in players if p["uid"] in m["winners"]],
                        "forfeit": bool(m.get("forfeit")), "deltas": {p["name"]: m["rdelta"].get(p["uid"], 0) for p in players}})
        del DUELLOG[:-3000]
        jsave(DUELLOG_FILE, DUELLOG)


def _tick(m, now):
    if m["status"] == "done":
        _finish(m, now)
        return
    if m["status"] != "running":
        return
    # 1v1 da qarshi o'yinchi uzilgan bo'lsa, u tark etgan hisoblanadi.
    if len(m["p"]) == 2 and now - m["start"] > 5:
        for p in m["p"]:
            if now - m["seen"].get(p["uid"], m["start"]) > LEAVE_GRACE:
                m["forfeit"] = p["uid"]
                m["left"].append(p["uid"])
                m["status"] = "done"
                _finish(m, now)
                return
    if m["game"] in {"pen", "race", "bask", "spr", "mat", "daily", "tour"}:
        if now - m["qstart"] > Q_TIME:
            if m["game"] == "pen":
                # Penalti: har bir ishtirokchi mustaqil zarba beradi; to'g'ri javob gol.
                for p in m["p"]:
                    if p["uid"] not in m["answers"]:
                        m["answers"][p["uid"]] = False
                if all(p["uid"] in m["answers"] for p in m["p"]):
                    for p in m["p"]:
                        if m["answers"].get(p["uid"]): p["score"] += 1
                    _resolve(m, m["qstart"] + Q_TIME, None)
            else:
                # Savol vaqti tugaganda hamma qatnashchilar keyingi savolga o'tadi.
                _resolve(m, m["qstart"] + Q_TIME, None)
    if m["status"] == "running" and now - m["start"] > m["limit"]:
        m["status"] = "done"
    if m["status"] == "done":
        _finish(m, now)


def _gc(now):
    for uid in [u for u, (_, ts, _g) in QUEUE.items() if now - ts > 120]:
        del QUEUE[uid]
    for token in [k for k, v in INVITES.items() if v.get("expires", 0) < now or v.get("status") != "pending"]:
        inv = INVITES.pop(token, None)
        if inv and USER_INVITE.get(inv.get("to")) == token:
            USER_INVITE.pop(inv["to"], None)
    for mid in [k for k, m in MATCHES.items() if m["status"] == "done" and now - m["start"] > 900]:
        del MATCHES[mid]
    for uid, mid in list(USER_MATCH.items()):
        if mid not in MATCHES:
            USER_MATCH.pop(uid, None)


def _me_op(m, uid):
    me = next(p for p in m["p"] if p["uid"] == uid)
    op = next(p for p in m["p"] if p["uid"] != uid)
    return me, op


def _gate(uid):
    """Ban yoki texnik rejim bo'lsa javob qaytaradi, aks holda None."""
    if str(uid) in BANNED:
        return web.json_response({"error": "banned"}, status=403)
    if MAINT.get("on"):
        return web.json_response({"error": "maintenance", "msg": MAINT.get("msg") or "Texnik ishlar olib borilmoqda, tez orada qaytamiz."}, status=503)
    return None


async def api_duel_join(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    gate_resp = _gate(uid)
    if gate_resp is not None:
        return gate_resp
    game = body.get("game") if body.get("game") in GAMES else "en2uz"
    if not BANK:
        log.error("WORDS missing: %s", WORDS_FILE)
        return web.json_response({"error": "words_missing"}, status=503)
    _gc(now)
    if game in PRO_DUEL_GAMES and not active(uid):
        return web.json_response({"error": "pro_required"}, status=403)
    mid = USER_MATCH.get(uid)
    if mid and MATCHES.get(mid, {}).get("status") == "running":
        return web.json_response({"status": "matched"})
    if mid:
        USER_MATCH.pop(uid, None)
    if uid in QUEUE and QUEUE[uid][2] == game:
        return web.json_response({"status": "waiting"})
    QUEUE.pop(uid, None)
    name = u.get("first_name", "Player")
    # Poyga 2–4 ishtirokchini yig'adi; qolgan o'yinlar 1v1.
    if game != "race":
        for oid, (oname, _ts, og) in list(QUEUE.items()):
            if og == game and oid != uid:
                del QUEUE[oid]
                token = USER_INVITE.pop(uid, None)
                if token: INVITES.pop(token, None)
                _new_match((oid, oname), (uid, name), game)
                return web.json_response({"status": "matched"})
    QUEUE[uid] = (name, now, game)
    # Navbatda raqib topilmasa, ayni paytda faol bo'lgan bitta foydalanuvchiga taklif yuboramiz.
    candidates = [oid for oid, seen in LAST_SEEN.items()
                  if oid != uid and now - seen < ONLINE_WINDOW
                  and oid not in USER_MATCH and oid not in QUEUE
                  and oid not in USER_INVITE]
    invited = None
    if candidates:
        target = random.choice(candidates)
        token = hashlib.sha256(f"{uid}:{target}:{now}:{random.random()}".encode()).hexdigest()[:16]
        INVITES[token] = {"id": token, "from": uid, "from_name": name,
                          "to": target, "game": game, "created": now,
                          "expires": now + 45, "status": "pending"}
        USER_INVITE[target] = token
        invited = {"id": token, "to": target, "game": game}
    return web.json_response({"status": "waiting", "invite_sent": bool(invited), "invite": invited})


async def api_duel_invites(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    _gc(now)
    token = USER_INVITE.get(uid)
    inv = INVITES.get(token) if token else None
    if not inv or inv.get("status") != "pending" or inv.get("expires", 0) < now:
        return web.json_response({"invites": []})
    return web.json_response({"invites": [{"id": token, "from_name": inv["from_name"],
        "game": inv["game"], "expires_in": max(0, int(inv["expires"] - now))}]})


async def api_duel_invite_accept(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    token = str(body.get("invite", ""))
    inv = INVITES.get(token)
    if not inv or inv.get("to") != uid or inv.get("status") != "pending" or inv.get("expires", 0) < now:
        return web.json_response({"error": "invite_expired"}, status=410)
    sender = inv["from"]
    if sender not in QUEUE or sender in USER_MATCH or uid in USER_MATCH:
        inv["status"] = "cancelled"
        USER_INVITE.pop(uid, None)
        return web.json_response({"error": "player_unavailable"}, status=409)
    if inv["game"] in PRO_DUEL_GAMES and not active(uid):
        inv["status"] = "declined"
        USER_INVITE.pop(uid, None)
        return web.json_response({"error": "pro_required"}, status=403)
    sender_name = QUEUE[sender][0]
    QUEUE.pop(sender, None)
    QUEUE.pop(uid, None)
    inv["status"] = "accepted"
    USER_INVITE.pop(uid, None)
    _new_match((sender, sender_name), (uid, u.get("first_name", "Player")), inv["game"])
    return web.json_response({"ok": True, "status": "matched", "game": inv["game"]})


async def api_duel_invite_decline(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    token = str(body.get("invite", ""))
    inv = INVITES.get(token)
    if inv and inv.get("to") == uid:
        inv["status"] = "declined"
        USER_INVITE.pop(uid, None)
    return web.json_response({"ok": True})


async def api_duel_state(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    # Poyga navbatidagi 2–4 o'yinchini 6 soniya ichida bir xonaga yig'amiz.
    if uid in QUEUE and QUEUE[uid][2] == "race":
        group = [(x, v[0]) for x, v in QUEUE.items() if v[2] == "race"]
        oldest = min((v[1] for v in QUEUE.values() if v[2] == "race"), default=now)
        if len(group) >= 4 or (len(group) >= 2 and now - oldest >= 6):
            group = group[:4]
            for x, _ in group: QUEUE.pop(x, None)
            _new_match(group, "race")
    mid = USER_MATCH.get(uid)
    if not mid or mid not in MATCHES:
        return web.json_response({"status": "waiting" if uid in QUEUE else "idle"})
    m = MATCHES[mid]
    m["seen"][uid] = now
    _tick(m, now)
    me = next(p for p in m["p"] if p["uid"] == uid)
    others = [p for p in m["p"] if p["uid"] != uid]
    op = others[0] if others else {"name":"—", "score":0, "lk":-1}
    cur = m["cur"]
    out = {
        "status": m["status"], "match_id": m["id"], "total": m["n"], "game": GAMES[m["game"]][0], "mode": m["game"],
        "me": {"score": me["score"], "locked": me["lk"] == cur or uid in m.get("answers", {})},
        "op": {"name": op["name"], "score": op["score"], "locked": op["lk"] == cur},
        "players": [{"uid":p["uid"],"name":p["name"],"score":p["score"],"progress":m.get("progress",{}).get(p["uid"],0),"answered":p["uid"] in m.get("answers",{})} for p in m["p"]],
        "q": None, "last": None, "result": None,
    }
    last = m["last"]
    if last:
        res = "none" if not last["win"] else ("me" if last["win"] == uid else "op")
        out["last"] = {"i": last["i"], "res": res, "ans": last["ans"]}
    if m["status"] == "running":
        q = m["q"][cur]
        out["q"] = {"i": cur, "prompt": q["prompt"], "o": q["o"], "left": max(0, round(Q_TIME - (now - m["qstart"]), 1))}
    else:
        winners = m.get("winners") or []
        out["result"] = "win" if uid in winners and len(winners)==1 else ("draw" if uid in winners else "lose")
        out["winners"] = winners
        out["reason"] = "forfeit" if m.get("forfeit") == uid else ("opponent_left" if m.get("forfeit") and uid != m["forfeit"] else "finished")
        out["reward"] = 25 if uid in winners and len(winners)==1 else (5 if uid not in winners else 10)
        rec = _rating_of(uid)
        out["rating"] = {"now": rec["r"], "delta": m.get("rdelta", {}).get(uid, 0), "w": rec["w"], "l": rec["l"], "d": rec["d"]}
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
    me = next((p for p in m["p"] if p["uid"] == uid), None)
    if not me: return web.json_response({"error":"not_player"}, status=403)
    if m["game"] == "pen":
        if uid in m["answers"]: return web.json_response({"error":"locked"}, status=409)
        correct = _is_correct_choice(body, m["q"][m["cur"]])
        m["answers"][uid] = bool(correct)
        _record_answer(m, uid, bool(correct), now)
        if all(p["uid"] in m["answers"] for p in m["p"]):
            for p in m["p"]:
                if m["answers"].get(p["uid"]): p["score"] += 1
            m["last"] = {"i":m["cur"],"win":None,"ans":m["q"][m["cur"]]["ans"]}
            m["cur"] += 1; m["qstart"] = now; m["answers"] = {}
            if m["cur"] >= m["n"]: m["status"] = "done"
        return web.json_response({"ok":True,"correct":correct,"won":correct,"goal":correct})
    if m["game"] in {"race", "spr", "bask", "mat", "daily"}:
        if uid in m["answers"]: return web.json_response({"error":"locked"}, status=409)
        correct = _is_correct_choice(body, m["q"][m["cur"]])
        m["answers"][uid] = bool(correct)
        _record_answer(m, uid, bool(correct), now)
        if correct:
            points = 2 if m["game"] == "bask" else 1
            me["score"] += points
            m["progress"][uid] = m["progress"].get(uid,0) + 1
        if len(m["answers"]) == len(m["p"]):
            m["last"] = {"i":m["cur"],"win":None,"ans":m["q"][m["cur"]]["ans"]}
            m["cur"] += 1; m["qstart"] = now; m["answers"] = {}
            if m["cur"] >= m["n"] or (m["game"] == "race" and max(m["progress"].values(),default=0) >= m["n"]): m["status"] = "done"
        return web.json_response({"ok":True,"correct":correct,"won":correct,"progress":m["progress"].get(uid,0)})
    # Qolgan duel o'yinlari: birinchi to'g'ri javob ball oladi.
    if uid in m.get("answers", {}): return web.json_response({"error":"locked"}, status=409)
    if _is_correct_choice(body, m["q"][m["cur"]]):
        _record_answer(m, uid, True, now)
        _resolve(m, now, uid)
        return web.json_response({"ok": True, "correct": True, "won": True})
    _record_answer(m, uid, False, now)
    me["lk"] = m["cur"]
    m.setdefault("answers", {})[uid] = False
    if all(p["lk"] == m["cur"] or p["uid"] in m["answers"] for p in m["p"]): _resolve(m, now, None)
    return web.json_response({"ok": True, "correct": False, "won": False})


async def api_duel_cancel(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    QUEUE.pop(uid, None)
    for token, inv in list(INVITES.items()):
        if inv.get("from") == uid and inv.get("status") == "pending":
            inv["status"] = "cancelled"
            if USER_INVITE.get(inv.get("to")) == token:
                USER_INVITE.pop(inv["to"], None)
    mid = USER_MATCH.get(uid)
    m = MATCHES.get(mid) if mid else None
    if m and m["status"] == "running" and uid not in m["left"]:
        # Duel davomida chiqish: 1v1 da yutqazadi, ko'p o'yinchili o'yinda oxirgi o'rinda qoladi.
        m["left"].append(uid)
        if len(m["p"]) == 2:
            m["forfeit"] = uid
            m["status"] = "done"
        _tick(m, time.time())
    if mid and MATCHES.get(mid, {}).get("status") == "done":
        USER_MATCH.pop(uid, None)
    return web.json_response({"ok": True})


async def api_rating(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    me = _rating_of(uid)
    top = sorted(RATINGS.items(), key=lambda kv: (-kv[1]["r"], -kv[1]["w"]))[:10]
    rows = []
    for i, (k, v) in enumerate(top, 1):
        name = v.get("name") or (USERS.get(k, {}).get("name")) or "Ishtirokchi"
        rows.append({"place": i, "name": name, "r": v["r"], "w": v["w"], "l": v["l"], "me": k == uid})
    return web.json_response({"me": {"r": me["r"], "w": me["w"], "l": me["l"], "d": me["d"]}, "top": rows})


async def api_online(request):
    """Ochiq son: faqat umumiy online soni, foydalanuvchi ma'lumoti yo'q."""
    return web.json_response({"online": online_count()})


SUPPORT_LAST = {}  # uid -> oxirgi yuborilgan vaqt (spamdan himoya)
SUPPORT_FILE = os.path.join(DATA_DIR, "support.json")  # uid -> [{t, from: user|admin, text}], oxirgi 200 ta
SUPPORT = jload(SUPPORT_FILE, {})
UNREAD_FILE = os.path.join(DATA_DIR, "support_unread.json")  # uid -> admin o'qimagan foydalanuvchi xabarlari soni
UNREAD = jload(UNREAD_FILE, {})


def _support_add(uid, frm, text):
    uid = str(uid)
    lst = SUPPORT.setdefault(uid, [])
    lst.append({"t": int(time.time()), "from": frm, "text": text})
    del lst[:-100]
    jsave(SUPPORT_FILE, SUPPORT)
    if frm == "user":
        UNREAD[uid] = UNREAD.get(uid, 0) + 1
        jsave(UNREAD_FILE, UNREAD)


def _support_read(uid):
    if UNREAD.pop(str(uid), None):
        jsave(UNREAD_FILE, UNREAD)


async def api_support_history(request):
    """Ilovadagi Yordam suhbatining tarixi (foydalanuvchining o'z xabarlari + admin javoblari)."""
    try:
        body = await request.json()
    except Exception:
        return cors(web.json_response({"error": "bad json"}, status=400))
    u = verify_init(body.get("initData", ""))
    if not u:
        return cors(web.json_response({"error": "auth"}, status=401))
    uid = str(u["id"])
    if uid in BANNED:
        return cors(web.json_response({"error": "banned"}, status=403))
    return cors(web.json_response({"items": SUPPORT.get(uid, [])[-50:]}))


async def api_support(request):
    """Foydalanuvchi ilovadagi Yordam oynasidan yozgan xabarini adminga yuboradi."""
    try:
        body = await request.json()
    except Exception:
        return cors(web.json_response({"error": "bad json"}, status=400))
    u = verify_init(body.get("initData", ""))
    if not u:
        return cors(web.json_response({"error": "auth"}, status=401))
    uid = str(u["id"])
    if uid in BANNED:
        return cors(web.json_response({"error": "banned"}, status=403))
    text = str(body.get("text", "")).strip()
    if not (2 <= len(text) <= 1000):
        return cors(web.json_response({"error": "bad_text"}, status=400))
    now = time.time()
    if now - SUPPORT_LAST.get(uid, 0) < 5:
        return cors(web.json_response({"error": "slow"}, status=429))
    SUPPORT_LAST[uid] = now
    first_unread = UNREAD.get(uid, 0) == 0
    _support_add(uid, "user", text)
    name = _name_of(uid) or u.get("first_name") or "—"
    uname = f" @{u['username']}" if u.get("username") else ""
    msg = f"💬 Yordam: {name}{uname} (ID {uid})\n«{text[:200]}»"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💬 Suhbatni ochish", callback_data=f"adm:supc:{uid}")]])
    try:
        if first_unread:
            await APP.bot.send_message(ADMIN_ID, msg, reply_markup=kb)
    except Exception:
        log.exception("support forward failed")
        return cors(web.json_response({"error": "send"}, status=500))
    return cors(web.json_response({"ok": True}))


async def api_ping(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "bad json"}, status=400)
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    LAST_SEEN[str(u["id"])] = time.time()
    PROG.setdefault(str(u["id"]), {})["last"] = time.time()
    WHO[str(u["id"])] = (u.get("username") or "", u.get("first_name") or "")
    remember_user(u["id"], u.get("username"), u.get("first_name"))
    rec = USERS.get(str(u["id"]))
    if rec is not None:
        today = time.strftime("%Y-%m-%d")
        if rec.get("seen") != today:
            rec["seen"] = today
            jsave(USERS_FILE, USERS)
    return web.json_response({"ok": True, "online": online_count()})



# ---------- Jonli dars xonalari (WebRTC signalling) ----------
ROOM_MAX = 10
ROOMS = {}      # kod -> xona
USER_ROOM = {}  # uid -> kod
ROOM_CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _room_for(uid, code):
    room = ROOMS.get((code or "").upper())
    if not room or uid not in room["members"]:
        return None
    return room


def _room_leave(uid):
    code = USER_ROOM.pop(uid, None)
    room = ROOMS.get(code)
    if not room:
        return
    name = room["members"].pop(uid, {}).get("name", "")
    if uid == room["host"]:
        ROOMS.pop(code, None)  # admin chiqsa xona yopiladi
        for m in list(room["members"]):
            USER_ROOM.pop(m, None)
        return
    _room_msg(room, "*", "sys", {"text": f"{name} darsdan chiqdi"})


def _room_msg(room, to, kind, data, frm="server"):
    room["seq"] += 1
    room["msgs"].append({"seq": room["seq"], "from": frm, "to": to, "kind": kind, "data": data})
    if len(room["msgs"]) > 300:
        room["msgs"] = room["msgs"][-300:]


def _room_gc(now):
    for code in [c for c, r in ROOMS.items() if now - r["touched"] > 7200]:
        for m in list(ROOMS[code]["members"]):
            USER_ROOM.pop(m, None)
        ROOMS.pop(code, None)
    for code, room in list(ROOMS.items()):
        host_seen = room["members"].get(room["host"], {}).get("seen", 0)
        if now - host_seen > 120:  # o'qituvchi 2 daqiqa ko'rinmasa, dars yopiladi
            for m in list(room["members"]):
                USER_ROOM.pop(m, None)
            ROOMS.pop(code, None)
            continue
        for m in [m for m, v in room["members"].items() if now - v["seen"] > 25 and m != room["host"]]:
            _room_leave_member(room, m)


def _room_leave_member(room, uid):
    name = room["members"].pop(uid, {}).get("name", "")
    USER_ROOM.pop(uid, None)
    _room_msg(room, "*", "sys", {"text": f"{name} darsdan chiqdi"})


async def api_room_create(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    gate_resp = _gate(uid)
    if gate_resp is not None:
        return gate_resp
    # Jonli dars xonasini istalgan faol Pro obunachi ochishi mumkin.
    if not active(uid):
        return web.json_response({"error": "pro_required"}, status=403)
    now = time.time()
    _room_gc(now)
    if uid in USER_ROOM:
        _room_leave(uid)
    code = "".join(random.choice(ROOM_CODE_CHARS) for _ in range(6))
    while code in ROOMS:
        code = "".join(random.choice(ROOM_CODE_CHARS) for _ in range(6))
    name = u.get("first_name") or "Admin"
    ROOMS[code] = {"host": uid, "members": {uid: {"name": name, "seen": now}}, "msgs": [], "seq": 0, "touched": now}
    USER_ROOM[uid] = code
    return web.json_response({"ok": True, "code": code})


async def api_room_join(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    gate_resp = _gate(uid)
    if gate_resp is not None:
        return gate_resp
    code = str(body.get("code", "")).strip().upper()
    _room_gc(now)
    room = ROOMS.get(code)
    if not room:
        return web.json_response({"error": "not_found"}, status=404)
    if uid not in room["members"]:
        if len(room["members"]) >= ROOM_MAX:
            return web.json_response({"error": "full"}, status=409)
        if uid in USER_ROOM:
            _room_leave(uid)
        name = u.get("first_name") or "Ishtirokchi"
        room["members"][uid] = {"name": name, "seen": now}
        USER_ROOM[uid] = code
        _room_msg(room, "*", "sys", {"text": f"{name} darsga qo'shildi"})
    room["members"][uid]["seen"] = now
    room["touched"] = now
    return web.json_response({"ok": True, "code": code, "host": room["host"]})


async def api_room_leave(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    _room_leave(str(u["id"]))
    return web.json_response({"ok": True})


async def api_room_signal(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    room = _room_for(uid, body.get("code"))
    if not room:
        return web.json_response({"error": "not_in_room"}, status=403)
    to = str(body.get("to", ""))
    kind = body.get("kind")
    if to not in room["members"] or kind not in ("offer", "answer", "ice"):
        return web.json_response({"error": "bad_request"}, status=400)
    _room_msg(room, to, kind, body.get("data"), frm=uid)
    room["touched"] = time.time()
    return web.json_response({"ok": True})


async def api_room_chat(request):
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    room = _room_for(uid, body.get("code"))
    if not room:
        return web.json_response({"error": "not_in_room"}, status=403)
    text = str(body.get("text", "")).strip()[:300]
    if not text:
        return web.json_response({"error": "empty"}, status=400)
    name = room["members"][uid]["name"]
    _room_msg(room, "*", "chat", {"text": text, "name": name}, frm=uid)
    return web.json_response({"ok": True})


async def api_room_task(request):
    """Faqat xona egasi o'quvchilarga Wordzy vazifasini yuboradi."""
    body = await request.json()
    u = verify_init(body.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid = str(u["id"])
    room = _room_for(uid, body.get("code"))
    if not room:
        return web.json_response({"error": "not_in_room"}, status=403)
    if uid != room["host"]:
        return web.json_response({"error": "host_only"}, status=403)
    title = str(body.get("title", "")).strip()[:100]
    kind = str(body.get("task_type", "vocabulary")).strip()[:30]
    details = str(body.get("details", "")).strip()[:1000]
    if not title or not details:
        return web.json_response({"error": "missing_fields"}, status=400)
    allowed = {"vocabulary", "test", "practice", "reading", "listening"}
    if kind not in allowed:
        kind = "practice"
    task = {
        "title": title,
        "task_type": kind,
        "details": details,
        "teacher": room["members"][uid]["name"],
        "created": int(time.time())
    }
    _room_msg(room, "*", "task", task, frm=uid)
    room["touched"] = time.time()
    return web.json_response({"ok": True, "task": task})


async def api_room_poll(request):
    u = verify_init(request.query.get("initData", ""))
    if not u:
        return web.json_response({"error": "auth"}, status=401)
    uid, now = str(u["id"]), time.time()
    code = (request.query.get("code") or "").upper()
    try:
        since = int(request.query.get("since", "0"))
    except ValueError:
        since = 0
    _room_gc(now)
    room = _room_for(uid, code)
    if not room:
        return web.json_response({"error": "closed"}, status=410)
    room["members"][uid]["seen"] = now
    room["touched"] = now
    msgs = [m for m in room["msgs"] if m["seq"] > since and (m["to"] in ("*", uid))]
    members = [{"uid": m, "name": v["name"], "host": m == room["host"]} for m, v in room["members"].items()]
    return web.json_response({"status": "ok", "seq": room["seq"], "members": members, "msgs": msgs,
                              "me": uid, "host": room["host"]})


def build_web():
    w = web.Application(middlewares=[cors_mw])
    w.router.add_get("/api/me", api_me)
    w.router.add_get("/api/referral", api_referral)
    w.router.add_post("/api/invoice", api_invoice)
    w.router.add_post("/api/ping", api_ping)
    w.router.add_post("/api/support", api_support)
    w.router.add_post("/api/support/history", api_support_history)
    w.router.add_get("/api/online", api_online)
    w.router.add_post("/api/duel/join", api_duel_join)
    w.router.add_get("/api/duel/invites", api_duel_invites)
    w.router.add_post("/api/duel/invite/accept", api_duel_invite_accept)
    w.router.add_post("/api/duel/invite/decline", api_duel_invite_decline)
    w.router.add_get("/api/duel/state", api_duel_state)
    w.router.add_post("/api/duel/answer", api_duel_answer)
    w.router.add_post("/api/duel/cancel", api_duel_cancel)
    w.router.add_get("/api/rating", api_rating)
    w.router.add_post("/api/progress", api_progress)
    w.router.add_get("/api/admin/summary", api_admin_summary)
    w.router.add_post("/api/admin/grant", api_admin_grant)
    w.router.add_post("/api/admin/revoke", api_admin_revoke)
    w.router.add_post("/api/room/create", api_room_create)
    w.router.add_post("/api/room/join", api_room_join)
    w.router.add_post("/api/room/leave", api_room_leave)
    w.router.add_post("/api/room/signal", api_room_signal)
    w.router.add_post("/api/room/chat", api_room_chat)
    w.router.add_post("/api/room/task", api_room_task)
    w.router.add_get("/api/room/poll", api_room_poll)
    w.router.add_route("OPTIONS", "/api/{tail:.*}", options)
    return w


PUBLIC_COMMANDS = [
    BotCommand("start", "Botni ishga tushirish"),
    BotCommand("fikr", "Fikr yoki taklif yuborish"),
    BotCommand("yordam", "Yordam va savollar"),
]
ADMIN_COMMANDS = [
    BotCommand("admin", "🛠 Admin panel (tugmalar)"),
    BotCommand("start", "Botni ishga tushirish"),
    BotCommand("stats", "Umumiy statistika"),
    BotCommand("online", "Hozir online foydalanuvchilar"),
    BotCommand("users", "Barcha foydalanuvchilar"),
    BotCommand("reyting", "Reyting va duel statistikasi"),
    BotCommand("takliflar", "Do'st taklif statistikasi"),
    BotCommand("xonalar", "Faol jonli dars xonalari"),
    BotCommand("tolovlar", "So'nggi to'lovlar"),
    BotCommand("grant", "Pro berish: /grant <id> <tarif>"),
    BotCommand("prooff", "Pro ni bekor qilish: /prooff <id>"),
    BotCommand("check", "Foydalanuvchi holati: /check <id>"),
    BotCommand("user", "Foydalanuvchi to'liq profili: /user <id>"),
    BotCommand("refund", "To'lovni qaytarish: /refund <charge_id>"),
    BotCommand("dashboard", "Hozirgi holat (dashboard)"),
    BotCommand("haftalik", "Oxirgi 7 kun grafigi"),
    BotCommand("xatolar", "Eng ko'p xato qilingan so'zlar"),
    BotCommand("shubhali", "Shubhali tez javoblar"),
    BotCommand("gazeta", "Duel gazetasi (hozir)"),
    BotCommand("aksiya", "Taklif bonusi aksiyasi"),
    BotCommand("eslatma", "Avtomatik eslatmalar on/off"),
    BotCommand("zaxira", "Ma'lumotlar zaxirasi (fayl)"),
    BotCommand("ban", "Foydalanuvchini bloklash: /ban <id>"),
    BotCommand("unban", "Blokni olib tashlash: /unban <id>"),
    BotCommand("texnik", "Texnik rejim: /texnik on|off"),
    BotCommand("xabar", "Bitta odamga xabar: /xabar <id> <matn>"),
    BotCommand("hammaga", "Hammaga xabar: /hammaga <matn>"),
    BotCommand("hammaga_pro", "Pro obunachilarga xabar"),
    BotCommand("javob", "Fikrga javob: /javob <id> <matn>"),
    BotCommand("jurnal", "Amallar jurnali"),
    BotCommand("faol", "Oxirgi onlayn foydalanuvchilar"),
]


async def setup_command_menus():
    """Oddiy foydalanuvchilarga qisqa menyu; admin chatida (faqat admin uchun) to'liq admin menyu."""
    try:
        await APP.bot.set_my_commands(PUBLIC_COMMANDS, scope=BotCommandScopeDefault())
        for aid in {ADMIN_ID, OWNER_ID}:
            await APP.bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=int(aid)))
        log.info("COMMAND MENUS set")
    except Exception:
        log.exception("COMMAND MENUS failed")


async def main():
    global APP
    if fix_legacy_first_seen():
        log.info("first_seen yozuvlari Toshkent vaqtiga o'tkazildi")
    APP = Application.builder().token(TOKEN).build()
    APP.add_handler(CommandHandler("start", start))
    APP.add_handler(CommandHandler("stats", stats))
    APP.add_handler(CommandHandler("reyting", admin_rating))
    APP.add_handler(CommandHandler("takliflar", admin_referrals))
    APP.add_handler(CommandHandler("xonalar", admin_rooms))
    APP.add_handler(CommandHandler("tolovlar", admin_payments))
    APP.add_handler(CommandHandler("prooff", admin_revoke))
    APP.add_handler(CommandHandler("user", admin_user))
    APP.add_handler(CommandHandler("refund", admin_refund))
    APP.add_handler(CommandHandler("dashboard", admin_dashboard))
    APP.add_handler(CommandHandler("haftalik", admin_weekly))
    APP.add_handler(CommandHandler("xatolar", admin_misses))
    APP.add_handler(CommandHandler("shubhali", admin_suspicious))
    APP.add_handler(CommandHandler("gazeta", admin_gazette_now))
    APP.add_handler(CommandHandler("aksiya", admin_promo))
    APP.add_handler(CommandHandler("eslatma", admin_remind))
    APP.add_handler(CommandHandler("zaxira", admin_backup))
    APP.add_handler(CommandHandler("ban", admin_ban))
    APP.add_handler(CommandHandler("unban", admin_unban))
    APP.add_handler(CommandHandler("texnik", admin_maint))
    APP.add_handler(CommandHandler("xabar", admin_msg_one))
    APP.add_handler(CommandHandler("hammaga", admin_msg_all))
    APP.add_handler(CommandHandler("hammaga_pro", admin_msg_pro))
    APP.add_handler(CommandHandler("javob", admin_reply))
    APP.add_handler(CommandHandler("jurnal", admin_journal))
    APP.add_handler(CommandHandler("fikr", feedback))
    APP.add_handler(CommandHandler("yordam", yordam))
    APP.add_handler(CommandHandler("faol", admin_activity))
    APP.add_error_handler(on_error)
    APP.add_handler(CommandHandler("admin", admin_panel))
    APP.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^adm:"))
    APP.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.User(user_id=[ADMIN_ID, OWNER_ID]), admin_text_input), group=-1)
    APP.add_handler(CommandHandler("online", online_list))
    APP.add_handler(CommandHandler("users", users_list))
    APP.add_handler(CommandHandler("grant", grant))
    APP.add_handler(CommandHandler("check", check))
    APP.add_handler(PreCheckoutQueryHandler(precheckout))
    APP.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, paid))
    APP.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND & ~filters.SUCCESSFUL_PAYMENT, broadcast))
    await APP.initialize()
    await APP.start()
    await setup_command_menus()
    asyncio.create_task(daily_report_loop())
    asyncio.create_task(gazette_loop())
    asyncio.create_task(error_flush_loop())
    asyncio.create_task(prog_flush_loop())
    logging.getLogger().addHandler(_ErrAlert())
    asyncio.create_task(reminders_loop())
    asyncio.create_task(signup_digest_loop())
    await APP.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    runner = web.AppRunner(build_web())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("STARTUP port=%s data=%s subs=%d entitlements=%d charges=%d", PORT, DATA_DIR, len(subs), len(ent), len(charges))
    print(f"Bot ishga tushdi, port {PORT}, ma'lumotlar: {DATA_DIR}", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
