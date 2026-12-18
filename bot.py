import os
import json
import time
import html
import logging
import threading
from flask import Flask
import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException

# ═════════════════════════════════════════════
# CONFIG
# ═════════════════════════════════════════════
# Test token. Testing ke baad BotFather me /revoke karke
# Render env me BOT_TOKEN use karna.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9118045932:AAHim3gDRyFMID4-N4rMDEjw3UsQAxvWz24")
ADMIN_IDS = [8498419947, 6862525056]
DATA_FILE = os.path.join(os.getcwd(), "accept_data.json")

# Premium user remove hone ke baad:
#   False = banned rehta hai, channel ki "Removed users" list me dikhta hai (dobara join nahi kar sakta)
#   True  = turant unban, list me nahi dikhta, dobara request bhej sakta hai
UNBAN_AFTER_REMOVE = False

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
LOCK = threading.RLock()

DEFAULT_DATA = {
    "channels": {},   # {chat_id: {title, can_invite, can_ban}}  (bot khud detect karta hai)
    "accept": False,  # Accept System ON/OFF (sabko accept, premium ban)
    "watch": False,   # Premium Watch ON/OFF (sirf premium pe action)
    "premium_msg": "",          # ban hone par premium user ko jane wala message (HTML)
    "premium_msg_preview": "",  # panel me dikhane ke liye chhota plain text
    "pending": {},    # {chat_id: {user_id: is_premium}}
}


def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            for k, v in DEFAULT_DATA.items():
                d.setdefault(k, v.copy() if isinstance(v, dict) else v)
            for flag in ("accept", "watch"):
                if not isinstance(d[flag], bool):   # purana format ho to reset
                    d[flag] = False
            return d
        except Exception as e:
            logger.error("load_data: %s", e)
    return {k: (v.copy() if isinstance(v, dict) else v) for k, v in DEFAULT_DATA.items()}


def save_data():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error("save_data: %s", e)


data = load_data()
processing = set()
states = {}
BOT_ID = None


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def get_bot_id() -> int:
    global BOT_ID
    if BOT_ID is None:
        BOT_ID = bot.get_me().id
    return BOT_ID


def tg_call(fn, *a, **kw):
    for _ in range(3):
        try:
            return fn(*a, **kw)
        except ApiTelegramException as e:
            if e.error_code == 429:
                wait = 3
                try:
                    wait = e.result_json.get("parameters", {}).get("retry_after", 3)
                except Exception:
                    pass
                time.sleep(wait + 1)
            else:
                logger.warning("TG error: %s", e)
                return None
        except Exception as e:
            logger.warning("tg_call: %s", e)
            return None
    return None


# ═════════════════════════════════════════════
# AUTO DETECT: bot kis channel me admin hai
# ═════════════════════════════════════════════
def set_channel(cid: int, title, can_invite, can_ban):
    key = str(cid)
    with LOCK:
        ch = data["channels"].setdefault(key, {})
        if title:
            ch["title"] = title
        ch.setdefault("title", key)
        if can_invite is not None:
            ch["can_invite"] = can_invite
        if can_ban is not None:
            ch["can_ban"] = can_ban
        save_data()


def touch_channel(chat):
    # Join request aayi = bot us channel me admin hai
    key = str(chat.id)
    if key not in data["channels"]:
        set_channel(chat.id, chat.title, None, None)


def remove_channel(cid):
    key = str(cid)
    with LOCK:
        data["channels"].pop(key, None)
        data["pending"].pop(key, None)
        save_data()


def refresh_channels():
    me = get_bot_id()
    for key in list(data["channels"].keys()):
        try:
            cm = bot.get_chat_member(int(key), me)
        except ApiTelegramException as e:
            if e.error_code in (400, 403):
                remove_channel(key)
            continue
        except Exception:
            continue
        if cm.status == "administrator":
            set_channel(int(key), None,
                        bool(getattr(cm, "can_invite_users", False)),
                        bool(getattr(cm, "can_restrict_members", False)))
        else:
            remove_channel(key)


@bot.my_chat_member_handler()
def on_my_chat_member(upd):
    chat = upd.chat
    if chat.type not in ("channel", "supergroup", "group"):
        return
    new = upd.new_chat_member
    name = html.escape(chat.title or str(chat.id))
    if new.status == "administrator":
        ci = bool(getattr(new, "can_invite_users", False))
        cb_ = bool(getattr(new, "can_restrict_members", False))
        set_channel(chat.id, chat.title, ci, cb_)
        note = f"✅ Channel detect ho gaya: <b>{name}</b>"
        if not (ci and cb_):
            note += "\n⚠️ Invite Users aur Ban Users permission dono do, warna accept/remove fail hoga."
        else:
            note += "\nAb /start se Accept ON/OFF kar sakte ho."
    elif new.status in ("left", "kicked", "member", "restricted"):
        remove_channel(chat.id)
        note = f"❌ Bot ab admin nahi hai: <b>{name}</b>"
    else:
        return
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, note, parse_mode="HTML")
        except Exception:
            pass


