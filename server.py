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
MAX_ADMINS = 2

ENV_ALLOWED_ADMINS = [
    x.strip() for x in os.getenv("ALLOWED_ADMIN_IDS", "").split(",") if x.strip().isdigit()
][:MAX_ADMINS]

MERCHANT_NATCASH = "+509 4352-8461"
TELEGRAM_ADMIN_URL = "https://t.me/b2k_pay"
SIGNUP_BONUS = 100.0
MIN_DEPOSIT = 150.0
AUTO_VIP_THRESHOLD = 1000.0
DAILY_BACKUP_SECONDS = 86400

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "b2k_pay.db"
HTML_PATH = BASE_DIR / "webapp" / "index.html"

bot: Bot | None = Bot(token=BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()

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
                balance REAL DEFAULT 100,
                pending REAL DEFAULT 0,
                missions_earned REAL DEFAULT 0,
                active_task_locked INTEGER DEFAULT 0,
                quiz_answered_id TEXT DEFAULT '',
                special_offer TEXT DEFAULT '',
                completed_packs TEXT DEFAULT '[]',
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
        if "completed_packs" not in u_cols:
            conn.execute("ALTER TABLE users ADD COLUMN completed_packs TEXT DEFAULT '[]'")

        t_cols = [r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()]
        if "photo_b64" not in t_cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN photo_b64 TEXT DEFAULT ''")

        v_cols = [r["name"] for r in conn.execute("PRAGMA table_info(vip_packs)").fetchall()]
        if "photo_b64" not in v_cols:
            conn.execute("ALTER TABLE vip_packs ADD COLUMN photo_b64 TEXT DEFAULT ''")

        defaults = {
            "announcement": "Bienvenue sur B2K Pay — Bonus 100 HTG à l'inscription · Dépôt min. 150 HTG · Retraits min. 500 HTG (~2h).",
            "merchant_natcash": MERCHANT_NATCASH,
            "telegram_url": TELEGRAM_ADMIN_URL,
            "authorized_admins": json.dumps(ENV_ALLOWED_ADMINS),
            "bot_msg_history": "[]",
            "auto_delete": "on",
            "auto_backup_daily": "off",
            "last_backup_at": "0",
            "quiz": json.dumps(
                {
                    "id": "q1",
                    "question": "Quel est le montant minimum requis pour demander un retrait sur B2K Pay ?",
                    "options": ["100 HTG", "250 HTG", "500 HTG", "1 000 HTG"],
                    "correctIndex": 2,
                    "reward": 15,
                    "photo": "",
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
                    ("Pack VIP Starter", "Montre Rolex Partner", 500, 300, 800, ""),
                    ("Pack VIP Clavier", "Mini clavier 800 HTG", 800, 250, 1050, ""),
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


def get_authorized_admins() -> list[str]:
    try:
        raw = json.loads(get_cfg("authorized_admins", "[]") or "[]")
        ids = [str(x).strip() for x in raw if str(x).strip().isdigit()]
        if ENV_ALLOWED_ADMINS:
            for eid in ENV_ALLOWED_ADMINS:
                if eid not in ids and len(ids) < MAX_ADMINS:
                    ids.append(eid)
        return ids[:MAX_ADMINS]
    except Exception:
        return ENV_ALLOWED_ADMINS[:MAX_ADMINS]


def is_authorized_admin(chat_id: int) -> bool:
    return str(chat_id) in get_authorized_admins()


def add_authorized_admin(chat_id_str: str) -> tuple[bool, str]:
    clean_id = "".join(ch for ch in chat_id_str if ch.isdigit())
    if not clean_id:
        return False, "ID Telegram invalide."
    admins = get_authorized_admins()
    if clean_id in admins:
        return True, f"Le compte `{clean_id}` est déjà autorisé ({len(admins)}/{MAX_ADMINS})."
    if len(admins) >= MAX_ADMINS:
        return False, f"Limite atteinte : maximum {MAX_ADMINS} comptes Telegram autorisés."
    admins.append(clean_id)
    set_cfg("authorized_admins", json.dumps(admins))
    return True, f"Compte Telegram `{clean_id}` autorisé ({len(admins)}/{MAX_ADMINS})."


async def track_and_purge_bot_messages(chat_id: int, new_msg_id: int | None = None, keep_latest: int = 2):
    try:
        hist = json.loads(get_cfg("bot_msg_history", "[]") or "[]")
    except Exception:
        hist = []

    if new_msg_id is not None:
        hist.append({"c": int(chat_id), "m": int(new_msg_id)})

    if get_cfg("auto_delete", "on") != "on":
        set_cfg("bot_msg_history", json.dumps(hist[-60:]))
        return

    same_chat = [item for item in hist if str(item.get("c")) == str(chat_id)]
    other_chat = [item for item in hist if str(item.get("c")) != str(chat_id)]

    if bot and len(same_chat) > keep_latest:
        to_delete = same_chat[:-keep_latest]
        for item in to_delete:
            try:
                await bot.delete_message(chat_id=int(item["c"]), message_id=int(item["m"]))
            except Exception:
                pass
        same_chat = same_chat[-keep_latest:]

    merged = (other_chat + same_chat)[-60:]
    set_cfg("bot_msg_history", json.dumps(merged))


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
    try:
        done_packs = json.loads(user_row["completed_packs"] or "[]")
    except Exception:
        done_packs = []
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
        "completedPacks": [str(x) for x in done_packs],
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


# ───────────────────────────── Export & Restauration JSON ─────────────────────────────
def build_backup_payload() -> dict:
    with get_db() as conn:
        return {
            "users": [dict(r) for r in conn.execute("SELECT * FROM users").fetchall()],
            "transactions": [dict(r) for r in conn.execute("SELECT * FROM transactions").fetchall()],
            "site_config": [dict(r) for r in conn.execute("SELECT * FROM site_config").fetchall()],
            "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()],
            "vip_packs": [dict(r) for r in conn.execute("SELECT * FROM vip_packs").fetchall()],
        }


def apply_backup_payload(raw: dict) -> tuple[int, int]:
    if not isinstance(raw, dict):
        raise ValueError("Format JSON invalide : un objet JSON est attendu.")

    with get_db() as conn:
        for cfg in raw.get("site_config", []):
            if "key" in cfg and "value" in cfg:
                conn.execute(
                    "INSERT INTO site_config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(cfg["key"]), str(cfg["value"])),
                )

        for t in raw.get("tasks", []):
            if "title" in t and "reward" in t:
                if t.get("id") is not None:
                    conn.execute(
                        """
                        INSERT INTO tasks (id, title, description, reward, link, photo_b64, active)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            title=excluded.title,
                            description=excluded.description,
                            reward=excluded.reward,
                            link=excluded.link,
                            photo_b64=excluded.photo_b64,
                            active=excluded.active
                        """,
                        (
                            int(t["id"]),
                            str(t["title"]),
                            str(t.get("description", "")),
                            float(t["reward"]),
                            str(t.get("link", "")),
                            str(t.get("photo_b64", "")),
                            int(t.get("active", 1)),
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO tasks (title, description, reward, link, photo_b64, active) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            str(t["title"]),
                            str(t.get("description", "")),
                            float(t["reward"]),
                            str(t.get("link", "")),
                            str(t.get("photo_b64", "")),
                            int(t.get("active", 1)),
                        ),
                    )

        for v in raw.get("vip_packs", []):
            if "name" in v and "cost" in v:
                if v.get("id") is not None:
                    conn.execute(
                        """
                        INSERT INTO vip_packs (id, name, item_name, cost, profit, total_return, photo_b64, active)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            name=excluded.name,
                            item_name=excluded.item_name,
                            cost=excluded.cost,
                            profit=excluded.profit,
                            total_return=excluded.total_return,
                            photo_b64=excluded.photo_b64,
                            active=excluded.active
                        """,
                        (
                            int(v["id"]),
                            str(v["name"]),
                            str(v.get("item_name", v["name"])),
                            float(v["cost"]),
                            float(v.get("profit", 0)),
                            float(v.get("total_return", v["cost"])),
                            str(v.get("photo_b64", "")),
                            int(v.get("active", 1)),
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO vip_packs (name, item_name, cost, profit, total_return, photo_b64, active) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            str(v["name"]),
                            str(v.get("item_name", v["name"])),
                            float(v["cost"]),
                            float(v.get("profit", 0)),
                            float(v.get("total_return", v["cost"])),
                            str(v.get("photo_b64", "")),
                            int(v.get("active", 1)),
                        ),
                    )

        users_list = raw.get("users", [])
        for u in users_list:
            phone = normalize_phone(str(u.get("phone", "")))
            if len(phone) != 8 or not u.get("name") or not u.get("pw_hash"):
                continue

            existing = conn.execute("SELECT id FROM users WHERE phone = ?", (phone,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE users SET
                        name = ?, pw_hash = ?, session_token = ?, balance = ?, pending = ?,
                        missions_earned = ?, active_task_locked = ?, quiz_answered_id = ?,
                        special_offer = ?, completed_packs = ?
                    WHERE phone = ?
                    """,
                    (
                        str(u["name"]),
                        str(u["pw_hash"]),
                        u.get("session_token"),
                        float(u.get("balance", 0)),
                        float(u.get("pending", 0)),
                        float(u.get("missions_earned", 0)),
                        int(u.get("active_task_locked", 0)),
                        str(u.get("quiz_answered_id", "")),
                        str(u.get("special_offer", "")),
                        str(u.get("completed_packs", "[]")),
                        phone,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO users (
                        name, phone, pw_hash, session_token, balance, pending,
                        missions_earned, active_task_locked, quiz_answered_id,
                        special_offer, completed_packs, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(u["name"]),
                        phone,
                        str(u["pw_hash"]),
                        u.get("session_token"),
                        float(u.get("balance", 100)),
                        float(u.get("pending", 0)),
                        float(u.get("missions_earned", 0)),
                        int(u.get("active_task_locked", 0)),
                        str(u.get("quiz_answered_id", "")),
                        str(u.get("special_offer", "")),
                        str(u.get("completed_packs", "[]")),
                        int(u.get("created_at") or time.time()),
                    ),
                )

        phone_to_id = {
            r["phone"]: r["id"] for r in conn.execute("SELECT id, phone FROM users").fetchall()
        }
        old_id_to_phone = {}
        for u in users_list:
            if "id" in u and u.get("phone"):
                old_id_to_phone[u["id"]] = normalize_phone(str(u["phone"]))

        tx_list = raw.get("transactions", [])
        restored_tx = 0
        if tx_list:
            conn.execute("DELETE FROM transactions")
            for tx in tx_list:
                phone = old_id_to_phone.get(tx.get("user_id"))
                new_uid = phone_to_id.get(phone) if phone else None
                if new_uid:
                    conn.execute(
                        """
                        INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            new_uid,
                            str(tx.get("tx_type", "bonus")),
                            str(tx.get("label", "Opération")),
                            float(tx.get("amount", 0)),
                            str(tx.get("ref", "RESTORE")),
                            str(tx.get("status", "Approuvé ✅")),
                            str(tx.get("meta", "{}")),
                            int(tx.get("created_at") or time.time()),
                        ),
                    )
                    restored_tx += 1

        return len(phone_to_id), restored_tx


async def send_backup_to_admins(prefix_label: str = "📦 Sauvegarde B2K Pay"):
    if not bot:
        return
    admins = get_authorized_admins()
    if not admins:
        return
    payload = build_backup_payload()
    raw_json = json.dumps(payload, ensure_ascii=False, indent=2)
    doc = BufferedInputFile(raw_json.encode("utf-8"), filename="backup_b2k.json")
    caption = (
        f"{prefix_label} ({len(payload['users'])} comptes, {len(payload['transactions'])} transactions).\n"
        f"Gardez ce fichier en lieu sûr."
    )
    for adm_str in admins:
        try:
            await bot.send_document(chat_id=int(adm_str), document=doc, caption=caption)
        except Exception as exc:
            log.warning("Erreur envoi sauvegarde admin %s : %s", adm_str, exc)


async def daily_backup_loop():
    while True:
        try:
            await asyncio.sleep(60)
            if not bot:
                continue
            if get_cfg("auto_backup_daily", "off") != "on":
                continue
            now = int(time.time())
            last_at = int(get_cfg("last_backup_at", "0") or "0")
            if now - last_at >= DAILY_BACKUP_SECONDS:
                set_cfg("last_backup_at", str(now))
                await send_backup_to_admins("🕒 Sauvegarde automatique quotidienne B2K Pay")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Erreur boucle sauvegarde quotidienne : %s", exc)


def main_menu_keyboard() -> InlineKeyboardMarkup:
    auto_state = "ON" if get_cfg("auto_delete", "on") == "on" else "OFF"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Tâche", callback_data="menu:task"),
                InlineKeyboardButton(text="🧠 Quiz", callback_data="menu:quiz"),
            ],
            [
                InlineKeyboardButton(text="🛒 Pack VIP", callback_data="menu:vip"),
                InlineKeyboardButton(text="🎁 Offre / Bonus", callback_data="menu:offer"),
            ],
            [
                InlineKeyboardButton(text="👥 Membres", callback_data="menu:members"),
                InlineKeyboardButton(text="📜 Historique", callback_data="menu:history"),
            ],
            [
                InlineKeyboardButton(text="📢 Annonce", callback_data="menu:annonce"),
                InlineKeyboardButton(text=f"🧹 Auto-Delete ({auto_state})", callback_data="menu:autodel"),
            ],
        ]
    )


# ───────────────────────────── Notifications Admin Telegram ─────────────────────────────
async def notify_admin(text: str, tx_id: int | None = None, photo_bytes: bytes | None = None, filename: str = "preuve.jpg"):
    if not bot:
        return
    admins = get_authorized_admins()
    if not admins:
        log.warning("Aucun admin autorisé. Envoyez '/admin <PIN>' depuis le compte autorisé.")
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

    for adm_str in admins:
        try:
            chat_id = int(adm_str)
            if photo_bytes:
                file_obj = BufferedInputFile(photo_bytes, filename=filename)
                sent = await bot.send_photo(chat_id=chat_id, photo=file_obj, caption=text[:1020], reply_markup=kb)
            else:
                sent = await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)
            await track_and_purge_bot_messages(chat_id, sent.message_id, keep_latest=3)
        except Exception as exc:
            log.warning("Erreur envoi notification admin %s : %s", adm_str, exc)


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
            "minDeposit": MIN_DEPOSIT,
            "signupBonus": SIGNUP_BONUS,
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
                "INSERT INTO users (name, phone, pw_hash, session_token, balance, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name, phone, pw_hash, token, SIGNUP_BONUS, now),
            )
            user = conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()
            conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user["id"], "bonus", "Bonus de bienvenue (inscription)", SIGNUP_BONUS, "BONUS-100", "Approuvé ✅", "{}", now),
            )
            payload = serialize_user(conn, user)
    except sqlite3.IntegrityError:
        return web.json_response(
            {"ok": False, "error": "Ce numéro NatCash est déjà enregistré. Connectez-vous."},
            status=409,
        )

    await notify_admin(f"🆕 #{name} a créé un compte (+100 HTG bonus)\n• NatCash : +509 {phone}")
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
            if amount <= 0 or len(transcode) < 6:
                return web.json_response(
                    {"ok": False, "error": "Montant et transcode NatCash requis (Minimum dépôt 150 Goudes)."},
                    status=400,
                )
            below_min = amount < MIN_DEPOSIT
            conn.execute("UPDATE users SET pending = pending + ? WHERE id = ?", (amount, uid))
            status_txt = "Sous minimum 150 HTG — Vérification admin" if below_min else "Vérification admin"
            cur = conn.execute(
                "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, "deposit", "Dépôt NatCash", amount, transcode, status_txt, json.dumps({"amount": amount, "transcode": transcode}), now),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            min_note = "\n⚠️ ATTENTION : montant inférieur au minimum de 150 Goudes !" if below_min else ""
            asyncio.create_task(
                notify_admin(
                    f"💰 #{user['name']} veut déposer via NatCash\n• Montant : {amount:.0f} HTG\n• Transcode : {transcode}{min_note}",
                    tx_id=tx_id,
                    photo_bytes=photo_bytes,
                    filename=photo_name,
                )
            )
            return web.json_response({"ok": True, "belowMin": below_min, "user": updated})

        if op_type == "plan":
            pack_id = str(data.get("packId") or "1")
            plan_name = (data.get("planName") or "Pack VIP").strip()
            item_name = (data.get("itemName") or "Article VIP").strip()
            cost = float(data.get("cost", 500))
            total_return = float(data.get("totalReturn", 800))

            try:
                done_packs = json.loads(user["completed_packs"] or "[]")
            except Exception:
                done_packs = []
            done_str = [str(x) for x in done_packs]
            if pack_id in done_str:
                return web.json_response(
                    {"ok": False, "error": "Vous avez déjà fait ce pack VIP (1 fois maximum par pack)."},
                    status=400,
                )

            if float(user["balance"]) < cost:
                return web.json_response({"ok": False, "error": f"Solde insuffisant ({cost:.0f} HTG requis)."}, status=400)

            done_str.append(pack_id)
            conn.execute(
                "UPDATE users SET balance = balance - ?, active_task_locked = 1, completed_packs = ? WHERE id = ?",
                (cost, json.dumps(done_str), uid),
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
                    json.dumps({"totalReturn": total_return, "itemName": item_name, "packId": pack_id}),
                    now,
                ),
            )
            tx_id = cur.lastrowid
            updated = serialize_user(conn, conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone())
            asyncio.create_task(
                notify_admin(
                    f"🛒 #{user['name']} a confirmé sa commande VIP\n• Pack : {plan_name}\n• Article panier : {item_name}\n• Montant : {cost:.0f} HTG → Retour prévu : {total_return:.0f} HTG\n• Validation admin prévue sous ~2h.",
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


async def api_admin_export(request: web.Request):
    pin = (request.query.get("pin") or request.headers.get("X-Admin-Pin") or "").strip().lower()
    if pin != ADMIN_PIN:
        return web.json_response({"ok": False, "error": "PIN admin invalide."}, status=401)
    payload = build_backup_payload()
    return web.json_response(payload, dumps=lambda obj: json.dumps(obj, ensure_ascii=False, indent=2))


async def api_admin_restore(request: web.Request):
    pin = (request.query.get("pin") or request.headers.get("X-Admin-Pin") or "").strip().lower()
    body_text = ""

    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "pin":
                pin = (await part.text()).strip().lower()
            elif part.name in ("file", "backup", "json"):
                raw_bytes = await part.read(decode=False)
                body_text = raw_bytes.decode("utf-8", errors="replace")
    else:
        raw_body = await request.text()
        body_text = raw_body.strip()
        try:
            maybe_obj = json.loads(body_text)
            if isinstance(maybe_obj, dict) and "pin" in maybe_obj and "users" not in maybe_obj:
                pin = str(maybe_obj.get("pin", "")).strip().lower()
                body_text = json.dumps(maybe_obj.get("data", {}))
        except Exception:
            pass

    if pin != ADMIN_PIN:
        return web.json_response({"ok": False, "error": "PIN admin invalide."}, status=401)

    try:
        parsed = json.loads(body_text)
        users_count, tx_count = apply_backup_payload(parsed)
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"Erreur de restauration : {exc}"}, status=400)

    return web.json_response({
        "ok": True,
        "usersRestored": users_count,
        "transactionsRestored": tx_count,
    })


