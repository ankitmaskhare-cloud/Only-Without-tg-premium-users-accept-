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
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9159175367:AAFy-buwm_eysOxqLy_Lkfd4OUWS_5YV2lc")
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
    "accept": False,  # accept system ON/OFF
    "pending": {},    # {chat_id: {user_id: is_premium}}
}


def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            for k, v in DEFAULT_DATA.items():
                d.setdefault(k, v.copy() if isinstance(v, dict) else v)
            if not isinstance(d["accept"], bool):   # purana format ho to reset
                d["accept"] = False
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


def handle_user(chat_id: int, uid: int, prem: bool) -> bool:
    ok = tg_call(bot.approve_chat_join_request, chat_id, uid)
    if ok is None:
        return False
    if prem:
        time.sleep(0.5)
        for _ in range(3):
            if tg_call(bot.ban_chat_member, chat_id, uid) is not None:
                break
            time.sleep(1)
        if UNBAN_AFTER_REMOVE:
            tg_call(bot.unban_chat_member, chat_id, uid, only_if_banned=True)
    return True


def process_pending(notify_to=None):
    with LOCK:
        if "run" in processing:
            return
        processing.add("run")
        batch = {k: dict(v) for k, v in data["pending"].items() if v}
    done = removed = failed = 0
    try:
        for key, users in batch.items():
            for suid, prem in users.items():
                if not data["accept"]:
                    break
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
    if notify_to and batch:
        try:
            bot.send_message(
                notify_to,
                f"✅ <b>Pending process ho gaye</b>\n\n"
                f"Accepted: <b>{done}</b>\n"
                f"⭐ Premium removed: <b>{removed}</b>\n"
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
    if data["accept"]:
        handle_user(cid, uid, prem)
    else:
        add_pending(cid, uid, prem)


# ═════════════════════════════════════════════
# PANEL
# ═════════════════════════════════════════════
def show_panel(chat_id: int, msg_id: int = None):
    on = data["accept"]
    total, prem = pending_totals()
    txt = ("╔════════════════════════╗\n"
           "║  ✅ <b>ACCEPT SYSTEM</b>  ║\n"
           "╚════════════════════════╝\n\n")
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
    txt += (f"Status: {'🟢 <b>ON</b>' if on else '🔴 <b>OFF</b>'}\n"
            f"⏳ Pending: <b>{total}</b>  (⭐ {prem} | 👤 {total - prem})\n\n"
            "⭐ Premium → accept + remove\n👤 Normal → sirf accept")
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton("🔴 OFF karo" if on else "🟢 ON karo", callback_data="acc_toggle"))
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

    if c.data == "acc_refresh":
        refresh_channels()
        show_panel(chat_id, msg_id)
    elif c.data == "acc_toggle":
        with LOCK:
            data["accept"] = not data["accept"]
            save_data()
        if data["accept"]:
            threading.Thread(target=process_pending, args=(chat_id,), daemon=True).start()
        show_panel(chat_id, msg_id)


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
