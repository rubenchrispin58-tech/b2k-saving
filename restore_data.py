import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "b2k_pay.db"
BACKUP_PATH = Path(__file__).parent / "backup_b2k.json"


def restore_all():
    if not BACKUP_PATH.exists():
        print("Fichier backup_b2k.json introuvable.")
        return

    raw = json.loads(BACKUP_PATH.read_text(encoding="utf-8"))
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    with conn:
        for cfg in raw.get("site_config", []):
            conn.execute(
                "INSERT INTO site_config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (cfg["key"], cfg["value"]),
            )

        for u in raw.get("users", []):
            existing = conn.execute("SELECT id FROM users WHERE phone = ?", (u["phone"],)).fetchone()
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
                        u["name"],
                        u["pw_hash"],
                        u.get("session_token"),
                        u.get("balance", 0),
                        u.get("pending", 0),
                        u.get("missions_earned", 0),
                        u.get("active_task_locked", 0),
                        u.get("quiz_answered_id", ""),
                        u.get("special_offer", ""),
                        u.get("completed_packs", "[]"),
                        u["phone"],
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
                        u["name"],
                        u["phone"],
                        u["pw_hash"],
                        u.get("session_token"),
                        u.get("balance", 100),
                        u.get("pending", 0),
                        u.get("missions_earned", 0),
                        u.get("active_task_locked", 0),
                        u.get("quiz_answered_id", ""),
                        u.get("special_offer", ""),
                        u.get("completed_packs", "[]"),
                        u.get("created_at", 0),
                    ),
                )

        # Recharge l'historique des transactions proprement par numéro de téléphone
        phone_to_id = {
            r["phone"]: r["id"] for r in conn.execute("SELECT id, phone FROM users").fetchall()
        }
        old_id_to_phone = {
            u["id"]: u["phone"] for u in raw.get("users", []) if "id" in u and "phone" in u
        }

        conn.execute("DELETE FROM transactions")
        for tx in raw.get("transactions", []):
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
                        tx["tx_type"],
                        tx["label"],
                        tx["amount"],
                        tx["ref"],
                        tx["status"],
                        tx.get("meta", "{}"),
                        tx.get("created_at", 0),
                    ),
                )

    conn.close()
    print("Restauration terminée.")


if __name__ == "__main__":
    restore_all()
