"""Telegram file store bot: manual UPI approval, combos, coupons.
Needs only `requests` (python-dotenv optional)."""
import base64
import html
import json
import os
import random
import re
import sqlite3
import string
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

def clean(value):
    return value.strip().strip("\"'").strip()


# tolerate stray spaces, quotes or lowercase in variable names and values
ENV = {k.strip().upper(): clean(v) for k, v in os.environ.items()}
TOKEN = ENV.get("BOT_TOKEN", "")
ADMIN_ID = int(ENV["ADMIN_ID"]) if ENV.get("ADMIN_ID", "").isdigit() else 0
STORE_NAME = os.getenv("STORE_NAME", "VAULTX STORE")
SUPPORT = os.getenv("SUPPORT", "@your_username")
FORCE_CHANNEL = os.getenv("FORCE_CHANNEL", "")  # e.g. @mychannel
QR_API = os.getenv("QR_API", "https://rosyyqrgenrator.vercel.app/qr")
DB_PATH = os.getenv("DB_PATH", "store.db")
EXPIRY = int(os.getenv("ORDER_EXPIRY_MIN", "15")) * 60
LINE = "━━━━━━━━━━━━━━"

# ---------------- small caps ----------------
_SMALL = str.maketrans(string.ascii_lowercase, "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ")
_KEEP = re.compile(r"(<code>.*?</code>|<[^>]+>|\{[^}]*\}|https?://\S+|@\w+|/\w+)")


def sc(text):
    """Small caps for fixed text; tags, commands, links and {values} stay as is."""
    parts = _KEEP.split(text)
    return "".join(p if i % 2 else p.lower().translate(_SMALL) for i, p in enumerate(parts))


def T(template, **values):
    safe = {k: html.escape(str(v)) for k, v in values.items()}
    return sc(template).format(**safe)


# ---------------- database ----------------
db = None


