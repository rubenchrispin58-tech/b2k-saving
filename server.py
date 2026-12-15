import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("b2k_pay_server")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "10000"))
ADMIN_PIN = os.getenv("ADMIN_PIN", "b2k 2001").strip().lower()
MERCHANT_NATCASH = "+509 4352-8461"
TELEGRAM_ADMIN_URL = "https://t.me/b2k_pay"
AUTO_VIP_THRESHOLD = 1000.0

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "b2k_pay.db"
HTML_PATH = BASE_DIR / "webapp" / "index.html"

bot: Bot | None = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()

# État conversationnel par chat_id pour l'assistant admin (/quiz, /tache, /vip, /setphoto)
ADMIN_WIZARDS: dict[int, dict] = {}


# ───────────────────────────── Base de Données SQLite ─────────────────────────────
def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT UNIQUE NOT NULL,
                pw_hash TEXT NOT NULL,
                session_token TEXT UNIQUE,
                balance REAL DEFAULT 0,
                pending REAL DEFAULT 0,
                missions_earned REAL DEFAULT 0,
                active_task_locked INTEGER DEFAULT 0,
                quiz_answered_id TEXT DEFAULT '',
                special_offer TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                label TEXT NOT NULL,
                amount REAL NOT NULL,
                ref TEXT NOT NULL,
                status TEXT NOT NULL,
                meta TEXT DEFAULT '{}',
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS site_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                reward REAL NOT NULL,
                link TEXT NOT NULL,
                photo_b64 TEXT DEFAULT '',
                active INTEGER DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS vip_packs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                item_name TEXT NOT NULL,
                cost REAL NOT NULL,
                profit REAL NOT NULL,
                total_return REAL NOT NULL,
                photo_b64 TEXT DEFAULT '',
                active INTEGER DEFAULT 1
            );
            """
        )

        u_cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "special_offer" not in u_cols:
            conn.execute("ALTER TABLE users ADD COLUMN special_offer TEXT DEFAULT ''")

        t_cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        if "photo_b64" not in t_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN photo_b64 TEXT DEFAULT ''")

        defaults = {
            "announcement": "Bienvenue sur B2K Pay — Dépôts NatCash avec transcode & photo · Retraits min. 500 HTG (~2h).",
            "merchant_natcash": MERCHANT_NATCASH,
            "telegram_url": TELEGRAM_ADMIN_URL,
            "admin_chat_id": "",
            "quiz": json.dumps(
                {
                    "id": "q1",
                    "question": "Quel est le montant minimum requis pour demander un retrait sur B2K Pay ?",
                    "options": ["100 HTG", "250 HTG", "500 HTG", "1 000 HTG"],
                    "correctIndex": 2,
                    "reward": 15,
                },
                ensure_ascii=False,
            ),
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO site_config (key, value) VALUES (?, ?)", (k, v))

        if conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO tasks (title, description, reward, link, photo_b64) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        "S'abonner à une chaîne YouTube partenaire",
                        "Ouvrez le lien YouTube, abonnez-vous puis envoyez votre capture photo.",
                        15,
                        "https://youtube.com",
                        "",
                    ),
                    (
                        "Suivre la vidéo / compte TikTok",
                        "Ouvrez le lien TikTok, suivez / likez puis envoyez votre capture photo.",
                        20,
                        "https://www.tiktok.com",
                        "",
                    ),
                ],
            )

        if conn.execute("SELECT COUNT(*) FROM vip_packs").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO vip_packs (name, item_name, cost, profit, total_return, photo_b64) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        "Pack VIP Starter",
                        "Montre Rolex Partner",
                        500,
                        300,
                        800,
                        "",
                    ),
                    (
                        "Pack VIP Clavier",
                        "Mini clavier 800 HTG",
                        800,
                        250,
                        1050,
                        "",
                    ),
                ],
            )


def get_cfg(key: str, default: str = "") -> str:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM site_config WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_cfg(key: str, value: str):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO site_config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def sync_auto_vip_offer(conn: sqlite3.Connection, uid: int):
    row = conn.execute("SELECT balance, special_offer FROM users WHERE id = ?", (uid,)).fetchone()
    if not row:
        return
    if float(row["balance"]) >= AUTO_VIP_THRESHOLD and not (row["special_offer"] or "").strip():
        offer_text = "Offre VIP automatique : investissez 1 250 HTG et recevez 2 800 HTG après validation."
        conn.execute("UPDATE users SET special_offer = ? WHERE id = ?", (offer_text, uid))


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected = stored.split("$", 1)
        check = hash_password(password, salt).split("$", 1)[1]
        return hmac.compare_digest(check, expected)
    except Exception:
        return False


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("509") and len(digits) == 11:
        digits = digits[3:]
    return digits


def serialize_user(conn: sqlite3.Connection, user_row: sqlite3.Row) -> dict:
    txs = conn.execute(
        "SELECT id, tx_type, label, amount, ref, status, created_at FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 40",
        (user_row["id"],),
    ).fetchall()
    return {
        "id": user_row["id"],
        "name": user_row["name"],
        "phone": "+509 " + user_row["phone"],
        "token": user_row["session_token"],
        "balance": round(float(user_row["balance"]), 2),
        "pending": round(float(user_row["pending"]), 2),
        "missionsEarned": round(float(user_row["missions_earned"]), 2),
        "activeTaskLocked": bool(user_row["active_task_locked"]),
        "quizAnsweredId": user_row["quiz_answered_id"] or "",
        "specialOffer": user_row["special_offer"] or "",
        "transactions": [
            {
                "id": r["id"],
                "type": r["tx_type"],
                "label": r["label"],
                "amount": r["amount"],
                "ref": r["ref"],
                "status": r["status"],
                "date": time.strftime("%d/%m/%Y %H:%M", time.localtime(int(r["created_at"]))),
            }
            for r in txs
        ],
    }


def user_by_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    if not token:
        return None
    return conn.execute("SELECT * FROM users WHERE session_token = ?", (token,)).fetchone()


# ───────────────────────────── Notifications Admin Telegram ─────────────────────────────
async def notify_admin(text: str, tx_id: int | None = None, photo_bytes: bytes | None = None, filename: str = "preuve.jpg"):
    if not bot:
        return
    admin_chat = get_cfg("admin_chat_id", "").strip()
    if not admin_chat:
        log.warning("Aucun admin connecté. Envoie '/admin b2k 2001' sur Telegram.")
        return

    kb = None
    if tx_id is not None:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Approuver", callback_data=f"adm:ok:{tx_id}"),
                    InlineKeyboardButton(text="❌ Refuser", callback_data=f"adm:no:{tx_id}"),
                ]
            ]
        )
    try:
        chat_id = int(admin_chat)
        if photo_bytes:
            file_obj = BufferedInputFile(photo_bytes, filename=filename)
            await bot.send_photo(chat_id=chat_id, photo=file_obj, caption=text[:1020], reply_markup=kb)
        else:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
    except Exception as exc:
        log.warning("Erreur envoi notification admin : %s", exc)


# ───────────────────────────── Routes API & Web ─────────────────────────────
async def handle_index(request: web.Request):
    if HTML_PATH.exists():
        return web.FileResponse(HTML_PATH)
    return web.Response(text="B2K Pay Active", content_type="text/plain")


async def handle_health(request: web.Request):
    return web.Response(text="OK", status=200)


async def api_state(request: web.Request):
    with get_db() as conn:
        t_rows = conn.execute("SELECT id, title, description, reward, link, photo_b64 FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
        v_rows = conn.execute("SELECT id, name, item_name, cost, profit, total_return, photo_b64 FROM vip_packs WHERE active = 1 ORDER BY id ASC").fetchall()

        tasks = [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "desc": r["description"],
                "reward": r["reward"],
                "link": r["link"],
                "photo": r["photo_b64"] or "",
            }
            for r in t_rows
        ]
        packs = [
            {
                "id": str(r["id"]),
                "name": r["name"],
                "itemName": r["item_name"],
                "cost": r["cost"],
                "profit": r["profit"],
                "totalReturn": r["total_return"],
                "photo": r["photo_b64"] or "",
            }
            for r in v_rows
        ]

    raw_quiz = get_cfg("quiz", "")
    quiz_data = json.loads(raw_quiz) if raw_quiz else None

    return web.json_response(
        {
            "announcement": get_cfg("announcement"),
            "merchantNatcash": get_cfg("merchant_natcash", MERCHANT_NATCASH),
            "telegramUrl": get_cfg("telegram_url", TELEGRAM_ADMIN_URL),
            "quiz": quiz_data,
            "tasks": tasks,
            "packs": packs,
        }
    )


async def api_register(request: web.Request):
    data = await request.json()
    name = (data.get("name") or "").strip()
    phone = normalize_phone(data.get("phone") or "")
    password = (data.get("password") or "").strip()

    if len(name) < 2 or len(phone) != 8 or len(password) < 4:
        return web.json_response(
            {"ok": False, "error": "Entrez un nom, un numéro NatCash à 8 chiffres et un mot de passe (min. 4 caractères)."},
            status=400,
        )

    token = secrets.token_urlsafe(32)
    pw_hash = hash_password(password)
    now = int(time.time())

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO users (name, phone, pw_hash, session_token, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, phone, pw_hash, token, now),
            )
            user = conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
            payload = serialize_user(conn, user)
    except sqlite3.IntegrityError:
        return web.json_response(
            {"ok": False, "error": "Ce numéro NatCash est déjà enregistré. Connectez-vous."},
            status=409,
        )

    await notify_admin(f"🆕 #{name} a créé un compte B2K Pay\n• NatCash : +509 {phone}")
    return web.json_response({"ok": True, "user": payload})


async def api_login(request: web.Request):
    data = await request.json()
    phone = normalize_phone(data.get("phone") or "")
    password = (data.get("password") or "").strip()

    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
        if not user or not verify_password(password, user["pw_hash"]):
            return web.json_response({"ok": False, "error": "Numéro NatCash ou mot de passe incorrect."}, status=401)

        sync_auto_vip_offer(conn, user["id"])
        new_token = secrets.token_urlsafe(32)
        conn.execute("UPDATE users SET session_token = ? WHERE id = ?", (new_token, user["id"]))
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        payload = serialize_user(conn, user)

    return web.json_response({"ok": True, "user": payload})


async def api_me(request: web.Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    with get_db() as conn:
        user = user_by_token(conn, token)
        if not user:
            return web.json_response({"ok": False, "error": "Session expirée"}, status=401)
        sync_auto_vip_offer(conn, user["id"])
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        return web.json_response({"ok": True, "user": serialize_user(conn, user)})


async def api_submit(request: web.Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    photo_bytes: bytes | None = None
    photo_name: str = "preuve.jpg"

    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        fields: dict[str, str] = {}
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.filename:
                raw_bytes = await part.read(decode=False)
                if raw_bytes:
                    photo_bytes = raw_bytes
                    photo_name = part.filename
            else:
                fields[part.name] = (await part.text()).strip()
        data = fields
    else:
        data = await request.json()

    op_type = (data.get("type") or "").strip()
    now = int(time.time())

    with get_db() as conn:
        user = user_by_token(conn, token)
        if not user:
            return web.json_response({"ok": False, "error": "Veuillez vous connecter d'abord."}, status=401)

        uid = user["id"]

        if op_type == "quiz":
            raw_quiz = get_cfg("quiz", "")
            if not raw_quiz:
                return web.json_response({"ok": False, "error": "Aucun quiz actif pour le moment."}, status=400)
            quiz = json.loads(raw_quiz)
            if user["quiz_answered_id"] == quiz["id"]:
                return web.json_response({"ok": False, "error": "Vous avez déjà répondu à ce quiz."}, status=400)
            chosen = int(data.get("selectedIndex", -1))
            conn.execute("UPDATE users SET quiz_answered_id = ? WHERE id = ?", (quiz["id"], uid))
            if chosen == int(quiz["correctIndex"]):
                reward = float(quiz["reward"])
                conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (reward, uid))
                cur = conn.execute(
                    "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (uid, "quiz", "Quiz du jour", reward, quiz["id"].upper(), "En attente admin", json.dumps({"reward": reward}), now),
                )
                tx_id = cur.lastrowid
                updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
                asyncio.create_task(
                    notify_admin(
                        f"🧠 #{user['name']} a réussi le quiz\n• NatCash : +509 {user['phone']}\n• Gain : +{reward:.0f} HTG",
                        tx_id=tx_id,
                    )
                )
                return web.json_response({"ok": True, "correct": True, "user": updated})

            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            return web.json_response({"ok": True, "correct": False, "user": updated})

        if op_type == "task":
            title = (data.get("taskTitle") or "Mission").strip()
            reward = float(data.get("reward", 15))
            proof = (data.get("proof") or "Capture envoyée").strip()
            conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (reward, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "task", f"Tâche : {title}", reward, proof[:24], "Tâche en cours", json.dumps({"reward": reward, "proof": proof}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"📸 #{user['name']} — Tâche en cours (photo reçue)\n• Mission : {title}\n• Gain prévu : +{reward:.0f} HTG\n• Détail : {proof}",
                    tx_id=tx_id,
                    photo_bytes=photo_bytes,
                    filename=photo_name,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "deposit":
            amount = float(data.get("amount", 0))
            transcode = "".join(ch for ch in (data.get("transcode") or data.get("ref") or "") if ch.isalnum())
            if amount < 50 or len(transcode) < 6:
                return web.json_response(
                    {"ok": False, "error": "Montant (min. 50 HTG) et transcode NatCash requis."},
                    status=400,
                )
            conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (amount, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "deposit", "Dépôt NatCash", amount, transcode, "Vérification admin", json.dumps({"amount": amount, "transcode": transcode}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"💰 #{user['name']} veut déposer via NatCash\n• Montant : {amount:.0f} HTG\n• Transcode : {transcode}",
                    tx_id=tx_id,
                    photo_bytes=photo_bytes,
                    filename=photo_name,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "plan":
            plan_name = (data.get("planName") or "Pack VIP").strip()
            item_name = (data.get("itemName") or "Article VIP").strip()
            cost = float(data.get("cost", 500))
            total_return = float(data.get("totalReturn", 800))
            if float(user["balance"]) < cost:
                return web.json_response({"ok": False, "error": f"Solde insuffisant ({cost:.0f} HTG requis)."}, status=400)
            conn.execute(
                "UPDATE users SET balance = balance - ?, active_task_locked = 1 WHERE id = ?",
                (cost, uid),
            )
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uid,
                    "plan",
                    f"{plan_name} · {item_name}",
                    -cost,
                    f"VIP-{now % 10000}",
                    "VIP payé — attente tâche",
                    json.dumps({"totalReturn": total_return, "itemName": item_name}),
                    now,
                ),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"🛒 #{user['name']} a confirmé sa commande VIP\n• Pack : {plan_name}\n• Article panier : {item_name}\n• Montant : {cost:.0f} HTG → Profit + mise : {total_return:.0f} HTG\n• Validation admin prévue sous ~2h.",
                    tx_id=tx_id,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "withdraw":
            amount = float(data.get("amount", 0))
            holder_name = (data.get("holderName") or "").strip()
            phone = normalize_phone(data.get("phone") or user["phone"])
            if bool(user["active_task_locked"]):
                return web.json_response({"ok": False, "error": "Retrait bloqué : attendez la fin de votre tâche VIP en cours."}, status=400)
            if amount < 500 or amount > float(user["balance"]) or len(phone) != 8 or len(holder_name) < 2:
                return web.json_response(
                    {"ok": False, "error": "Minimum 500 HTG, nom du titulaire NatCash et numéro à 8 chiffres requis."},
                    status=400,
                )

            conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uid,
                    "withdraw",
                    f"Retrait NatCash ({holder_name} · +509 {phone})",
                    -amount,
                    f"WDR-{now % 100000}",
                    "En attente (~2h)",
                    json.dumps({"amount": amount, "phone": phone, "holderName": holder_name}),
                    now,
                ),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"💸 #{user['name']} demande un retrait NatCash (~2h)\n• Titulaire NatCash : {holder_name}\n• Numéro : +509 {phone}\n• Montant : {amount:.0f} HTG",
                    tx_id=tx_id,
                )
            )
            return web.json_response({"ok": True, "user": updated})

    return web.json_response({"ok": False, "error": "Action inconnue"}, status=400)


# ───────────────────────────── Assistant & Commandes Bot Telegram Admin ─────────────────────────────
def is_authorized_admin(chat_id: int) -> bool:
    saved = get_cfg("admin_chat_id", "").strip()
    return bool(saved and str(chat_id) == saved)


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "🔐 Espace Administration B2K Pay\n\n"
        "Connectez-vous avec votre code PIN administrateur :\n"
        "`/admin b2k 2001`",
        parse_mode="Markdown",
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    raw = (message.text or "").strip()
    code = raw[len("/admin") :].strip().lower()
    if code != ADMIN_PIN:
        await message.answer("❌ Code PIN incorrect.")
        return

    set_cfg("admin_chat_id", str(message.chat.id))
    await message.answer(
        "✅ Accès Administrateur B2K Pay actif !\n\n"
        "Assistant guidé :\n"
        "• `/quiz` — Pose les questions étape par étape (question, 2 ou 4 choix, bonne réponse, gain, publication)\n"
        "• `/tache` — Pose les questions étape par étape (type de tâche, lien optionnel, gain HTG)\n"
        "• `/vip` — Crée un pack VIP étape par étape (article, prix, profit choisi)\n"
        "• `/setphoto` — Associe une photo à une tâche ou un pack VIP\n\n"
        "Gestion & suppression :\n"
        "• `/deltache ID` — Supprime une tâche\n"
        "• `/delquiz` — Supprime le quiz actif\n"
        "• `/delannonce` — Efface l'annonce\n"
        "• `/delvip ID` — Supprime un pack VIP\n"
        "• `/membres` & `/historique` — Membres et transactions",
        parse_mode="Markdown",
    )


@dp.message(Command("quiz"))
async def start_quiz_wizard(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    ADMIN_WIZARDS[message.chat.id] = {"mode": "quiz", "step": "question", "data": {}}
    await message.answer("🧠 Assistant Quiz : quel genre de question voulez-vous poser ? Écrivez la question.")


@dp.message(Command("tache"))
async def start_task_wizard(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    ADMIN_WIZARDS[message.chat.id] = {"mode": "task", "step": "kind", "data": {}}
    await message.answer(
        "📋 Assistant Tâche : quel est votre genre de tâche ?\n"
        "(Ex: allez vous abonner sur YouTube, liker une vidéo TikTok, suivre une page...)"
    )


@dp.message(Command("vip"))
async def start_vip_wizard(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    ADMIN_WIZARDS[message.chat.id] = {"mode": "vip", "step": "item", "data": {}}
    await message.answer(
        "🛒 Assistant VIP : quel genre de VIP / article voulez-vous proposer ?\n"
        "(Ex: Mini clavier 800 HTG, Montre connectée...)"
    )


@dp.message(Command("setphoto"))
async def start_photo_wizard(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    with get_db() as conn:
        tasks = conn.execute("SELECT id, title FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
        vips = conn.execute("SELECT id, name, item_name FROM vip_packs WHERE active = 1 ORDER BY id ASC").fetchall()

    t_txt = "\n".join([f"• tâche {r['id']} : {r['title']}" for r in tasks]) or "Aucune"
    v_txt = "\n".join([f"• vip {r['id']} : {r['name']} ({r['item_name']})" for r in vips]) or "Aucun"
    ADMIN_WIZARDS[message.chat.id] = {"mode": "setphoto", "step": "target", "data": {}}
    await message.answer(
        "🖼️ Assistant Photo : à quel élément voulez-vous ajouter une photo ?\n"
        "Répondez par `tache ID` ou `vip ID` (ex: `vip 2` ou `tache 1`).\n\n"
        f"Tâches actives :\n{t_txt}\n\nPacks VIP actifs :\n{v_txt}",
        parse_mode="Markdown",
    )


@dp.message(Command("deltache"))
async def cmd_deltache(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/deltache") :].strip()
    with get_db() as conn:
        if not raw:
            rows = conn.execute("SELECT id, title, reward FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
            if not rows:
                await message.answer("Aucune tâche active à supprimer.")
                return
            txt = "\n".join([f"• ID `{r['id']}` — {r['title']} (+{float(r['reward']):.0f} HTG)" for r in rows])
            await message.answer(f"Envoyez `/deltache ID` pour supprimer :\n{txt}", parse_mode="Markdown")
            return
        try:
            tid = int(raw)
        except ValueError:
            await message.answer("❌ ID invalide.")
            return
        conn.execute("UPDATE tasks SET active = 0 WHERE id = ?", (tid,))
    await message.answer(f"🗑️ Tâche #{tid} supprimée du site.")


@dp.message(Command("delquiz"))
async def cmd_delquiz(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    set_cfg("quiz", "")
    await message.answer("🗑️ Quiz supprimé du site.")


@dp.message(Command("delannonce"))
async def cmd_delannonce(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    set_cfg("announcement", "")
    await message.answer("🗑️ Annonce supprimée du bandeau.")


@dp.message(Command("delvip"))
async def cmd_delvip(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/delvip") :].strip()
    with get_db() as conn:
        if not raw:
            rows = conn.execute("SELECT id, name, item_name, cost, profit FROM vip_packs WHERE active = 1").fetchall()
            if not rows:
                await message.answer("Aucun pack VIP actif.")
                return
            txt = "\n".join([f"• ID `{r['id']}` — {r['name']} ({r['item_name']}, {float(r['cost']):.0f} HTG, profit +{float(r['profit']):.0f} HTG)" for r in rows])
            await message.answer(f"Envoyez `/delvip ID` pour supprimer :\n{txt}", parse_mode="Markdown")
            return
        try:
            vid = int(raw)
        except ValueError:
            await message.answer("❌ ID invalide.")
            return
        conn.execute("UPDATE vip_packs SET active = 0 WHERE id = ?", (vid,))
    await message.answer(f"🗑️ Pack VIP #{vid} supprimé.")


@dp.message(Command("membres"))
async def cmd_membres(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    with get_db() as conn:
        rows = conn.execute("SELECT id, name, phone, balance, pending, missions_earned FROM users ORDER BY balance DESC, id DESC LIMIT 30").fetchall()
    if not rows:
        await message.answer("Aucun membre inscrit pour le moment.")
        return

    lines = ["👥 Membres B2K Pay (classés par solde) :\n"]
    for idx, r in enumerate(rows, 1):
        lines.append(
            f"{idx}. #{r['name']} (ID {r['id']} · +509 {r['phone']}) — Solde : {float(r['balance']):.0f} HTG | Attente : {float(r['pending']):.0f} HTG"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("historique"))
async def cmd_historique(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT t.id, t.tx_type, t.label, t.amount, t.ref, t.status, u.name, u.phone
            FROM transactions t
            JOIN users u ON u.id = t.user_id
            ORDER BY t.id DESC LIMIT 30
            """
        ).fetchall()
    if not rows:
        await message.answer("Aucune transaction enregistrée.")
        return

    valides = []
    non_valides = []
    for r in rows:
        entry = f"• #{r['id']} [{r['tx_type'].upper()}] #{r['name']} (+509 {r['phone']}) : {float(r['amount']):+.0f} HTG | Réf: {r['ref']} | {r['status']}"
        if "Approuvé" in r["status"]:
            valides.append(entry)
        else:
            non_valides.append(entry)

    msg = (
        "📜 Historique des Transactions B2K Pay\n\n"
        "⏳ NON VALIDÉS / EN ATTENTE :\n"
        + ("\n".join(non_valides[:15]) if non_valides else "Aucun")
        + "\n\n✅ VALIDÉS :\n"
        + ("\n".join(valides[:15]) if valides else "Aucun")
    )
    await message.answer(msg[:4000])


