"""OAuth client_credentials: registrasi client + token opaque (hash SHA-256 di DB).

Secret client hanya disimpan sebagai hash scrypt (werkzeug, pola password user).
Nilai plaintext diambil dari env saat seed (database/migrate.py), default "demo".
"""
import hashlib
import os
import secrets

from werkzeug.security import check_password_hash, generate_password_hash

# (client_id, env secret, scopes, partner untuk log/gerbang lama)
CLIENTS = [
    ("crm_kel7", "SCM_CLIENT_CRM_KEL7_SECRET", ("read", "write"), "CRM"),
    ("hrm_kel12", "SCM_CLIENT_HRM_KEL12_SECRET", ("read", "lembur:read"), "HRM"),
    ("keuangan", "SCM_CLIENT_KEUANGAN_SECRET", ("read", "write"), "FINANCE"),  # Keuangan juga membaca katalog produk
]
PARTNER_OF = {cid: partner for cid, _, _, partner in CLIENTS}
TOKEN_TTL = 3600


def seed_clients(cur):
    """Upsert client terdaftar; secret dari env, kosong -> "demo". Idempoten."""
    for client_id, env, scopes, _ in CLIENTS:
        secret = os.getenv(env) or "demo"
        cur.execute(
            "INSERT INTO oauth_clients (client_id, secret_hash, scopes) VALUES (%s, %s, %s)"
            " ON DUPLICATE KEY UPDATE secret_hash = VALUES(secret_hash), scopes = VALUES(scopes)",
            (client_id, generate_password_hash(secret, method="scrypt"), " ".join(scopes)))


def verify_client(row, secret):
    return row is not None and check_password_hash(row["secret_hash"], secret)


def new_token():
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()
