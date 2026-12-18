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

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
LOCK = threading.RLock()

DEFAULT_DATA = {
    "channels": {},   # {chat_id: {title, can_invite, can_ban}}
    "accept": {},     # {chat_id: True/False}
    "pending": {},    # {chat_id: {user_id: is_premium}}
}


def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            for k, v in DEFAULT_DATA.items():
                d.setdefault(k, type(v)())
            return d
        except Exception as e:
            logger.error("load_data: %s", e)
    return {k: type(v)() for k, v in DEFAULT_DATA.items()}


def save_data():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error("save_data: %s", e)


data = load_data()
states: dict = {}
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
# CHANNEL REGISTRY (bot khud track karta hai kahan admin hai)
# ═════════════════════════════════════════════
def set_channel(cid: int, title, can_invite, can_ban):
    key = str(cid)
    with LOCK:
        ch = data["channels"].setdefault(key, {})
        if title:
            ch["title"] = title
        ch.setdefault("title", key)
        ch["can_invite"] = can_invite
        ch["can_ban"] = can_ban
        data["accept"].setdefault(key, False)
        save_data()


def touch_channel(chat):
    key = str(chat.id)
    if key not in data["channels"]:
        set_channel(chat.id, chat.title, None, None)
    elif chat.title and data["channels"][key].get("title") != chat.title:
        data["channels"][key]["title"] = chat.title
        save_data()


def remove_channel(cid):
    key = str(cid)
    with LOCK:
        data["channels"].pop(key, None)
        data["accept"].pop(key, None)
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


def add_channel_by_id(cid: int):
    try:
        chat = bot.get_chat(cid)
        cm = bot.get_chat_member(cid, get_bot_id())
    except Exception as e:
        return None, f"Channel nahi mila ya bot wahan nahi hai ({e})"
    if cm.status != "administrator":
        return None, "Bot is channel me admin nahi hai"
    set_channel(chat.id, chat.title,
                bool(getattr(cm, "can_invite_users", False)),
                bool(getattr(cm, "can_restrict_members", False)))
    return chat, None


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
        note = f"✅ Bot admin bana: <b>{name}</b>"
        if not (ci and cb_):
            note += "\n⚠️ Invite Users aur Ban Users permission dono do, warna accept/remove fail hoga."
    elif new.status in ("left", "kicked", "member", "restricted"):
        remove_channel(chat.id)
        note = f"❌ Bot admin nahi raha: <b>{name}</b>"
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


def pending_counts(key: str):
    p = data["pending"].get(key, {})
    return len(p), sum(1 for v in p.values() if v)


def handle_user(chat_id: int, uid: int, prem: bool) -> bool:
    ok = tg_call(bot.approve_chat_join_request, chat_id, uid)
    if ok is None:
        return False
    if prem:
        time.sleep(0.5)
        tg_call(bot.ban_chat_member, chat_id, uid)
        tg_call(bot.unban_chat_member, chat_id, uid, only_if_banned=True)
    return True


def process_pending(chat_id: int, notify_to=None):
    key = str(chat_id)
    with LOCK:
        if key in processing:
            return
        processing.add(key)
        batch = dict(data["pending"].get(key, {}))
    done = removed = failed = 0
    try:
        for suid, prem in batch.items():
            if not data["accept"].get(key):
                break
            if handle_user(chat_id, int(suid), prem):
                done += 1
                removed += int(prem)
            else:
                failed += 1
            with LOCK:
                data["pending"].get(key, {}).pop(suid, None)
            time.sleep(0.1)
    finally:
        with LOCK:
            processing.discard(key)
            save_data()
    if notify_to and batch:
        title = html.escape(data["channels"].get(key, {}).get("title", key))
        try:
            bot.send_message(
                notify_to,
                f"✅ <b>{title}</b>\n\n"
                f"Accepted: <b>{done}</b>\n"
                f"⭐ Premium removed: <b>{removed}</b>\n"
                f"Failed/expired: <b>{failed}</b>\n"
                f"Baaki pending: <b>{pending_counts(key)[0]}</b>",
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
    if data["accept"].get(str(cid)):
        handle_user(cid, uid, prem)
    else:
        add_pending(cid, uid, prem)


# ═════════════════════════════════════════════
# PANEL
# ═════════════════════════════════════════════
def cancel_kb():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("❌ Cancel", callback_data="cancel"))
    return kb