@dp.message(Command("annonce"))
async def cmd_annonce(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    txt = (message.text or "")[len("/annonce") :].strip()
    if not txt:
        await message.answer("Usage : `/annonce Votre message`", parse_mode="Markdown")
        return
    set_cfg("announcement", txt)
    await message.answer(f"📢 Annonce publiée :\n{txt}")


@dp.message()
async def handle_wizard_messages(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    wiz = ADMIN_WIZARDS.get(message.chat.id)
    if not wiz:
        return

    txt = (message.text or message.caption or "").strip()
    mode = wiz["mode"]
    step = wiz["step"]
    data = wiz["data"]

    if mode == "quiz":
        if step == "question":
            data["question"] = txt
            wiz["step"] = "count"
            await message.answer("Combien de réponses voulez-vous mettre dans le quiz ? Répondez `2` (ex: Vrai / Faux) ou `4` (4 choix).", parse_mode="Markdown")
            return
        if step == "count":
            cnt = 2 if txt.startswith("2") else 4
            data["count"] = cnt
            data["options"] = []
            wiz["step"] = "option_1"
            await message.answer(f"Écrivez la réponse n°1 (sur {cnt}) :")
            return
        if step.startswith("option_"):
            idx = int(step.split("_")[1])
            cnt = data["count"]
            data["options"].append(txt)
            if idx < cnt:
                wiz["step"] = f"option_{idx + 1}"
                await message.answer(f"Écrivez la réponse n°{idx + 1} (sur {cnt}) :")
            else:
                wiz["step"] = "correct"
                opts_preview = "\n".join([f"{i + 1}. {o}" for i, o in enumerate(data["options"])])
                await message.answer(f"Quelle est la réponse vraie ? Répondez avec le numéro (1 à {cnt}) :\n{opts_preview}")
            return
        if step == "correct":
            try:
                c_idx = max(0, min(data["count"] - 1, int(txt) - 1))
            except ValueError:
                c_idx = 0
            data["correctIndex"] = c_idx
            wiz["step"] = "reward"
            await message.answer("Quel gain en HTG recevra la personne pour cette bonne réponse ? (Ex: 15)")
            return
        if step == "reward":
            try:
                rew = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "15")
            except ValueError:
                rew = 15.0
            data["reward"] = rew
            wiz["step"] = "publish"
            opts_preview = "\n".join([f"• {o}" for o in data["options"]])
            await message.answer(
                f"Récapitulatif du quiz :\n"
                f"• Question : {data['question']}\n"
                f"{opts_preview}\n"
                f"• Bonne réponse : {data['options'][data['correctIndex']]}\n"
                f"• Gain : +{rew:.0f} HTG\n\n"
                f"Voulez-vous publier maintenant ? Répondez `oui` ou `non`.",
                parse_mode="Markdown",
            )
            return
        if step == "publish":
            ADMIN_WIZARDS.pop(message.chat.id, None)
            if txt.lower() in ("oui", "o", "yes", "publier"):
                quiz_obj = {
                    "id": f"q{int(time.time())}",
                    "question": data["question"],
                    "options": data["options"],
                    "correctIndex": data["correctIndex"],
                    "reward": data["reward"],
                }
                set_cfg("quiz", json.dumps(quiz_obj, ensure_ascii=False))
                await message.answer("✅ Quiz publié sur le site !")
            else:
                await message.answer("❌ Publication annulée.")
            return

    if mode == "task":
        if step == "kind":
            data["title"] = txt
            wiz["step"] = "need_link"
            await message.answer(
                "Voulez-vous ajouter un lien (YouTube, TikTok, page...) pour cette tâche ?\n"
                "Collez le lien ou répondez `non` si aucun lien n'est nécessaire."
            )
            return
        if step == "need_link":
            if txt.lower() in ("non", "no", "aucun", "sans"):
                data["link"] = ""
                wiz["step"] = "reward"
                await message.answer("Combien d'argent (en HTG) voulez-vous donner pour cette tâche ? (Ex: 15)")
            else:
                data["link"] = txt
                wiz["step"] = "reward"
                await message.answer("Combien d'argent (en HTG) voulez-vous donner pour cette tâche ? (Ex: 15)")
            return
        if step == "reward":
            try:
                rew = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "15")
            except ValueError:
                rew = 15.0
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO tasks (title, description, reward, link, photo_b64) VALUES (?, ?, ?, ?, ?)",
                    (
                        data["title"],
                        "Effectuez l'action demandée puis envoyez votre capture photo.",
                        rew,
                        data.get("link") or "",
                        "",
                    ),
                )
            await message.answer(f"✅ Tâche publiée sur le site :\n• {data['title']}\n• Gain : +{rew:.0f} HTG")
            return

    if mode == "vip":
        if step == "item":
            data["item_name"] = txt
            data["name"] = f"VIP · {txt}"
            wiz["step"] = "cost"
            await message.answer("Quel est le prix / mise du pack VIP en HTG ? (Ex: 800)")
            return
        if step == "cost":
            try:
                cost = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "800")
            except ValueError:
                cost = 800.0
            data["cost"] = cost
            wiz["step"] = "profit"
            await message.answer("Quel profit en HTG voulez-vous donner à la personne après validation ? (Ex: 250 ou 300)")
            return
        if step == "profit":
            try:
                profit = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "250")
            except ValueError:
                profit = 250.0
            total_ret = float(data["cost"]) + profit
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO vip_packs (name, item_name, cost, profit, total_return, photo_b64) VALUES (?, ?, ?, ?, ?, ?)",
                    (data["name"], data["item_name"], float(data["cost"]), profit, total_ret, ""),
                )
            await message.answer(
                f"✅ Pack VIP créé :\n"
                f"• Article : {data['item_name']}\n"
                f"• Mise : {float(data['cost']):.0f} HTG\n"
                f"• Profit : +{profit:.0f} HTG (Total retour : {total_ret:.0f} HTG)"
            )
            return

    if mode == "setphoto":
        if step == "target":
            parts = txt.lower().split()
            if len(parts) < 2 or parts[0] not in ("tache", "tâche", "vip"):
                await message.answer("Répondez par `tache ID` ou `vip ID` (ex: `vip 2`).", parse_mode="Markdown")
                return
            try:
                target_id = int(parts[1])
            except ValueError:
                await message.answer("❌ ID invalide.")
                return
            data["kind"] = "vip" if parts[0] == "vip" else "task"
            data["target_id"] = target_id
            wiz["step"] = "photo"
            await message.answer("Envoyez maintenant la photo à enregistrer.")
            return
        if step == "photo":
            if not message.photo or not bot:
                await message.answer("Veuillez envoyer une image / photo.")
                return
            largest = message.photo[-1]
            file_info = await bot.get_file(largest.file_id)
            buf = await bot.download_file(file_info.file_path)
            photo_b64 = ""
            if buf:
                photo_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.read()).decode("ascii")
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                if data["kind"] == "vip":
                    conn.execute("UPDATE vip_packs SET photo_b64 = ? WHERE id = ?", (photo_b64, data["target_id"]))
                else:
                    conn.execute("UPDATE tasks SET photo_b64 = ? WHERE id = ?", (photo_b64, data["target_id"]))
            await message.answer(f"✅ Photo enregistrée pour {data['kind']} #{data['target_id']} !")


