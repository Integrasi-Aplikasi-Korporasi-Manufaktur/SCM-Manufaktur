import os
from contextlib import contextmanager

import pymysql
from flask import g
from pymysql.constants import FIELD_TYPE

# DECIMAL -> float dan DATE/DATETIME -> string ISO, supaya JSON ke CRM/HRM/Keuangan rapi.
_conv = pymysql.converters.conversions.copy()
_conv[FIELD_TYPE.NEWDECIMAL] = float
for _t in (FIELD_TYPE.DATE, FIELD_TYPE.DATETIME, FIELD_TYPE.TIMESTAMP):
    _conv[_t] = str


def get_db():
    if "db" not in g:
        g.db = pymysql.connect(
            host=os.getenv("DB_HOST", "127.0.0.1"),
            port=int(os.getenv("DB_PORT", "3306")),
            user=os.getenv("DB_USER", "root"),
            password=os.getenv("DB_PASSWORD", ""),
            database=os.getenv("DB_NAME", "scm_panata"),
            cursorclass=pymysql.cursors.DictCursor,
            conv=_conv,
        )
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def fetch_all(sql, args=()):
    with get_db().cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def fetch_one(sql, args=()):
    with get_db().cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchone()


@contextmanager
def transaction():
    """with transaction() as cur: ... -> commit kalau sukses, rollback kalau ada exception."""
    db = get_db()
    try:
        with db.cursor() as cur:
            yield cur
        db.commit()
    except Exception:
        db.rollback()
        raise


def log_integration(request_id, direction, partner, method, endpoint, payload, status_code, error=None):
    """Catat ke integration_logs lalu commit. Panggil SETELAH transaksi kamu sendiri di-commit."""
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO integration_logs (request_id, direction, partner, method, endpoint, payload, status_code, error)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (request_id, direction, partner, method, endpoint, payload, status_code, error),
        )
    db.commit()