# ═════════════════════════════════════════════
# CORE: accept + premium remove
# ═════════════════════════════════════════════
def add_pending(chat_id, uid, prem):
    with LOCK:
        data["pending"].setdefault(str(chat_id), {})[str(uid)] = bool(prem)
        save_data()


def pending_totals():
    total = prem = 0
    for users in data["pending"].values():
        total += len(users)
        prem += sum(1 for v in users.values() if v)
    return total, prem


def send_premium_msg(uid: int):
    # Premium user ko ban karne ke baad set kiya hua message bhejo.
    # Telegram sirf join request ke ~5 min tak (ya jisne bot start kiya ho) DM allow karta hai,
    # isliye purani pending requests pe ye fail ho sakta hai.
    msg = data.get("premium_msg")
    if not msg:
        return
    try:
        bot.send_message(uid, msg, parse_mode="HTML")
    except Exception as e:
        logger.warning("premium msg send fail user=%s: %s", uid, e)


def handle_user(chat_id: int, uid: int, prem: bool) -> bool:
    ok = tg_call(bot.approve_chat_join_request, chat_id, uid)
    if ok is None:
        return False
    if prem:
        time.sleep(0.5)
        banned = False
        for _ in range(3):
            if tg_call(bot.ban_chat_member, chat_id, uid) is not None:
                banned = True
                break
            time.sleep(1)
        if UNBAN_AFTER_REMOVE:
            tg_call(bot.unban_chat_member, chat_id, uid, only_if_banned=True)
        if banned:
            send_premium_msg(uid)
    return True


def eligible(prem: bool) -> bool:
    # Accept ON = sab. Premium Watch ON = sirf premium. Dono OFF = koi nahi.
    return bool(data["accept"] or (data["watch"] and prem))


def process_pending(notify_to=None):
    with LOCK:
        if "run" in processing:
            return
        processing.add("run")
    done = removed = failed = 0
    seen = False
    try:
        while True:
            with LOCK:
                batch = [(k, u, p) for k, users in data["pending"].items()
                         for u, p in users.items() if eligible(p)]
                if not batch:
                    processing.discard("run")
                    break
            seen = True
            for key, suid, prem in batch:
                if not eligible(prem):
                    continue
                if handle_user(int(key), int(suid), prem):
                    done += 1
                    removed += int(prem)
                else:
                    failed += 1
                with LOCK:
                    data["pending"].get(key, {}).pop(suid, None)
                time.sleep(0.1)
    finally:
        with LOCK:
            processing.discard("run")
            save_data()
    if notify_to and seen:
        try:
            bot.send_message(
                notify_to,
                f"✅ <b>Pending process ho gaye</b>\n\n"
                f"Accepted: <b>{done}</b>\n"
                f"⭐ Premium banned: <b>{removed}</b>\n"
                f"Failed/expired: <b>{failed}</b>\n"
                f"Baaki pending: <b>{pending_totals()[0]}</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass


@bot.chat_join_request_handler()
def on_join_request(req: types.ChatJoinRequest):
    uid = req.from_user.id
    cid = req.chat.id
    prem = bool(getattr(req.from_user, "is_premium", False))
    logger.info("join request user=%s premium=%s chat=%s", uid, prem, cid)
    touch_channel(req.chat)
    if eligible(prem):
        handle_user(cid, uid, prem)
    else:
        add_pending(cid, uid, prem)   # normal user: Premium Watch me koi action nahi


# ═════════════════════════════════════════════
# PANEL
# ═════════════════════════════════════════════
def show_panel(chat_id: int, msg_id: int = None):
    acc, wat = data["accept"], data["watch"]
    total, prem = pending_totals()
    txt = "✅ <b>ACCEPT SYSTEM</b>\n━━━━━━━━━━━━━━━━━━\n\n"
    if not data["channels"]:
        txt += ("📢 Channel: <i>abhi detect nahi hua</i>\n\n"
                "Bot ko channel me admin banao, apne aap detect ho jayega.\n\n")
    else:
        for ch in data["channels"].values():
            bad = ch.get("can_invite") is False or ch.get("can_ban") is False
            txt += f"📢 Channel: <b>{html.escape(ch.get('title', ''))}</b>{' ⚠️' if bad else ''}\n"
            if bad:
                txt += "⚠️ Invite Users / Ban Users permission missing\n"
        txt += "\n"
    txt += (f"✅ Accept System: {'🟢 <b>ON</b>' if acc else '🔴 <b>OFF</b>'}\n"
            "   sabko accept, premium ko ban list me\n\n"
            f"⭐ Premium Watch: {'🟢 <b>ON</b>' if wat else '🔴 <b>OFF</b>'}\n"
            "   sirf premium ko accept + ban, normal pe koi action nahi\n\n"
            f"⏳ Pending: <b>{total}</b>  (⭐ {prem} | 👤 {total - prem})\n\n")
    if data.get("premium_msg"):
        txt += f"💬 Premium Message: ✅ set\n<i>{html.escape(data.get('premium_msg_preview', ''))}</i>"
    else:
        txt += "💬 Premium Message: ❌ set nahi hai"
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton(
        "🔴 Accept OFF karo" if acc else "🟢 Accept ON karo", callback_data="acc_toggle"))
    kb.add(types.InlineKeyboardButton(
        "🔴 Premium Watch OFF karo" if wat else "🟢 Premium Watch ON karo", callback_data="acc_watch"))
    kb.add(types.InlineKeyboardButton("📝 ADD PREMIUM USERS MESSAGE", callback_data="pm_add"))
    kb.add(types.InlineKeyboardButton("🗑 REMOVE PREMIUM MESSAGE", callback_data="pm_remove"))
    kb.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="acc_refresh"))
    if msg_id:
        try:
            bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
            return
        except ApiTelegramException as e:
            if "not modified" in str(e):
                return
        except Exception:
            pass
    bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)


