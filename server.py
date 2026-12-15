import asyncio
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
                active INTEGER DEFAULT 1
            );
            """
        )

        # Config initiale par défaut
        defaults = {
            "announcement": "Bienvenue sur B2K Pay — Dépôts et retraits vérifiés via NatCash (Min. 500 HTG).",
            "merchant_natcash": MERCHANT_NATCASH,
            "admin_chat_id": "",
            "quiz": json.dumps(
                {
                    "id": "q1",
                    "question": "Quel est le montant minimum requis pour effectuer un retrait sur B2K Pay ?",
                    "options": ["100 HTG", "250 HTG", "500 HTG", "1 000 HTG"],
                    "correctIndex": 2,
                    "reward": 15,
                },
                ensure_ascii=False,
            ),
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO site_config (key, value) VALUES (?, ?)", (k, v))

        count_tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        if count_tasks == 0:
            conn.executemany(
                "INSERT INTO tasks (title, description, reward, link) VALUES (?, ?, ?, ?)",
                [
                    (
                        "S'abonner à la chaîne officielle B2K",
                        "Rejoignez le canal officiel et soumettez votre pseudo ou capture.",
                        25,
                        "https://t.me/b2k_ruben",
                    ),
                    (
                        "Partager la boutique partenaire",
                        "Partagez l'offre B2K Pay et envoyez le lien de votre partage.",
                        50,
                        "https://t.me/b2k_ruben",
                    ),
                    (
                        "Bonus de bienvenue compte vérifié",
                        "Confirmez votre numéro NatCash actif pour débloquer le bonus.",
                        10,
                        "#wallet",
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
        "SELECT id, tx_type, label, amount, ref, status, created_at FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 30",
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
        "transactions": [
            {
                "id": r["id"],
                "type": r["tx_type"],
                "label": r["label"],
                "amount": r["amount"],
                "ref": r["ref"],
                "status": r["status"],
                "date": time.strftime("%d/%m/%Y %H:%M", time.localtime(r["created_at"])),
            }
            for r in txs
        ],
    }


def user_by_token(conn: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    if not token:
        return None
    return conn.execute("SELECT * FROM users WHERE session_token = ?", (token,)).fetchone()


# ───────────────────────────── Notifications Admin Telegram ─────────────────────────────
async def notify_admin(text: str, tx_id: int | None = None):
    if not bot:
        return
    admin_chat = get_cfg("admin_chat_id", "").strip()
    if not admin_chat:
        log.warning("Aucun admin connecté sur Telegram. Tape '/admin b2k 2001' dans le bot.")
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
        await bot.send_message(chat_id=int(admin_chat), text=text, reply_markup=kb)
    except Exception as exc:
        log.warning("Erreur notification admin : %s", exc)


# ───────────────────────────── Routes API & Web ─────────────────────────────
async def handle_index(request: web.Request):
    if HTML_PATH.exists():
        return web.FileResponse(HTML_PATH)
    return web.Response(text="B2K Pay Active", content_type="text/plain")


async def handle_health(request: web.Request):
    return web.Response(text="OK", status=200)


async def api_state(request: web.Request):
    with get_db() as conn:
        rows = conn.execute("SELECT id, title, description, reward, link FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
        tasks = [
            {
                "id": str(r["id"]),
                "title": r["title"],
                "desc": r["description"],
                "reward": r["reward"],
                "link": r["link"],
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
            {"ok": False, "error": "Ce numéro NatCash possède déjà un compte. Connectez-vous."},
            status=409,
        )

    await notify_admin(f"🆕 Nouvel utilisateur B2K Pay\n• Nom : {name}\n• NatCash : +509 {phone}")
    return web.json_response({"ok": True, "user": payload})


async def api_login(request: web.Request):
    data = await request.json()
    phone = normalize_phone(data.get("phone") or "")
    password = (data.get("password") or "").strip()

    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
        if not user or not verify_password(password, user["pw_hash"]):
            return web.json_response({"ok": False, "error": "Numéro NatCash ou mot de passe incorrect."}, status=401)

        # Régénère un token actif utilisable sur le nouvel appareil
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
        return web.json_response({"ok": True, "user": serialize_user(conn, user)})


async def api_submit(request: web.Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    data = await request.json()
    op_type = data.get("type", "")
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
                        f"🧠 Quiz réussi\n• Membre : {user['name']} (+509 {user['phone']})\n• Gain : +{reward:.0f} HTG",
                        tx_id=tx_id,
                    )
                )
                return web.json_response({"ok": True, "correct": True, "user": updated})

            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            return web.json_response({"ok": True, "correct": False, "user": updated})

        if op_type == "task":
            title = (data.get("taskTitle") or "Mission").strip()
            reward = float(data.get("reward", 10))
            proof = (data.get("proof") or "").strip()
            if not proof:
                return web.json_response({"ok": False, "error": "Preuve requise."}, status=400)
            conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (reward, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "task", f"Tâche : {title}", reward, proof[:24], "En attente admin", json.dumps({"reward": reward, "proof": proof}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"📋 Nouvelle preuve de tâche\n• Membre : {user['name']} (+509 {user['phone']})\n• Tâche : {title}\n• Gain : +{reward:.0f} HTG\n• Preuve : {proof}",
                    tx_id=tx_id,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "deposit":
            amount = float(data.get("amount", 0))
            ref = (data.get("ref") or "").strip()
            if amount < 50 or not ref:
                return web.json_response({"ok": False, "error": "Montant (min. 50 HTG) et ID NatCash requis."}, status=400)
            conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (amount, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "deposit", "Dépôt NatCash", amount, ref, "Vérification admin", json.dumps({"amount": amount}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"💰 Dépôt NatCash déclaré\n• Membre : {user['name']} (+509 {user['phone']})\n• Montant : {amount:.0f} HTG\n• Réf NatCash : {ref}",
                    tx_id=tx_id,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "plan":
            plan_name = (data.get("planName") or "Pack VIP").strip()
            cost = float(data.get("cost", 500))
            total_return = float(data.get("totalReturn", 650))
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
                    f"Pack : {plan_name}",
                    -cost,
                    f"PACK-{now % 10000}",
                    "Mission en cours",
                    json.dumps({"totalReturn": total_return}),
                    now,
                ),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"📦 Pack VIP activé\n• Membre : {user['name']} (+509 {user['phone']})\n• Pack : {plan_name} ({cost:.0f} HTG)\n• Retour prévu après tâche : {total_return:.0f} HTG\n(Approuve une fois sa mission terminée pour créditer {total_return:.0f} HTG et débloquer le retrait)",
                    tx_id=tx_id,
                )
            )
            return web.json_response({"ok": True, "user": updated})

        if op_type == "withdraw":
            amount = float(data.get("amount", 0))
            phone = normalize_phone(data.get("phone") or user["phone"])
            if bool(user["active_task_locked"]):
                return web.json_response({"ok": False, "error": "Retrait bloqué : terminez la tâche de votre pack en cours."}, status=400)
            if amount < 500 or amount > float(user["balance"]) or len(phone) != 8:
                return web.json_response({"ok": False, "error": "Minimum 500 HTG requis ou solde insuffisant."}, status=400)

            conn.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, uid))
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "withdraw", f"Retrait NatCash (+509 {phone})", -amount, f"WDR-{now % 100000}", "En attente envoi", json.dumps({"amount": amount, "phone": phone}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"💸 Demande de retrait NatCash\n• Membre : {user['name']}\n• Envoyer à : +509 {phone}\n• Montant : {amount:.0f} HTG",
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
        "`/admin votre_code_pin`",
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
        "✅ Accès Administrateur B2K Pay déverrouillé !\n\n"
        "Commandes disponibles :\n"
        "• `/annonce Votre texte ici` — Met à jour la bannière du site\n"
        "• `/tache Titre | Lien | GainHTG` — Ajoute une tâche (ex: `/tache Suivre TikTok | https://tiktok.com | 25`)\n"
        "• `/quiz Question | RepA | RepB | RepC | RepD | NumBonne(1-4) | GainHTG`\n"
        "• `/stats` — Voir le nombre de membres et le total des soldes\n\n"
        "Toutes les demandes de dépôt, tâches et retraits NatCash arriveront ici avec les boutons Approuver / Refuser.",
        parse_mode="Markdown",
    )


@dp.message(Command("annonce"))
async def cmd_annonce(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    txt = (message.text or "")[len("/annonce") :].strip()
    if not txt:
        await message.answer("Usage : `/annonce Votre message d'annonce`", parse_mode="Markdown")
        return
    set_cfg("announcement", txt)
    await message.answer(f"📢 Annonce mise à jour sur le site :\n{txt}")


@dp.message(Command("tache"))
async def cmd_tache(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/tache") :].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        await message.answer(
            "Usage :\n`/tache Titre de la tâche | https://lien.com | 25`",
            parse_mode="Markdown",
        )
        return
    title, link = parts[0], parts[1]
    try:
        reward = float(parts[2])
    except ValueError:
        reward = 10.0

    with get_db() as conn:
        conn.execute(
            "INSERT INTO tasks (title, description, reward, link) VALUES (?, ?, ?, ?)",
            (title, "Complétez l'action demandée puis envoyez votre preuve.", reward, link),
        )
    await message.answer(f"✅ Nouvelle tâche publiée sur le site :\n• {title}\n• Gain : +{reward:.0f} HTG")


@dp.message(Command("quiz"))
async def cmd_quiz(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/quiz") :].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 7:
        await message.answer(
            "Usage :\n`/quiz Quelle est la capitale d'Haïti ? | Cap-Haïtien | Port-au-Prince | Jacmel | Les Cayes | 2 | 15`",
            parse_mode="Markdown",
        )
        return
    question = parts[0]
    options = parts[1:5]
    try:
        correct_idx = max(0, min(3, int(parts[5]) - 1))
        reward = float(parts[6])
    except ValueError:
        await message.answer("❌ Vérifiez le numéro de la bonne réponse (1 à 4) et le montant.")
        return

    quiz_obj = {
        "id": f"q{int(time.time())}",
        "question": question,
        "options": options,
        "correctIndex": correct_idx,
        "reward": reward,
    }
    set_cfg("quiz", json.dumps(quiz_obj, ensure_ascii=False))
    await message.answer(f"✅ Nouveau quiz publié en direct sur B2K Pay (+{reward:.0f} HTG) !")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    with get_db() as conn:
        u_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        tot_bal = conn.execute("SELECT COALESCE(SUM(balance), 0) FROM users").fetchone()[0]
    await message.answer(f"📊 Statistiques B2K Pay\n• Membres inscrits : {u_count}\n• Total soldes actifs : {tot_bal:.0f} HTG")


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
        if tx["status"] not in ("En attente admin", "Vérification admin", "Mission en cours", "En attente envoi"):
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
                ret = float(meta.get("totalReturn", 0))
                conn.execute(
                    "UPDATE users SET balance = balance + ?, active_task_locked = 0 WHERE id = ?",
                    (ret, uid),
                )
            conn.execute("UPDATE transactions SET status = 'Approuvé ✅' WHERE id = ?", (tx_id,))
            status_label = "✅ APPROUVÉ"
        else:
            if tx_type in ("quiz", "task", "deposit"):
                amt = float(meta.get("reward", meta.get("amount", tx["amount"])))
                conn.execute("UPDATE users SET pending = MAX(0, pending - ?) WHERE id = ?", (amt, uid))
            elif tx_type == "withdraw":
                amt = float(meta.get("amount", abs(tx["amount"])))
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, uid))
            conn.execute("UPDATE transactions SET status = 'Refusé ❌' WHERE id = ?", (tx_id,))
            status_label = "❌ REFUSÉ"

    await callback.answer(status_label)
    await callback.message.edit_text((callback.message.text or "") + f"\n\nStatut : {status_label}")


# ───────────────────────────── Lancement Serveur + Bot ─────────────────────────────
async def run_bot():
    if not bot:
        log.warning("BOT_TOKEN non défini : le serveur web tourne seul sans bot Telegram.")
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
    app = web.Application()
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