def init_db(path=DB_PATH):
    global db
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,
        name TEXT, descr TEXT, price INTEGER, ftype TEXT, file_id TEXT, parts TEXT,
        active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER, max_uses INTEGER);
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user_id INTEGER, item_id INTEGER,
        item_name TEXT, amount INTEGER, coupon TEXT, status TEXT, shot TEXT, utr TEXT,
        created INTEGER, payload TEXT);
    """)


def q(sql, *args):
    cur = db.execute(sql, args)
    db.commit()
    return cur


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def rows(sql, *args):
    return db.execute(sql, args).fetchall()


def setting(key, default=""):
    row = one("SELECT v FROM settings WHERE k=?", key)
    return row["v"] if row else default


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings VALUES(?,?)", key, value)


def get_item(item_id):
    return one("SELECT * FROM items WHERE id=? AND active=1", item_id)


def item_files(item):
    ids = [int(x) for x in item["parts"].split(",")] if item["kind"] == "combo" else [item["id"]]
    found = [get_item(i) for i in ids]
    if not all(found):
        return []
    return [[f["ftype"], f["file_id"], f["name"]] for f in found]


# ---------------- Telegram API ----------------
def api(method, files=None, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if "reply_markup" in params:
        params["reply_markup"] = json.dumps(params["reply_markup"])
    for _ in range(3):
        try:
            res = requests.post(url, data=params, files=files, timeout=70).json()
        except (requests.RequestException, ValueError) as e:
            # never print the URL: it contains the bot token
            print(method, "network error:", type(e).__name__)
            return None
        if res.get("ok"):
            return res["result"]
        if res.get("error_code") == 429:
            time.sleep(res["parameters"]["retry_after"] + 1)
            continue
        print(method, "failed:", res.get("description"))
        return None
    return None


def kb(*button_rows):
    return {"inline_keyboard": [
        [{"text": text, "callback_data": data} for text, data in row] for row in button_rows]}


def send(chat, text, markup=None):
    extra = {"reply_markup": markup} if markup else {}
    return api("sendMessage", chat_id=chat, text=text, parse_mode="HTML", **extra)


def send_file(chat, ftype, file_id, caption, protect=False):
    method = {"document": "sendDocument", "photo": "sendPhoto",
              "video": "sendVideo", "audio": "sendAudio"}[ftype]
    return api(method, chat_id=chat, caption=caption, parse_mode="HTML",
               protect_content="true" if protect else "false", **{ftype: file_id})


# ---------------- helpers ----------------
state = {}  # user_id -> {"step": ..., ...}


def money(paise):
    return str(paise // 100) if paise % 100 == 0 else f"{paise / 100:.2f}"


def parse_price(text):
    try:
        value = float(text.strip().lstrip("₹"))
    except ValueError:
        return None
    return round(value * 100) if 1 <= value <= 100000 else None


def is_admin(uid):
    return uid == ADMIN_ID


def joined(uid):
    if not FORCE_CHANNEL or is_admin(uid):
        return True
    member = api("getChatMember", chat_id=FORCE_CHANNEL, user_id=uid)
    return bool(member) and member.get("status") in ("creator", "administrator", "member")


def expire_orders():
    old = rows("SELECT id, user_id FROM orders WHERE status='pending' AND created<?",
               int(time.time()) - EXPIRY)
    for order in old:
        q("UPDATE orders SET status='expired' WHERE id=?", order["id"])
        if state.get(order["user_id"], {}).get("order") == order["id"]:
            state.pop(order["user_id"])
        send(order["user_id"], T("⌛ Order <code>{id}</code> expire ho gaya. Payment kar diya hai "
                                 "to support se baat karo: ", id=order["id"]) + support_html())


# ---------------- support contact ----------------
def parse_support(text):
    """@username, t.me link or numeric Telegram ID -> stored value, else None."""
    value = re.sub(r"^(https?://)?t\.me/", "", text.strip()).lstrip("@")
    if re.fullmatch(r"\d{5,15}", value):
        return value
    return "@" + value if re.fullmatch(r"[A-Za-z]\w{3,31}", value) else None


def support_html():
    value = setting("support", SUPPORT)
    if value.isdigit():
        return f'<a href="tg://user?id={value}">{sc("Owner")}</a>'
    return html.escape(value)


def save_support(uid, text):
    value = parse_support(text)
    if not value:
        send(uid, T("Galat ID. @username ya numeric ID bhejo."))
        return
    set_setting("support", value)
    state.pop(uid, None)
    send(uid, T("✅ Support ab: ") + support_html())


# ---------------- QR ----------------
def fetch_qr(name, upi, rupees):
    """Returns image bytes, or None. Handles image or JSON (url / base64) replies."""
    try:
        r = requests.get(QR_API, params={"name": name, "upi": upi, "amount": rupees}, timeout=20)
        r.raise_for_status()
        if r.headers.get("content-type", "").startswith("image/"):
            return r.content
        data = r.json()
        for key in ("qr", "qr_url", "qrUrl", "qrCode", "url", "image", "data"):
            value = data.get(key)
            if not isinstance(value, str):
                continue
            if value.startswith("data:image"):
                return base64.b64decode(value.split(",", 1)[1])
            if value.startswith("http"):
                img = requests.get(value, timeout=20)
                if img.headers.get("content-type", "").startswith("image/"):
                    return img.content
    except (requests.RequestException, ValueError, AttributeError) as e:
        print("QR API error:", e)
    return None


# ---------------- buyer screens ----------------
def home(uid):
    state.pop(uid, None)
    buttons = [[(sc("📂 Files"), "list:file"), (sc("🎁 Combo Offers"), "list:combo")],
               [(sc("🧾 My Purchases"), "mine"), (sc("💬 Support"), "support")]]
    if is_admin(uid):
        buttons.append([(sc("⚙️ Admin Panel"), "admin")])
    send(uid, f"<b>✦ {sc(html.escape(STORE_NAME))} ✦</b>\n{LINE}\n"
         + T("⚡ Premium files\n🔐 UPI payment\n📦 Approve hote hi delivery\n\nNiche se choose karo 👇"),
         kb(*buttons))


def show_list(uid, kind):
    items = rows("SELECT * FROM items WHERE kind=? AND active=1 ORDER BY id DESC LIMIT 50", kind)
    if not items:
        send(uid, T("Abhi kuch available nahi hai."), kb([(sc("🏠 Home"), "home")]))
        return
    buttons = [[(f"{i['name']} • ₹{money(i['price'])}", f"view:{i['id']}")] for i in items]
    send(uid, T("<b>Choose karo</b> 👇"), kb(*buttons, [(sc("🏠 Home"), "home")]))


def show_item(uid, item_id):
    item = get_item(item_id)
    if not item:
        send(uid, T("Ye item ab available nahi hai."))
        return
    text = f"<b>{html.escape(item['name'])}</b>\n{LINE}\n"
    if item["descr"]:
        text += html.escape(item["descr"]) + "\n\n"
    if item["kind"] == "combo":
        text += "".join(f"• {html.escape(f[2])}\n" for f in item_files(item)) + "\n"
    text += T("💰 Price: <b>₹{p}</b>", p=money(item["price"]))
    send(uid, text, kb([(sc("🛒 Buy Now"), f"buy:{item_id}")],
                       [(sc("🏷 Coupon Lagao"), f"coupon:{item_id}")],
                       [(sc("🏠 Home"), "home")]))


def coupon_percent(code):
    c = one("SELECT * FROM coupons WHERE code=?", code)
    if not c:
        return 0
    used = one("SELECT COUNT(*) n FROM orders WHERE coupon=? AND status IN "
               "('pending','review','approved')", code)["n"]
    return c["percent"] if used < c["max_uses"] else 0


def create_order(uid, item_id, coupon=""):
    item, upi = get_item(item_id), setting("upi")
    files = item_files(item) if item else []
    if not files:
        send(uid, T("Ye item ab available nahi hai."))
        return
    if not upi:
        send(uid, T("Payment abhi setup nahi hai. Thodi der baad try karo."))
        return
    expire_orders()
    # only one unpaid order per buyer
    q("UPDATE orders SET status='cancelled' WHERE user_id=? AND status='pending'", uid)
    percent = coupon_percent(coupon) if coupon else 0
    amount = max(100, round(item["price"] * (100 - percent) / 100))
    order_id = "RS" + "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    q("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?,?)", order_id, uid, item_id, item["name"],
      amount, coupon if percent else "", "pending", "", "", int(time.time()), json.dumps(files))
    payee = setting("payee", STORE_NAME)
    caption = (f"<b>✦ {sc('Payment Details')} ✦</b>\n{LINE}\n"
               + T("📦 File: <b>{n}</b>\n💰 Amount: <b>₹{a}</b>\n🏦 UPI: <code>{u}</code>\n"
                   "👤 Name: {p}\n🆔 Order: <code>{o}</code>\n⌛ Valid: {m} minute\n\n"
                   "QR scan karke exact amount pay karo, phir niche button dabao.",
                   n=item["name"], a=money(amount), u=upi, p=payee, o=order_id, m=EXPIRY // 60))
    markup = kb([(sc("✅ Maine Pay Kar Diya"), f"paid:{order_id}")],
                [(sc("❌ Cancel"), f"cancel:{order_id}")])
    image = fetch_qr(payee, upi, money(amount))
    sent = None
    if image:
        sent = api("sendPhoto", chat_id=uid, caption=caption, parse_mode="HTML",
                   reply_markup=markup, files={"photo": ("qr.png", image)})
    if not sent:
        send(uid, caption + "\n\n" + T("⚠️ QR load nahi hua, UPI ID par direct pay karo."), markup)


def my_purchases(uid):
    orders = rows("SELECT * FROM orders WHERE user_id=? AND status='approved' "
                  "ORDER BY created DESC LIMIT 30", uid)
    if not orders:
        send(uid, T("Abhi koi purchase nahi hai."), kb([(sc("🏠 Home"), "home")]))
        return
    buttons = [[(f"📥 {o['item_name']}", f"get:{o['id']}")] for o in orders]
    send(uid, T("<b>Your purchases</b>"), kb(*buttons, [(sc("🏠 Home"), "home")]))


def deliver(order):
    protect = setting("lock") == "on"
    ok = True
    for ftype, file_id, name in json.loads(order["payload"]):
        ok = bool(send_file(order["user_id"], ftype, file_id,
                            f"📦 <b>{html.escape(name)}</b>", protect)) and ok
    return ok


# ---------------- admin ----------------
def admin_panel(uid):
    state.pop(uid, None)
    send(uid, T("<b>⚙️ Admin Panel</b>\n\n"
                "UPI set: /setupi\nSupport ID: /setsupport\nCoupon: /addcoupon , /delcoupon\nMessage sabko: /broadcast\n"
                "Forward lock: <code>/lock on</code> ya <code>/lock off</code>\nBackup: /backup"),
         kb([(sc("➕ Add File"), "a:add"), (sc("🎁 Make Combo"), "a:combo")],
            [(sc("💰 Change Price"), "a:price"), (sc("🗑 Delete"), "a:delete")],
            [(sc("📊 Stats"), "a:stats"), (sc("⏳ Pending"), "a:pending")],
            [(sc("💬 Set Support"), "a:support")]))


def pick(uid, prefix, kinds=("file", "combo"), skip=None):
    items = [i for i in rows("SELECT * FROM items WHERE active=1 ORDER BY id DESC LIMIT 60")
             if i["kind"] in kinds and i["id"] != skip]
    if not items:
        send(uid, T("Koi item nahi mila."))
        return
    send(uid, T("Item choose karo 👇"),
         kb(*[[(f"{i['name']} • ₹{money(i['price'])}", f"{prefix}:{i['id']}")] for i in items]))


def review_card(order):
    caption = T("<b>🔔 New Payment</b>\n\n📦 {n}\n💰 ₹{a}\n🆔 <code>{o}</code>\n"
                "🔢 UTR: <code>{u}</code>\n👤 User: <code>{uid}</code>\n\n"
                "⚠️ Approve se pehle bank app me paisa check karo.",
                n=order["item_name"], a=money(order["amount"]), o=order["id"],
                u=order["utr"], uid=order["user_id"])
    api("sendPhoto", chat_id=ADMIN_ID, photo=order["shot"], caption=caption, parse_mode="HTML",
        reply_markup=kb([(sc("✅ Approve"), f"ok:{order['id']}"),
                         (sc("❌ Reject"), f"no:{order['id']}")]))


def admin_callback(uid, action, arg):
    if action == "admin":
        admin_panel(uid)
    elif action == "a" and arg == "add":
        state[uid] = {"step": "file"}
        send(uid, T("File, photo, video ya audio bhejo. Band karne ke liye /cancel"))
    elif action == "a" and arg == "support":
        state[uid] = {"step": "support"}
        send(uid, T("Owner ka @username ya numeric ID bhejo. /cancel se band."))
    elif action == "a" and arg == "combo":
        pick(uid, "c1", kinds=("file",))
    elif action == "a" and arg == "price":
        pick(uid, "price")
    elif action == "a" and arg == "delete":
        pick(uid, "del")
    elif action == "a" and arg == "stats":
        s = one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) t FROM orders WHERE status='approved'")
        day = one("SELECT COALESCE(SUM(amount),0) t FROM orders WHERE status='approved' "
                  "AND created>?", int(time.time()) - 86400)["t"]
        users = one("SELECT COUNT(*) n FROM users")["n"]
        send(uid, T("<b>📊 Stats</b>\n\n👥 Users: {u}\n🛒 Sales: {n}\n💰 Total: ₹{t}\n"
                    "🕐 Last 24h: ₹{d}", u=users, n=s["n"], t=money(s["t"]), d=money(day)))
    elif action == "a" and arg == "pending":
        waiting = rows("SELECT * FROM orders WHERE status='review' ORDER BY created LIMIT 20")
        if not waiting:
            send(uid, T("Koi pending payment nahi."))
        for order in waiting:
            review_card(order)
    elif action == "c1":
        state[uid] = {"step": "combo2", "first": int(arg)}
        pick(uid, "c2", kinds=("file",), skip=int(arg))
    elif action == "c2" and state.get(uid, {}).get("step") == "combo2":
        state[uid] = {"step": "combo_price", "parts": [state[uid]["first"], int(arg)]}
        send(uid, T("Combo ka price bhejo (₹):"))
    elif action == "price":
        state[uid] = {"step": "new_price", "item": int(arg)}
        send(uid, T("Naya price bhejo (₹):"))
    elif action == "del":
        q("UPDATE items SET active=0 WHERE id=?", int(arg))
        for combo in rows("SELECT * FROM items WHERE kind='combo' AND active=1"):
            if arg in combo["parts"].split(","):
                q("UPDATE items SET active=0 WHERE id=?", combo["id"])
        send(uid, T("🗑 Delete ho gaya."))
    elif action in ("ok", "no"):
        new_status = "approved" if action == "ok" else "rejected"
        changed = q("UPDATE orders SET status=? WHERE id=? AND status='review'",
                    new_status, arg).rowcount
        if not changed:
            send(uid, T("Is order par action pehle hi ho chuka hai."))
            return
        order = one("SELECT * FROM orders WHERE id=?", arg)
        if action == "ok":
            send(order["user_id"], T("✅ <b>Payment approved!</b> Ye rahi aapki file 👇"))
            if deliver(order):
                send(uid, T("✅ <code>{o}</code> approve aur deliver ho gaya.", o=arg))
            else:
                send(uid, T("⚠️ <code>{o}</code> approve hua par file nahi gayi. Buyer "
                            "My Purchases se le sakta hai.", o=arg))
        else:
            send(order["user_id"], T("❌ Order <code>{o}</code> reject hua. Sahi payment kiya hai "
                                     "to support: ", o=arg) + support_html())
            send(uid, T("❌ <code>{o}</code> reject ho gaya.", o=arg))


def admin_command(uid, cmd, args):
    if cmd == "/admin":
        admin_panel(uid)
    elif cmd in ("/addfile", "/combo", "/setprice", "/delete", "/stats"):
        arg = {"/addfile": "add", "/combo": "combo", "/setprice": "price",
               "/delete": "delete", "/stats": "stats"}[cmd]
        admin_callback(uid, "a", arg)
    elif cmd == "/setsupport":
        if args:
            save_support(uid, args[0])
        else:
            admin_callback(uid, "a", "support")
    elif cmd == "/setupi":
        if len(args) < 2 or "@" not in args[0]:
            send(uid, T("Aise likho: <code>/setupi rahul@ybl Rahul Kumar</code>"))
            return
        set_setting("upi", args[0])
        set_setting("payee", " ".join(args[1:]))
        send(uid, T("✅ UPI set: <code>{u}</code>", u=args[0]))
    elif cmd == "/addcoupon":
        try:
            code, percent, uses = args[0].upper(), int(args[1]), int(args[2])
            assert 1 <= percent <= 90 and uses > 0
        except (IndexError, ValueError, AssertionError):
            send(uid, T("Aise likho: <code>/addcoupon SAVE10 10 50</code> (code, % off, kitni baar)"))
            return
        q("INSERT OR REPLACE INTO coupons VALUES(?,?,?)", code, percent, uses)
        send(uid, T("✅ Coupon <code>{c}</code> ban gaya.", c=code))
    elif cmd == "/delcoupon" and args:
        q("DELETE FROM coupons WHERE code=?", args[0].upper())
        send(uid, T("Coupon hata diya."))
    elif cmd == "/lock" and args and args[0] in ("on", "off"):
        set_setting("lock", args[0])
        send(uid, T("Forward lock: <code>{v}</code>", v=args[0]))
    elif cmd == "/broadcast":
        state[uid] = {"step": "broadcast"}
        send(uid, T("Jo message sabko bhejna hai wo bhejo. /cancel se band."))
    elif cmd == "/backup":
        with open(DB_PATH, "rb") as f:
            api("sendDocument", chat_id=uid, files={"document": ("store.db", f.read())})
    else:
        send(uid, T("Command samajh nahi aaya. /admin dekho."))


# ---------------- update handling ----------------
def file_of(msg):
    for kind in ("document", "video", "audio"):
        if kind in msg:
            return kind, msg[kind]["file_id"]
    if "photo" in msg:
        return "photo", msg["photo"][-1]["file_id"]
    return None, None


def add_item(uid, st, descr):
    q("INSERT INTO items(kind,name,descr,price,ftype,file_id,parts) VALUES('file',?,?,?,?,?,'')",
      st["name"], descr, st["price"], st["ftype"], st["file_id"])
    state.pop(uid, None)
    send(uid, T("✅ <b>{n}</b> add ho gaya, price ₹{p}", n=st["name"], p=money(st["price"])))
    admin_panel(uid)


def handle_step(uid, msg, text):
    st = state[uid]
    step = st["step"]
    if step == "coupon":
        code, item_id = text.upper(), st["item"]
        state.pop(uid)
        if not coupon_percent(code):
            send(uid, T("❌ Coupon galat hai ya khatam ho gaya."))
            show_item(uid, item_id)
        else:
            create_order(uid, item_id, code)
    elif step == "shot":
        if "photo" not in msg:
            send(uid, T("Payment ka screenshot photo me bhejo. /cancel se band."))
            return
        st.update(step="utr", shot=msg["photo"][-1]["file_id"])
        send(uid, T("Ab 12 digit ka UTR / UPI Ref number bhejo."))
    elif step == "utr":
        if not re.fullmatch(r"\d{12}", text):
            send(uid, T("UTR 12 digit ka number hota hai. Dobara bhejo."))
            return
        expire_orders()
        if one("SELECT 1 FROM orders WHERE utr=? AND status IN ('review','approved')", text):
            send(uid, T("❌ Ye UTR pehle use ho chuka hai."))
            return
        changed = q("UPDATE orders SET status='review', shot=?, utr=? WHERE id=? AND user_id=? "
                    "AND status='pending'", st["shot"], text, st["order"], uid).rowcount
        order_id = st["order"]
        state.pop(uid, None)
        if not changed:
            send(uid, T("Ye order ab active nahi hai. Support se baat karo."))
            return
        send(uid, T("⏳ Payment check ho rahi hai. Approve hote hi file mil jayegi."))
        review_card(one("SELECT * FROM orders WHERE id=?", order_id))
    elif not is_admin(uid):
        state.pop(uid)
    elif step == "file":
        ftype, file_id = file_of(msg)
        if not file_id:
            send(uid, T("Ye file nahi hai. File bhejo."))
            return
        st.update(step="name", ftype=ftype, file_id=file_id)
        send(uid, T("File ka naam bhejo:"))
    elif step == "name":
        if not 1 <= len(text) <= 60:
            send(uid, T("Naam 1 se 60 letter ka rakho."))
            return
        st.update(step="price", name=text)
        send(uid, T("Price bhejo (₹):"))
    elif step in ("price", "new_price", "combo_price"):
        price = parse_price(text)
        if price is None:
            send(uid, T("Sirf number bhejo, 1 se 100000 tak."))
            return
        if step == "price":
            st.update(step="descr", price=price)
            send(uid, T("Details bhejo, ya /skip"))
        elif step == "new_price":
            q("UPDATE items SET price=? WHERE id=?", price, st["item"])
            state.pop(uid)
            send(uid, T("✅ Price ab ₹{p}", p=money(price)))
        else:
            parts = [get_item(i) for i in st["parts"]]
            state.pop(uid)
            if not all(parts):
                send(uid, T("File delete ho chuki hai, dobara banao."))
                return
            name = "🎁 " + " + ".join(p["name"] for p in parts)
            q("INSERT INTO items(kind,name,descr,price,parts) VALUES('combo',?,'',?,?)",
              name[:100], price, ",".join(str(p["id"]) for p in parts))
            send(uid, T("✅ Combo ban gaya: <b>{n}</b> ₹{p}", n=name[:100], p=money(price)))
    elif step == "descr":
        add_item(uid, st, "" if text == "/skip" else text[:500])
    elif step == "support":
        save_support(uid, text)
    elif step == "broadcast":
        state.pop(uid)
        count = 0
        for user in rows("SELECT id FROM users"):
            if api("copyMessage", chat_id=user["id"], from_chat_id=uid,
                   message_id=msg["message_id"]):
                count += 1
            time.sleep(0.05)
        send(uid, T("📢 {c} users ko bhej diya.", c=count))


def on_message(msg):
    if msg["chat"]["type"] != "private":
        return
    uid = msg["from"]["id"]
    text = msg.get("text", "").strip()
    q("INSERT OR IGNORE INTO users VALUES(?)", uid)
    command = text.split()[0].split("@")[0] if text.startswith("/") else ""
    if command == "/cancel":
        state.pop(uid, None)
    if not joined(uid):
        link = "https://t.me/" + FORCE_CHANNEL.lstrip("@")
        send(uid, T("Pehle channel join karo, phir /start bhejo:\n") + html.escape(link))
        return
    if command in ("/start", "/cancel"):
        home(uid)
    elif command and command != "/skip":
        state.pop(uid, None)
        if is_admin(uid):
            admin_command(uid, command, text.split()[1:])
        else:
            home(uid)
    elif uid in state:
        handle_step(uid, msg, text)
    else:
        home(uid)


def on_callback(cb):
    uid = cb["from"]["id"]
    api("answerCallbackQuery", callback_query_id=cb["id"])
    action, _, arg = cb.get("data", "").partition(":")
    if action in ("admin", "a", "c1", "c2", "price", "del", "ok", "no"):
        if is_admin(uid):
            admin_callback(uid, action, arg)
        return
    q("INSERT OR IGNORE INTO users VALUES(?)", uid)
    if not joined(uid):
        send(uid, T("Pehle channel join karo, phir /start bhejo."))
    elif action == "home":
        home(uid)
    elif action == "list":
        show_list(uid, arg)
    elif action == "view":
        show_item(uid, int(arg))
    elif action == "buy":
        state.pop(uid, None)
        create_order(uid, int(arg))
    elif action == "coupon":
        state[uid] = {"step": "coupon", "item": int(arg)}
        send(uid, T("Coupon code bhejo:"))
    elif action == "paid":
        expire_orders()
        if one("SELECT 1 FROM orders WHERE id=? AND user_id=? AND status='pending'", arg, uid):
            state[uid] = {"step": "shot", "order": arg}
            send(uid, T("📸 Payment ka screenshot bhejo."))
        else:
            send(uid, T("Ye order ab active nahi hai."))
    elif action == "cancel":
        q("UPDATE orders SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'",
          arg, uid)
        state.pop(uid, None)
        send(uid, T("Order cancel ho gaya."))
    elif action == "mine":
        my_purchases(uid)
    elif action == "get":
        order = one("SELECT * FROM orders WHERE id=? AND user_id=? AND status='approved'", arg, uid)
        if order:
            deliver(order)
    elif action == "support":
        send(uid, T("💬 Support: ") + support_html(), kb([(sc("🏠 Home"), "home")]))


def handle(update):
    if "message" in update:
        on_message(update["message"])
    elif "callback_query" in update:
        on_callback(update["callback_query"])


# ---------------- run ----------------
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


def main():
    if not TOKEN or not ADMIN_ID:
        # names only, never values
        found = [k for k in os.environ if any(w in k.upper() for w in ("BOT", "TOKEN", "ADMIN"))]
        problems = []
        if not TOKEN:
            problems.append("BOT_TOKEN missing/khali")
        if not ADMIN_ID:
            problems.append("ADMIN_ID missing, ya sirf number nahi hai")
        raise SystemExit(f"{', '.join(problems)}. Environment me ye naam mile: {found}")
    init_db()
    if os.getenv("PORT"):  # Render web service needs an open port
        server = HTTPServer(("0.0.0.0", int(os.getenv("PORT"))), Health)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    print("Bot running...")
    offset = 0
    while True:
        updates = api("getUpdates", offset=offset, timeout=50)
        if updates is None:
            time.sleep(5)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                handle(update)
            except Exception as e:  # one bad update must not stop the bot
                print("update error:", type(e).__name__, e)
        expire_orders()


if __name__ == "__main__":
    main()