@bot.message_handler(commands=["start"])
def cmd_start(m: types.Message):
    if is_admin(m.from_user.id):
        show_panel(m.chat.id)
    else:
        bot.reply_to(m, "👋 Hello! Ye bot channel join requests handle karta hai.")


@bot.callback_query_handler(func=lambda c: True)
def on_callback(c: types.CallbackQuery):
    uid = c.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "❌ sirf admin", show_alert=True)
        return
    bot.answer_callback_query(c.id)
    chat_id = c.message.chat.id
    msg_id = c.message.message_id

    if c.data == "cancel":
        states.pop(uid, None)
        show_panel(chat_id, msg_id)
        return

    if c.data == "pm_add":
        states[uid] = {"mode": "set_pmsg"}
        cur = ""
        if data.get("premium_msg"):
            cur = "\n\n(Purana message replace ho jayega)"
        txt = ("📝 <b>Premium Users Message</b>\n\n"
               "Wo text bhejo jo premium user ko ban hone par jana chahiye." + cur)
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("❌ Cancel", callback_data="cancel"))
        try:
            bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=kb)
        except Exception:
            bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=kb)
        return

    if c.data == "pm_remove":
        if data.get("premium_msg"):
            with LOCK:
                data["premium_msg"] = ""
                data["premium_msg_preview"] = ""
                save_data()
        show_panel(chat_id, msg_id)
        return

    if c.data == "acc_refresh":
        refresh_channels()
        show_panel(chat_id, msg_id)
    elif c.data in ("acc_toggle", "acc_watch"):
        flag = "accept" if c.data == "acc_toggle" else "watch"
        with LOCK:
            data[flag] = not data[flag]
            save_data()
        if data[flag]:
            threading.Thread(target=process_pending, args=(chat_id,), daemon=True).start()
        show_panel(chat_id, msg_id)


@bot.message_handler(
    content_types=["text"],
    func=lambda m: is_admin(m.from_user.id) and states.get(m.from_user.id, {}).get("mode") == "set_pmsg",
)
def admin_set_premium_msg(m: types.Message):
    text = (m.html_text or "").strip()
    if not text:
        bot.reply_to(m, "❌ Text bhejo.")
        return
    with LOCK:
        data["premium_msg"] = text
        data["premium_msg_preview"] = (m.text or "")[:60]
        save_data()
    states.pop(m.from_user.id, None)
    bot.reply_to(m, "✅ Premium message set ho gaya.")
    show_panel(m.chat.id)


# ═════════════════════════════════════════════
# RENDER keep-alive
# ═════════════════════════════════════════════
flask_app = Flask(__name__)


@flask_app.route("/")
def home():
    return "ok"


def run_web():
    port = int(os.environ.get("PORT", 8000))
    flask_app.run("0.0.0.0", port=port)


if __name__ == "__main__":
    logger.info("starting...")
    threading.Thread(target=run_web, daemon=True).start()
    try:
        bot.get_me()
    except Exception as e:
        logger.error(e)
    bot.infinity_polling(
        timeout=20, long_polling_timeout=10,
        allowed_updates=["message", "callback_query", "chat_join_request", "my_chat_member"],
    )