@dp.callback_query(F.data.startswith("adm:"))
async def cb_admin_action(callback: CallbackQuery):
    if not is_authorized_admin(callback.message.chat.id):
        await callback.answer("Non autorisé", show_alert=True)
        return

    _, decision, tx_id_str = callback.data.split(":", 2)
    tx_id = int(tx_id_str)

    with get_db() as conn:
        tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not tx:
            await callback.answer("Transaction introuvable.")
            return
        if tx["status"] not in ("En attente admin", "Vérification admin", "Tâche en cours", "VIP payé — attente tâche", "En attente (~2h)"):
            await callback.answer("Déjà traité.")
            return

        uid = tx["user_id"]
        meta = json.loads(tx["meta"] or "{}")
        tx_type = tx["tx_type"]

        if decision == "ok":
            if tx_type in ("quiz", "task"):
                rew = float(meta.get("reward", tx["amount"]))
                conn.execute(
                    "UPDATE users SET pending = MAX(0, pending - ?), balance = balance + ?, missions_earned = missions_earned + ? WHERE id = ?",
                    (rew, rew, rew, uid),
                )
            elif tx_type == "deposit":
                amt = float(meta.get("amount", tx["amount"]))
                conn.execute(
                    "UPDATE users SET pending = MAX(0, pending - ?), balance = balance + ? WHERE id = ?",
                    (amt, amt, uid),
                )
            elif tx_type == "plan":
                ret = float(meta.get("totalReturn", 800))
                conn.execute(
                    "UPDATE users SET balance = balance + ?, active_task_locked = 0 WHERE id = ?",
                    (ret, uid),
                )
            sync_auto_vip_offer(conn, uid)
            conn.execute("UPDATE transactions SET status = 'Approuvé ✅' WHERE id = ?", (tx_id,))
            status_label = "✅ APPROUVÉ"
        else:
            if tx_type in ("quiz", "task", "deposit"):
                amt = float(meta.get("reward", meta.get("amount", tx["amount"])))
                conn.execute("UPDATE users SET pending = MAX(0, pending - ?) WHERE id = ?", (amt, uid))
            elif tx_type == "plan":
                amt = float(abs(tx["amount"]))
                conn.execute("UPDATE users SET balance = balance + ?, active_task_locked = 0 WHERE id = ?", (amt, uid))
            elif tx_type == "withdraw":
                amt = float(meta.get("amount", abs(tx["amount"])))
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, uid))
            conn.execute("UPDATE transactions SET status = 'Refusé ❌' WHERE id = ?", (tx_id,))
            status_label = "❌ REFUSÉ"

    await callback.answer(status_label)
    base_txt = callback.message.caption or callback.message.text or ""
    if callback.message.caption is not None:
        await callback.message.edit_caption(caption=base_txt + f"\n\nStatut : {status_label}")
    else:
        await callback.message.edit_text(text=base_txt + f"\n\nStatut : {status_label}")


# ───────────────────────────── Lancement Serveur + Bot ─────────────────────────────
async def run_bot():
    if not bot:
        log.warning("BOT_TOKEN non défini : le serveur web tourne seul.")
        return
    while True:
        try:
            await dp.start_polling(bot, drop_pending_updates=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Reconnexion bot Telegram dans 4s : %s", exc)
            await asyncio.sleep(4)


async def main():
    init_db()
    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.router.add_get("/", handle_index)
    app.router.add_get("/webapp", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/state", api_state)
    app.router.add_post("/api/register", api_register)
    app.router.add_post("/api/login", api_login)
    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/submit", api_submit)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("B2K Pay démarré sur le port %s", PORT)
    await run_bot()


if __name__ == "__main__":
    asyncio.run(main())
