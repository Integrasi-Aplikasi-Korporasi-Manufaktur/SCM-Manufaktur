"""Migrasi skema untuk database SCM yang sudah terisi (skema awal dari schema.sql).

Jalankan dengan environment DB_* yang sama dengan backend/db.py:

    python database/migrate.py

Idempotent: kolom yang sudah ada dilewati, jadi aman dijalankan ulang.
Database baru: jalankan schema.sql lalu script ini sekali untuk membuat tabel OAuth
dan men-seed client terdaftar (secret dari env SCM_CLIENT_*_SECRET, default "demo";
hanya hash scrypt yang disimpan).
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
    ("purchase_orders", "approval_id", "BIGINT NULL"),
    ("production_costs", "approval_id", "BIGINT NULL"),
    ("production_costs", "approval_status", "VARCHAR(48) NULL"),
    ("quality_complaints", "approval_id", "BIGINT NULL"),
    ("quality_complaints", "approval_status", "VARCHAR(48) NULL"),
    ("integration_logs", "error", "VARCHAR(255) NULL"),
]

# ENUM status approval (202 gerbang manual Keuangan) + tabel dedupe callback; idempoten dijalankan ulang.
EXTRA_SQL = [
    "ALTER TABLE purchase_orders MODIFY status "
    "ENUM('PENDING_BUDGET','ORDERED','BUDGET_REJECTED','RECEIVED','PO_PENDING_APPROVAL') "
    "NOT NULL DEFAULT 'PENDING_BUDGET'",
    "ALTER TABLE purchase_orders MODIFY bill_status "
    "ENUM('MATCHED','UNPAID','PAID','VENDOR_BILL_PENDING_APPROVAL','VENDOR_BILL_REJECTED') NULL",
    "ALTER TABLE production_costs MODIFY approval_status VARCHAR(48) NULL",
    "ALTER TABLE quality_complaints MODIFY approval_status VARCHAR(48) NULL",
    """CREATE TABLE IF NOT EXISTS callback_idempotency (
        idempotency_key VARCHAR(255) NOT NULL PRIMARY KEY,
        payload_hash CHAR(64) NOT NULL,
        response_status INT NOT NULL,
        response_body TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS oauth_clients (
        client_id VARCHAR(64) NOT NULL PRIMARY KEY,
        secret_hash VARCHAR(255) NOT NULL,
        scopes VARCHAR(255) NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oauth_tokens (
        token_hash CHAR(64) NOT NULL PRIMARY KEY,
        client_id VARCHAR(64) NOT NULL,
        expires_at DATETIME NOT NULL,
        INDEX idx_oauth_tokens_client (client_id),
        FOREIGN KEY (client_id) REFERENCES oauth_clients(client_id))""",
    "ALTER TABLE users MODIFY role ENUM('ADMIN','PROCUREMENT','WAREHOUSE','MANAGER') NOT NULL",
    # akun manajer demo, password panata123 (hash sama dengan seed.sql)
    "INSERT IGNORE INTO users (username, password_hash, role, employee_id) VALUES ('manajer', "
    "'scrypt:32768:8:1$rY04WNX3gEf0b1ok$cc6989a870a30805e24838db998388113bb440cbcbdf3736cfe8cf0fad1eb018444574ad2e9d57c2b28b83df1b8584e717f7c3735d032d5247bb2fafea528edc', "
    "'MANAGER', NULL)",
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
            for sql in EXTRA_SQL:
                cur.execute(sql)
            print("ENUM approval + callback_idempotency dipastikan ada")
            from backend.oauth import seed_clients

            seed_clients(cur)
            print("oauth_clients di-seed dari env SCM_CLIENT_*_SECRET (default demo)")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