# ───────────────────────────── Helpers Photo & Telegram ─────────────────────────────
async def _extract_photo_data_url(message: Message) -> str | None:
    if not bot:
        return None
    target_msg = message.reply_to_message if (not message.photo and message.reply_to_message and message.reply_to_message.photo) else message
    if not target_msg.photo:
        return None
    largest = target_msg.photo[-1]
    file_info = await bot.get_file(largest.file_id)
    buf = await bot.download_file(file_info.file_path)
    raw = buf.read()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _find_user_by_tag_or_id(conn: sqlite3.Connection, target_raw: str) -> sqlite3.Row | None:
    cleaned = target_raw.lstrip("#").strip()
    if cleaned.isdigit():
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(cleaned),)).fetchone()
        if row:
            return row
    return conn.execute("SELECT * FROM users WHERE LOWER(name) = LOWER(?) LIMIT 1", (cleaned,)).fetchone()


async def send_admin_reply(message: Message, text: str, reply_markup: InlineKeyboardMarkup | None = None, keep_latest: int = 2):
    sent = await message.answer(text, reply_markup=reply_markup)
    await track_and_purge_bot_messages(message.chat.id, sent.message_id, keep_latest=keep_latest)
    return sent


@dp.message(CommandStart())
async def cmd_start(message: Message):
    if not is_authorized_admin(message.chat.id):
        await message.answer("🔒 Bot privé B2K Pay — accès réservé.")
        return
    await send_admin_reply(message, "🎛️ Espace Administrateur B2K Pay :", reply_markup=main_menu_keyboard())


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    raw = (message.text or "").strip()
    code = raw[len("/admin") :].strip().lower()
    if code != ADMIN_PIN:
        await message.answer("🔒 Accès refusé.")
        return

    ok, msg = add_authorized_admin(str(message.chat.id))
    if not ok:
        await message.answer(f"🔒 {msg}")
        return

    await send_admin_reply(message, f"✅ {msg}\nMenu principal :", reply_markup=main_menu_keyboard())


