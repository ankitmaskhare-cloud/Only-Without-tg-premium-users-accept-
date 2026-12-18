import os, time, threading
import telebot
from flask import Flask
from telebot.apihelper import ApiTelegramException

# ================= CONFIG =================
# Test token. Testing ke baad BotFather me /revoke kar dena
# aur Render me BOT_TOKEN env variable use karna.
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9159175367:AAFy-buwm_eysOxqLy_Lkfd4OUWS_5YV2lc")

# Admin IDs: Render env me ADMIN_IDS="123,456" ya yahan likho.
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_IDS", "8498419947").split(",") if x.strip()]

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
app = Flask(__name__)

ACCEPT_ON = False
LOCK = threading.Lock()
pending = {}  # {chat_id: {user_id: is_premium}}


@app.route("/")
def home():
    return "Bot is running"


def is_admin(uid):
    return uid in ADMIN_IDS


def safe(fn, *a, **kw):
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
                print("TG error:", e)
                return None
        except Exception as e:
            print("Error:", e)
            return None
    return None


def send_welcome(user_id):
    # Yahan apna purana welcome content bhejne wala code daal do
    pass


def handle_user(chat_id, user_id, is_premium):
    ok = safe(bot.approve_chat_join_request, chat_id, user_id)
    if ok is None:
        return False
    if is_premium:
        time.sleep(0.5)
        safe(bot.ban_chat_member, chat_id, user_id)
        safe(bot.unban_chat_member, chat_id, user_id, only_if_banned=True)
    return True


@bot.chat_join_request_handler()
def on_join_request(req):
    chat_id = req.chat.id
    user = req.from_user
    prem = bool(getattr(user, "is_premium", False))
    print(user.id, user.first_name, "PREMIUM:", prem, "| ACCEPT_ON:", ACCEPT_ON)
    with LOCK:
        if not ACCEPT_ON:
            pending.setdefault(chat_id, {})[user.id] = prem
            return
    handle_user(chat_id, user.id, prem)


def process_pending(notify_to=None):
    done = removed = 0
    with LOCK:
        batch = {c: dict(u) for c, u in pending.items()}
    for c, users in batch.items():
        for uid, prem in users.items():
            if not ACCEPT_ON:
                break
            if handle_user(c, uid, prem):
                done += 1
                removed += int(prem)
                with LOCK:
                    pending.get(c, {}).pop(uid, None)
            time.sleep(0.1)
    if notify_to:
        left = sum(len(v) for v in pending.values())
        safe(bot.send_message, notify_to,
             f"✅ Done\nAccepted: {done}\nPremium removed: {removed}\nBaaki pending: {left}")


@bot.message_handler(commands=["start"])
def start(m):
    if is_admin(m.from_user.id):
        bot.reply_to(m,
            "👋 Admin panel\n\n"
            "/accept_on - Accept system ON\n"
            "/accept_off - Accept system OFF\n"
            "/pending - Pending status\n"
            "/id - Apni ID dekho")
    else:
        bot.reply_to(m, "👋 Hello! Ye bot channel join requests handle karta hai.")


@bot.message_handler(commands=["id"])
def my_id(m):
    bot.reply_to(m, f"Your ID: {m.from_user.id}")


@bot.message_handler(commands=["accept_on"])
def accept_on(m):
    global ACCEPT_ON
    if not is_admin(m.from_user.id):
        return
    ACCEPT_ON = True
    n = sum(len(v) for v in pending.values())
    bot.reply_to(m, f"🟢 Accept ON\nPending process ho rahi hain: {n}")
    threading.Thread(target=process_pending, kwargs={"notify_to": m.chat.id}, daemon=True).start()


@bot.message_handler(commands=["accept_off"])
def accept_off(m):
    global ACCEPT_ON
    if not is_admin(m.from_user.id):
        return
    ACCEPT_ON = False
    bot.reply_to(m, "🔴 Accept OFF\nRequests ab sirf pending me save hongi.")


@bot.message_handler(commands=["pending"])
def pending_cmd(m):
    if not is_admin(m.from_user.id):
        return
    total = sum(len(v) for v in pending.values())
    prem = sum(1 for v in pending.values() for p in v.values() if p)
    status = "ON 🟢" if ACCEPT_ON else "OFF 🔴"
    bot.reply_to(m, f"Accept: {status}\n⏳ Pending: {total}\n⭐ Premium: {prem}\n👤 Normal: {total - prem}")


def run_flask():
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))


if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    bot.infinity_polling(
        allowed_updates=["message", "callback_query", "chat_join_request"],
        skip_pending=False,
    )
