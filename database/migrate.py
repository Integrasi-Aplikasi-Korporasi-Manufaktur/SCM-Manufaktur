"""Migrasi skema untuk database SCM yang sudah terisi (skema awal dari schema.sql).

Jalankan dengan environment DB_* yang sama dengan backend/db.py:

    python database/migrate.py

Idempotent: kolom yang sudah ada dilewati, jadi aman dijalankan ulang.
Database baru tidak perlu script ini; schema.sql sudah memuat semua kolom.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pymysql

# (tabel, kolom, definisi) yang ditambahkan setelah schema.sql pertama kali dipakai.
ADD_COLUMNS = [
    ("manpower_requests", "hrm_finance_budget_status", "VARCHAR(30) NULL"),
    ("manpower_requests", "hrm_hiring_status", "VARCHAR(30) NULL"),
]


def main() -> int:
    conn = pymysql.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "scm_panata"),
        cursorclass=pymysql.cursors.Cursor,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM information_schema.tables "
                        "WHERE table_schema = DATABASE() AND table_name = 'manpower_requests'")
            if not cur.fetchone()[0]:
                print("Tabel manpower_requests tidak ada; jalankan database/schema.sql dulu.")
                return 1
            for table, column, definition in ADD_COLUMNS:
                cur.execute(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                    (table, column),
                )
                if cur.fetchone()[0]:
                    print(f"lewati {table}.{column} (sudah ada)")
                    continue
                cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                print(f"tambah {table}.{column}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