@dp.message(Command("autoriser"))
async def cmd_autoriser(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    target_id = (message.text or "")[len("/autoriser") :].strip()
    ok, msg = add_authorized_admin(target_id)
    await send_admin_reply(message, ("✅ " if ok else "❌ ") + msg, reply_markup=main_menu_keyboard())


@dp.message(Command("menu"))
async def cmd_menu(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    await send_admin_reply(message, "🎛️ Menu B2K Pay :", reply_markup=main_menu_keyboard())


@dp.message(Command("sauvegarde"))
async def cmd_sauvegarde(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    arg = (message.text or "")[len("/sauvegarde") :].strip().lower()
    cur = get_cfg("auto_backup_daily", "off")

    if arg in ("on", "actif", "activer", "1"):
        nxt = "on"
    elif arg in ("off", "inactif", "desactiver", "désactiver", "0"):
        nxt = "off"
    else:
        nxt = "off" if cur == "on" else "on"

    set_cfg("auto_backup_daily", nxt)
    if nxt == "on":
        set_cfg("last_backup_at", str(int(time.time())))
        await send_admin_reply(
            message,
            "💾 Sauvegarde automatique quotidienne ACTIVÉE (toutes les 24h).\nEnvoi d'une sauvegarde immédiate...",
            reply_markup=main_menu_keyboard(),
        )
        await send_backup_to_admins("💾 Sauvegarde B2K Pay (activation)")
    else:
        await send_admin_reply(
            message,
            "💾 Sauvegarde automatique quotidienne DÉSACTIVÉE.",
            reply_markup=main_menu_keyboard(),
        )


@dp.message(Command("exportjson"))
async def cmd_exportjson(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    payload = build_backup_payload()
    raw_json = json.dumps(payload, ensure_ascii=False, indent=2)
    doc = BufferedInputFile(raw_json.encode("utf-8"), filename="backup_b2k.json")
    await message.answer_document(
        document=doc,
        caption=f"📦 Sauvegarde B2K Pay ({len(payload['users'])} comptes, {len(payload['transactions'])} transactions).\nGardez ce fichier en lieu sûr.",
    )


@dp.message(Command("restorejson"))
async def cmd_restorejson(message: Message):
    if not is_authorized_admin(message.chat.id):
        return

    json_text = ""
    reply = message.reply_to_message

    if reply and reply.document and bot:
        file_info = await bot.get_file(reply.document.file_id)
        buf = await bot.download_file(file_info.file_path)
        json_text = buf.read().decode("utf-8", errors="replace")
    elif reply and reply.text:
        json_text = reply.text.strip()
    else:
        raw_after_cmd = (message.text or "")[len("/restorejson") :].strip()
        if raw_after_cmd:
            json_text = raw_after_cmd

    if not json_text:
        await send_admin_reply(
            message,
            "Répondez avec `/restorejson` à un message ou fichier JSON de sauvegarde (ou collez le JSON après `/restorejson`).",
            reply_markup=main_menu_keyboard(),
        )
        return

    try:
        parsed = json.loads(json_text)
        users_count, tx_count = apply_backup_payload(parsed)
    except Exception as exc:
        await send_admin_reply(message, f"❌ Échec de la restauration : {exc}", reply_markup=main_menu_keyboard())
        return

    await send_admin_reply(
        message,
        f"✅ Restauration réussie : {users_count} comptes et {tx_count} transactions remis dans la base.",
        reply_markup=main_menu_keyboard(),
    )


@dp.message(Command("setphoto"))
async def cmd_setphoto(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    data_url = await _extract_photo_data_url(message)
    if not data_url:
        await send_admin_reply(
            message,
            "Envoyez une photo avec la légende `/setphoto tache 1`, `/setphoto vip 1` ou `/setphoto quiz` (ou répondez `/setphoto ...` à une photo).",
            reply_markup=main_menu_keyboard(),
        )
        return

    caption = (message.caption or message.text or "")
    parts = caption.replace("/setphoto", "", 1).strip().split()
    if not parts:
        await send_admin_reply(message, "Précisez : `tache <ID>`, `vip <ID>` ou `quiz`.", reply_markup=main_menu_keyboard())
        return

    kind = parts[0].lower()
    if kind in ("tache", "task") and len(parts) >= 2 and parts[1].isdigit():
        tid = int(parts[1])
        with get_db() as conn:
            conn.execute("UPDATE tasks SET photo_b64 = ? WHERE id = ?", (data_url, tid))
        await send_admin_reply(message, f"🖼️ Photo ajoutée à la tâche #{tid}.", reply_markup=main_menu_keyboard())
    elif kind == "vip" and len(parts) >= 2 and parts[1].isdigit():
        vid = int(parts[1])
        with get_db() as conn:
            conn.execute("UPDATE vip_packs SET photo_b64 = ? WHERE id = ?", (data_url, vid))
        await send_admin_reply(message, f"🖼️ Photo ajoutée au pack VIP #{vid}.", reply_markup=main_menu_keyboard())
    elif kind == "quiz":
        raw_q = get_cfg("quiz", "")
        if not raw_q:
            await send_admin_reply(message, "Aucun quiz actif.", reply_markup=main_menu_keyboard())
            return
        q_obj = json.loads(raw_q)
        q_obj["photo"] = data_url
        set_cfg("quiz", json.dumps(q_obj, ensure_ascii=False))
        await send_admin_reply(message, "🖼️ Photo ajoutée au quiz actif.", reply_markup=main_menu_keyboard())
    else:
        await send_admin_reply(message, "Format : `/setphoto tache 1`, `/setphoto vip 1` ou `/setphoto quiz`.", reply_markup=main_menu_keyboard())


@dp.message(Command("offre"))
async def cmd_offre(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/offre") :].strip()
    parts = raw.split(None, 1)
    if len(parts) < 2:
        await send_admin_reply(message, "Usage : `/offre #ruben Offre spéciale 30% !`", reply_markup=main_menu_keyboard())
        return
    tag, msg_txt = parts[0], parts[1].strip()
    with get_db() as conn:
        u = _find_user_by_tag_or_id(conn, tag)
        if not u:
            await send_admin_reply(message, "❌ Membre introuvable.", reply_markup=main_menu_keyboard())
            return
        conn.execute("UPDATE users SET special_offer = ? WHERE id = ?", (msg_txt, u["id"]))
    await send_admin_reply(message, f"⭐ Offre enregistrée pour #{u['name']} :\n{msg_txt}", reply_markup=main_menu_keyboard())


@dp.callback_query(F.data.startswith("menu:"))
async def cb_menu(callback: CallbackQuery):
    if not is_authorized_admin(callback.message.chat.id):
        await callback.answer("Non autorisé", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    cid = callback.message.chat.id
    await callback.answer()

    if get_cfg("auto_delete", "on") == "on":
        try:
            await callback.message.delete()
        except Exception:
            pass

    if action == "task":
        ADMIN_WIZARDS[cid] = {"mode": "task", "step": "kind", "data": {}}
        await send_admin_reply(callback.message, "📋 Assistant Tâche : quel est votre genre de tâche ?")
    elif action == "quiz":
        ADMIN_WIZARDS[cid] = {"mode": "quiz", "step": "question", "data": {}}
        await send_admin_reply(callback.message, "🧠 Voulez-vous ajouter un quiz ? Écrivez la question :")
    elif action == "vip":
        ADMIN_WIZARDS[cid] = {"mode": "vip", "step": "item", "data": {}}
        await send_admin_reply(callback.message, "🛒 Assistant VIP : quel genre de VIP / article ?")
    elif action == "annonce":
        ADMIN_WIZARDS[cid] = {"mode": "annonce", "step": "text", "data": {}}
        await send_admin_reply(callback.message, "📢 Écrivez le texte de l'annonce :")
    elif action == "offer":
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="⭐ Offre / Bénéfice à un membre", callback_data="offer_mode:promo")],
                [InlineKeyboardButton(text="💵 Envoyer un bonus (HTG / %)", callback_data="offer_mode:bonus")],
            ]
        )
        await send_admin_reply(callback.message, "🎁 Choisissez le type d'offre :", reply_markup=kb)
    elif action == "autodel":
        cur = get_cfg("auto_delete", "on")
        nxt = "off" if cur == "on" else "on"
        set_cfg("auto_delete", nxt)
        await send_admin_reply(
            callback.message,
            f"🧹 Auto-Delete : {'ACTIF' if nxt == 'on' else 'DÉSACTIVÉ'}",
            reply_markup=main_menu_keyboard(),
        )
    elif action == "members":
        with get_db() as conn:
            rows = conn.execute("SELECT id, name, phone, balance, pending FROM users ORDER BY balance DESC, id DESC LIMIT 30").fetchall()
        lines = ["👥 Membres B2K Pay :\n"] + [
            f"• #{r['name']} (ID {r['id']} · +509 {r['phone']}) — {float(r['balance']):.0f} HTG"
            for r in rows
        ]
        await send_admin_reply(callback.message, "\n".join(lines) if rows else "Aucun membre.", reply_markup=main_menu_keyboard())
    elif action == "history":
        with get_db() as conn:
            rows = conn.execute(
                "SELECT t.id, t.tx_type, t.amount, t.ref, t.status, u.name FROM transactions t JOIN users u ON u.id = t.user_id ORDER BY t.id DESC LIMIT 25"
            ).fetchall()
        valides = [f"• #{r['id']} #{r['name']} [{r['tx_type']}] {float(r['amount']):+.0f} HTG ({r['ref']})" for r in rows if "Approuvé" in r["status"]]
        non_valides = [f"• #{r['id']} #{r['name']} [{r['tx_type']}] {float(r['amount']):+.0f} HTG ({r['status']})" for r in rows if "Approuvé" not in r["status"]]
        txt = (
            "📜 Historique Transactions\n\n⏳ NON VALIDÉS :\n"
            + ("\n".join(non_valides[:12]) if non_valides else "Aucun")
            + "\n\n✅ VALIDÉS :\n"
            + ("\n".join(valides[:12]) if valides else "Aucun")
        )
        await send_admin_reply(callback.message, txt[:4000], reply_markup=main_menu_keyboard())


@dp.callback_query(F.data.startswith("offer_mode:"))
async def cb_offer_mode(callback: CallbackQuery):
    if not is_authorized_admin(callback.message.chat.id):
        await callback.answer("Non autorisé", show_alert=True)
        return
    mode = callback.data.split(":", 1)[1]
    cid = callback.message.chat.id
    await callback.answer()
    if get_cfg("auto_delete", "on") == "on":
        try:
            await callback.message.delete()
        except Exception:
            pass
    if mode == "promo":
        ADMIN_WIZARDS[cid] = {"mode": "offer_promo", "step": "target", "data": {}}
        await send_admin_reply(callback.message, "Écrivez le #nom ou l'ID du membre (ex: #ruben ou 1) :")
    else:
        ADMIN_WIZARDS[cid] = {"mode": "offer_bonus", "step": "target", "data": {}}
        await send_admin_reply(callback.message, "Écrivez le #nom ou l'ID du membre pour le bonus (ex: #ruben ou 1) :")


@dp.message(Command("deltache"))
async def cmd_deltache(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/deltache") :].strip()
    with get_db() as conn:
        if not raw:
            rows = conn.execute("SELECT id, title, reward FROM tasks WHERE active = 1 ORDER BY id DESC").fetchall()
            txt = "\n".join([f"• ID {r['id']} — {r['title']} (+{float(r['reward']):.0f} HTG)" for r in rows]) or "Aucune tâche active."
            await send_admin_reply(message, f"Envoyez /deltache ID (ex: /deltache 1) :\n{txt}", reply_markup=main_menu_keyboard())
            return
        try:
            tid = int("".join(ch for ch in raw if ch.isdigit()))
        except ValueError:
            await send_admin_reply(message, "❌ ID invalide.", reply_markup=main_menu_keyboard())
            return
        conn.execute("UPDATE tasks SET active = 0 WHERE id = ?", (tid,))
    await send_admin_reply(message, f"🗑️ Tâche #{tid} supprimée.", reply_markup=main_menu_keyboard())


@dp.message(Command("delquiz"))
async def cmd_delquiz(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    set_cfg("quiz", "")
    await send_admin_reply(message, "🗑️ Quiz supprimé.", reply_markup=main_menu_keyboard())


@dp.message(Command("delannonce"))
async def cmd_delannonce(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    set_cfg("announcement", "")
    await send_admin_reply(message, "🗑️ Annonce supprimée.", reply_markup=main_menu_keyboard())


@dp.message(Command("delvip"))
async def cmd_delvip(message: Message):
    if not is_authorized_admin(message.chat.id):
        return
    raw = (message.text or "")[len("/delvip") :].strip()
    with get_db() as conn:
        if not raw:
            rows = conn.execute("SELECT id, name, item_name, cost, profit FROM vip_packs WHERE active = 1").fetchall()
            txt = "\n".join([f"• ID {r['id']} — {r['name']} ({float(r['cost']):.0f} HTG)" for r in rows]) or "Aucun pack VIP actif."
            await send_admin_reply(message, f"Envoyez /delvip ID (ex: /delvip 1) :\n{txt}", reply_markup=main_menu_keyboard())
            return
        try:
            vid = int("".join(ch for ch in raw if ch.isdigit()))
        except ValueError:
            await send_admin_reply(message, "❌ ID invalide.", reply_markup=main_menu_keyboard())
            return
        conn.execute("UPDATE vip_packs SET active = 0 WHERE id = ?", (vid,))
    await send_admin_reply(message, f"🗑️ Pack VIP #{vid} supprimé.", reply_markup=main_menu_keyboard())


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

    if mode == "annonce":
        ADMIN_WIZARDS.pop(message.chat.id, None)
        set_cfg("announcement", txt)
        await send_admin_reply(message, f"📢 Annonce publiée :\n{txt}", reply_markup=main_menu_keyboard())
        return

    if mode == "offer_promo":
        if step == "target":
            data["target"] = txt
            wiz["step"] = "msg"
            await send_admin_reply(message, "Écrivez l'offre ou le bénéfice à afficher à ce membre :")
            return
        if step == "msg":
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                u = _find_user_by_tag_or_id(conn, data["target"])
                if not u:
                    await send_admin_reply(message, "❌ Membre introuvable.", reply_markup=main_menu_keyboard())
                    return
                conn.execute("UPDATE users SET special_offer = ? WHERE id = ?", (txt, u["id"]))
            await send_admin_reply(message, f"⭐ Offre envoyée à #{u['name']} :\n{txt}", reply_markup=main_menu_keyboard())
            return

    if mode == "offer_bonus":
        if step == "target":
            data["target"] = txt
            wiz["step"] = "amount"
            await send_admin_reply(message, "Indiquez un montant en HTG (ex: 100) ou un pourcentage (ex: 50%) :")
            return
        if step == "amount":
            ADMIN_WIZARDS.pop(message.chat.id, None)
            now = int(time.time())
            with get_db() as conn:
                u = _find_user_by_tag_or_id(conn, data["target"])
                if not u:
                    await send_admin_reply(message, "❌ Membre introuvable.", reply_markup=main_menu_keyboard())
                    return
                if "%" in txt:
                    pct = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "0")
                    bonus_htg = round(float(u["balance"]) * (pct / 100.0), 2)
                    label_bonus = f"Bonus spécial ({pct:g}%)"
                else:
                    bonus_htg = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "100")
                    label_bonus = f"Bonus spécial (+{bonus_htg:.0f} HTG)"

                conn.execute("UPDATE users SET balance = balance + ?, special_offer = ? WHERE id = ?", (bonus_htg, f"Vous avez reçu un {label_bonus} !", u["id"]))
                conn.execute(
                    "INSERT INTO transactions (user_id, tx_type, label, amount, ref, status, meta, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (u["id"], "bonus", label_bonus, bonus_htg, f"BON-{now % 10000}", "Approuvé ✅", "{}", now),
                )
            await send_admin_reply(message, f"💵 Bonus envoyé à #{u['name']} : +{bonus_htg:.0f} HTG ({label_bonus})", reply_markup=main_menu_keyboard())
            return

    if mode == "quiz":
        if step == "question":
            data["question"] = txt
            wiz["step"] = "count"
            await send_admin_reply(message, "Combien de réponses voulez-vous mettre ? Répondez 2 ou 4.")
            return
        if step == "count":
            cnt = 2 if txt.startswith("2") else 4
            data["count"] = cnt
            data["options"] = []
            wiz["step"] = "option_1"
            await send_admin_reply(message, f"Écrivez la réponse n°1 (sur {cnt}) :")
            return
        if step.startswith("option_"):
            idx = int(step.split("_")[1])
            cnt = data["count"]
            data["options"].append(txt)
            if idx < cnt:
                wiz["step"] = f"option_{idx + 1}"
                await send_admin_reply(message, f"Écrivez la réponse n°{idx + 1} (sur {cnt}) :")
            else:
                wiz["step"] = "correct"
                opts_preview = "\n".join([f"{i + 1}. {o}" for i, o in enumerate(data["options"])])
                await send_admin_reply(message, f"Numéro de la bonne réponse (1 à {cnt}) :\n{opts_preview}")
            return
        if step == "correct":
            try:
                c_idx = max(0, min(data["count"] - 1, int(txt) - 1))
            except ValueError:
                c_idx = 0
            data["correctIndex"] = c_idx
            wiz["step"] = "reward"
            await send_admin_reply(message, "Quel gain en HTG recevra la personne ? (Ex: 15)")
            return
        if step == "reward":
            try:
                rew = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "15")
            except ValueError:
                rew = 15.0
            data["reward"] = rew
            wiz["step"] = "photo"
            await send_admin_reply(message, "Envoyez une photo pour le quiz ou répondez non :")
            return
        if step == "photo":
            photo_url = await _extract_photo_data_url(message)
            data["photo"] = photo_url or ""
            wiz["step"] = "publish"
            opts_preview = "\n".join([f"• {o}" for o in data["options"]])
            await send_admin_reply(
                message,
                f"Récapitulatif :\n• Question : {data['question']}\n{opts_preview}\n"
                f"• Bonne réponse : {data['options'][data['correctIndex']]}\n• Gain : +{data['reward']:.0f} HTG\n"
                f"• Photo : {'Oui' if data['photo'] else 'Non'}\n\nPublier ? Répondez oui ou non.",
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
                    "photo": data.get("photo") or "",
                }
                set_cfg("quiz", json.dumps(quiz_obj, ensure_ascii=False))
                await send_admin_reply(message, "✅ Quiz publié sur le site !", reply_markup=main_menu_keyboard())
            else:
                await send_admin_reply(message, "❌ Publication annulée.", reply_markup=main_menu_keyboard())
            return

    if mode == "task":
        if step == "kind":
            data["title"] = txt
            wiz["step"] = "need_link"
            await send_admin_reply(message, "Ajoutez le lien ou répondez non s'il n'y a pas de lien :")
            return
        if step == "need_link":
            data["link"] = "" if txt.lower() in ("non", "no", "aucun", "sans") else txt
            wiz["step"] = "reward"
            await send_admin_reply(message, "Combien d'argent (en HTG) pour cette tâche ? (Ex: 15)")
            return
        if step == "reward":
            try:
                rew = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "15")
            except ValueError:
                rew = 15.0
            data["reward"] = rew
            wiz["step"] = "photo"
            await send_admin_reply(message, "Envoyez une photo pour cette tâche ou répondez non :")
            return
        if step == "photo":
            photo_url = await _extract_photo_data_url(message) or ""
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO tasks (title, description, reward, link, photo_b64) VALUES (?, ?, ?, ?, ?)",
                    (data["title"], "Effectuez l'action demandée puis envoyez votre capture photo.", float(data["reward"]), data.get("link") or "", photo_url),
                )
            await send_admin_reply(message, f"✅ Tâche publiée : {data['title']} (+{float(data['reward']):.0f} HTG)", reply_markup=main_menu_keyboard())
            return

    if mode == "vip":
        if step == "item":
            data["item_name"] = txt
            data["name"] = f"VIP · {txt}"
            wiz["step"] = "cost"
            await send_admin_reply(message, "Quel est le prix / mise du pack VIP en HTG ? (Ex: 800)")
            return
        if step == "cost":
            try:
                cost = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "800")
            except ValueError:
                cost = 800.0
            data["cost"] = cost
            wiz["step"] = "profit"
            await send_admin_reply(message, "Quel profit en HTG voulez-vous donner après validation ? (Ex: 250)")
            return
        if step == "profit":
            try:
                profit = float("".join(ch for ch in txt if ch.isdigit() or ch == ".") or "250")
            except ValueError:
                profit = 250.0
            data["profit"] = profit
            data["total_return"] = float(data["cost"]) + profit
            wiz["step"] = "photo"
            await send_admin_reply(message, "Envoyez une photo pour ce pack VIP ou répondez non :")
            return
        if step == "photo":
            photo_url = await _extract_photo_data_url(message) or ""
            ADMIN_WIZARDS.pop(message.chat.id, None)
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO vip_packs (name, item_name, cost, profit, total_return, photo_b64) VALUES (?, ?, ?, ?, ?, ?)",
                    (data["name"], data["item_name"], float(data["cost"]), float(data["profit"]), float(data["total_return"]), photo_url),
                )
            await send_admin_reply(
                message,
                f"✅ Pack VIP créé : {data['item_name']} ({float(data['cost']):.0f} HTG → +{float(data['profit']):.0f} HTG profit)",
                reply_markup=main_menu_keyboard(),
            )
            return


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
        if "Approuvé" in tx["status"] or "Refusé" in tx["status"]:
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
                pack_id = str(meta.get("packId", ""))
                u_row = conn.execute("SELECT completed_packs FROM users WHERE id = ?", (uid,)).fetchone()
                done_list = [str(x) for x in json.loads((u_row["completed_packs"] if u_row else "[]") or "[]") if str(x) != pack_id]
                conn.execute("UPDATE users SET balance = balance + ?, active_task_locked = 0, completed_packs = ? WHERE id = ?", (amt, json.dumps(done_list), uid))
            elif tx_type == "withdraw":
                amt = float(meta.get("amount", abs(tx["amount"])))
                conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, uid))
            conn.execute("UPDATE transactions SET status = 'Refusé ❌' WHERE id = ?", (tx_id,))
            status_label = "❌ REFUSÉ"

    await callback.answer(status_label)
    if get_cfg("auto_delete", "on") == "on":
        try:
            await callback.message.delete()
            await track_and_purge_bot_messages(callback.message.chat.id, keep_latest=2)
            return
        except Exception:
            pass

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
    asyncio.create_task(daily_backup_loop())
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
    app.router.add_get("/api/admin/export", api_admin_export)
    app.router.add_post("/api/admin/restore", api_admin_restore)

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("B2K Pay démarré sur le port %s", PORT)
    await run_bot()


if __name__ == "__main__":
    asyncio.run(main())
