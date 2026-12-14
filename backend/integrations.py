"""Panggilan keluar dari SCM ke CRM / HRM / FINANCE. Semua lewat send() supaya tercatat di integration_logs.

Auth per partner: {P}_CLIENT_ID + {P}_CLIENT_SECRET -> token dari POST {P}_API_URL/oauth/token
(grant_type client_credentials), dicache sampai menjelang expires_in; 401 -> minta token baru & ulangi sekali.
"""
import json
import os
import time
import uuid

import requests
from flask import g

from backend.db import log_integration

_tokens = {}  # partner -> (access_token, expires_at)


def _bearer(partner, base_url):
    token, expires_at = _tokens.get(partner, (None, 0))
    if token and time.time() < expires_at:
        return token
    resp = requests.post(f"{base_url}/oauth/token", timeout=10, json={
        "client_id": os.getenv(f"{partner}_CLIENT_ID", ""),
        "client_secret": os.getenv(f"{partner}_CLIENT_SECRET", ""),
        "grant_type": "client_credentials"})
    resp.raise_for_status()
    body = resp.json()
    _tokens[partner] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)) - 60)
    return body["access_token"]


def send(partner, method, path, payload=None, idempotency_key=None):
    """partner: 'CRM' | 'HRM' | 'FINANCE'. Kembalikan requests.Response, atau None kalau partner tak terjangkau.

    idempotency_key: wajib untuk mutasi ke Keuangan (mis. 'purchase-order:PO-0001'); kirim ulang dengan key
    yang sama aman, Keuangan membalas respons lama. Commit transaksimu dulu: log_integration melakukan commit.
    """
    try:  # panggilan dari worker/test tanpa request context tidak punya g
        request_id = g.get("request_id") or str(uuid.uuid4())
    except RuntimeError:
        request_id = str(uuid.uuid4())
    base_url = os.environ[f"{partner}_API_URL"].rstrip("/")
    if not os.getenv(f"{partner}_CLIENT_ID"):
        pesan = f"Auth {partner} kosong: isi {partner}_CLIENT_ID + {partner}_CLIENT_SECRET"
        log_integration(request_id, "OUT", partner, method, path,
                        json.dumps(payload) if payload is not None else None, None, pesan)
        return None
    resp = None
    for attempt in range(2):
        try:
            headers = {"Authorization": f"Bearer {_bearer(partner, base_url)}", "X-Request-ID": request_id,
                       "ngrok-skip-browser-warning": "true"}
            if idempotency_key:
                headers["Idempotency-Key"] = idempotency_key
            resp = requests.request(method, base_url + path, json=payload, headers=headers, timeout=10)
        except (requests.RequestException, KeyError, ValueError):
            resp = None
            break
        if resp.status_code != 401:
            break
        _tokens.pop(partner, None)  # token kedaluwarsa/ditolak: minta baru lalu ulangi sekali
    log_integration(request_id, "OUT", partner, method, path,
                    json.dumps(payload) if payload is not None else None,
                    resp.status_code if resp is not None else None)
    return resp


def ok(resp):
    return resp is not None and 200 <= resp.status_code < 300


def error_message(resp):
    """Pesan error dari format bersama {"error": {"code", "message"}}, atau {"detail"} (FastAPI, dipakai CRM)."""
    if resp is None:
        return "tidak bisa dihubungi"
    try:
        body = resp.json()
        err = body.get("error") or {"message": body.get("detail", "")}
        return f"{err.get('code', resp.status_code)}: {err.get('message', '')}".strip(": ")
    except (ValueError, AttributeError):
        return f"HTTP {resp.status_code}"
