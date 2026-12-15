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
AUTO_VIP_THRESHOLD = 1000.0

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "b2k_pay.db"
HTML_PATH = BASE_DIR / "webapp" / "index.html"

bot: Bot | None = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()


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
                        "Abonnez-vous à la chaîne YouTube indiquée et envoyez la capture d'écran.",
                        15,
                        "https://youtube.com",
                        "",
                    ),
                    (
                        "Suivre la page officielle & partager",
                        "Suivez la page et soumettez votre capture de confirmation.",
                        25,
                        "https://t.me/b2k_ruben",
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


# ───────────────────────────── Notifications Admin Telegram (Texte + Photo) ─────────────────────────────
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
        rows = conn.execute("SELECT id, title, description, reward, link, photo_b64 FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
        tasks = [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "desc": r["description"],
                "reward": r["reward"],
                "link": r["link"],
                "photo": r["photo_b64"] or "",
            }
            for r in rows
        ]
    return web.json_response(
        {
            "announcement": get_cfg("announcement"),
            "merchantNatcash": get_cfg("merchant_natcash", MERCHANT_NATCASH),
            "quiz": json.loads(get_cfg("quiz")),
            "tasks": tasks,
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
            quiz = json.loads(get_cfg("quiz"))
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
                    {"ok": False, "error": "Montant (min. 50 HTG) et transcode NatCash (12 chiffres) requis."},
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
            plan_name = (data.get("planName") or "Pack VIP 500 HTG").strip()
            item_name = (data.get("itemName") or "Montre Rolex Partner").strip()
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
                    f"📦 #{user['name']} achète / active {plan_name}\n• Article : {item_name}\n• Montant : {cost:.0f} HTG → Retour prévu : {total_return:.0f} HTG\n• VIP payé avec succès — attente de la tâche à vérifier.",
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


# ───────────────────────────── Commandes Bot Telegram Admin ─────────────────────────────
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
        "Commandes disponibles :\n"
        "• `/membres` — Voir tous les inscrits et leur solde\n"
        "• `/historique` — Voir les dépôts & retraits classés (Validés vs Non validés)\n"
        "• `/tache Titre | Lien | GainHTG` — Publie une tâche (photo jointe acceptée)\n"
        "• `/quiz Question | A | B | C | D | Bonne(1-4) | GainHTG`\n"
        "• `/annonce Texte` — Met à jour la bannière du site",
        parse_mode="Markdown",
    )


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


@dp.message(Command("tache"))
async def cmd_tache(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw_text = (message.caption if message.photo else message.text) or ""
    raw = raw_text[len("/tache") :].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        await message.answer(
            "Usage (avec ou sans photo jointe) :\n`/tache S'abonner YouTube | https://youtube.com | 15`",
            parse_mode="Markdown",
        )
        return

    title, link = parts[0], parts[1]
    try:
        reward = float(parts[2])
    except ValueError:
        reward = 15.0

    photo_b64 = ""
    if message.photo and bot:
        largest = message.photo[-1]
        file_info = await bot.get_file(largest.file_id)
        buf = await bot.download_file(file_info.file_path)
        if buf:
            photo_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.read()).decode("ascii")

    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks (title, description, reward, link, photo_b64) VALUES (?, ?, ?, ?, ?)",
            (title, "Faites la mission demandée puis envoyez votre capture photo.", reward, link, photo_b64),
        )
    await message.answer(f"✅ Tâche ajoutée sur le site :\n• {title}\n• Récompense : +{reward:.0f} HTG")


@dp.message(Command("quiz"))
async def cmd_quiz(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/quiz") :].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 7:
        await message.answer(
            "Usage :\n`/quiz Question ? | Choix 1 | Choix 2 | Choix 3 | Choix 4 | 2 | 15`",
            parse_mode="Markdown",
        )
        return
    question = parts[0]
    options = parts[1:5]
    try:
        correct_idx = max(0, min(3, int(parts[5]) - 1))
        reward = float(parts[6])
    except ValueError:
        await message.answer("❌ Vérifiez le numéro de la bonne réponse (1 à 4) et le gain.")
        return

    quiz_obj = {
        "id": f"q{int(time.time())}",
        "question": question,
        "options": options,
        "correctIndex": correct_idx,
        "reward": reward,
    }
    set_cfg("quiz", json.dumps(quiz_obj, ensure_ascii=False))
    await message.answer(f"✅ Quiz du jour mis à jour (+{reward:.0f} HTG) !")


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