def show_panel(chat_id: int, msg_id: int = None):
    chans = data["channels"]
    txt = ("╔════════════════════════╗\n"
           "║  ✅ <b>ACCEPT SYSTEM</b>  ║\n"
           "╚════════════════════════╝\n\n")
    kb = types.InlineKeyboardMarkup(row_width=1)
    warn = False
    if not chans:
        txt += ("<i>Abhi koi channel nahi mila.</i>\n\n"
                "Bot ko channel me admin banao ya ➕ se channel ID do.")
    else:
        txt += "⭐ Premium → accept + remove\n👤 Normal → sirf accept\n\n"
        for key, ch in chans.items():
            on = data["accept"].get(key, False)
            total, prem = pending_counts(key)
            title = ch.get("title", key)
            bad = ch.get("can_invite") is False or ch.get("can_ban") is False
            warn = warn or bad
            txt += (f"{'🟢' if on else '🔴'} <b>{html.escape(title)}</b>{' ⚠️' if bad else ''}\n"
                    f"   ⏳ Pending: {total} (⭐ {prem})\n")
            kb.add(types.InlineKeyboardButton(
                f"{'🔴 OFF karo' if on else '🟢 ON karo'} • {title[:22]}",
                callback_data=f"acc_t_{key}"))
        if warn:
            txt += "\n⚠️ = Invite Users ya Ban Users permission missing"
    kb.row(types.InlineKeyboardButton("➕ Add Channel", callback_data="acc_add"),
           types.InlineKeyboardButton("🔄 Refresh", callback_data="acc_refresh"))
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
        states.pop(m.from_user.id, None)
        show_panel(m.chat.id)
    else:
        bot.reply_to(m, "👋 Hello! Ye bot channel join requests handle karta hai.")


@bot.message_handler(commands=["id"])
def cmd_id(m: types.Message):
    bot.reply_to(m, f"Your ID: {m.from_user.id}")


@bot.callback_query_handler(func=lambda c: True)
def on_callback(c: types.CallbackQuery):
    uid = c.from_user.id
    if not is_admin(uid):
        bot.answer_callback_query(c.id, "❌ sirf admin", show_alert=True)
        return
    cb = c.data
    chat_id = c.message.chat.id
    msg_id = c.message.message_id
    bot.answer_callback_query(c.id)

    if cb == "cancel":
        states.pop(uid, None)
        show_panel(chat_id, msg_id)
        return

    if cb == "acc_refresh":
        refresh_channels()
        show_panel(chat_id, msg_id)
        return

    if cb == "acc_add":
        states[uid] = {"mode": "acc_add"}
        txt = ("➕ <b>Channel Add</b>\n\nChannel ki ID bhejein "
               "(jaise <code>-1001234567890</code>).\nBot us channel me admin hona chahiye.")
        try:
            bot.edit_message_text(txt, chat_id, msg_id, parse_mode="HTML", reply_markup=cancel_kb())
        except Exception:
            bot.send_message(chat_id, txt, parse_mode="HTML", reply_markup=cancel_kb())
        return

    if cb.startswith("acc_t_"):
        key = cb[len("acc_t_"):]
        if key in data["channels"]:
            new_state = not data["accept"].get(key, False)
            with LOCK:
                data["accept"][key] = new_state
                save_data()
            if new_state:
                threading.Thread(target=process_pending, args=(int(key), chat_id), daemon=True).start()
        show_panel(chat_id, msg_id)
        return


@bot.message_handler(func=lambda m: is_admin(m.from_user.id) and states.get(m.from_user.id, {}).get("mode") == "acc_add")
def admin_add_channel(m: types.Message):
    try:
        cid = int((m.text or "").strip())
    except ValueError:
        bot.reply_to(m, "❌ Channel ID number honi chahiye (jaise -1001234567890)")
        return
    _, err = add_channel_by_id(cid)
    if err:
        bot.reply_to(m, f"❌ {err}")
        return
    states.pop(m.from_user.id, None)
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
