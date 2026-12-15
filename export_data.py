import json
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "b2k_pay.db"
OUT_PATH = Path(__file__).parent / "backup_b2k.json"


def export_all():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    data = {
        "users": [dict(r) for r in conn.execute("SELECT * FROM users").fetchall()],
        "transactions": [dict(r) for r in conn.execute("SELECT * FROM transactions").fetchall()],
        "site_config": [dict(r) for r in conn.execute("SELECT * FROM site_config").fetchall()],
        "tasks": [dict(r) for r in conn.execute("SELECT * FROM tasks").fetchall()],
        "vip_packs": [dict(r) for r in conn.execute("SELECT * FROM vip_packs").fetchall()],
    }
    conn.close()

    OUT_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Export terminé : {OUT_PATH} ({len(data['users'])} comptes)")


if __name__ == "__main__":
    export_all()
