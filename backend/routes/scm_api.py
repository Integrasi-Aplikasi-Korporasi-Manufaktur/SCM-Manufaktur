"""Endpoint yang DISEDIAKAN SCM untuk modul lain.

/v1/scm/...          dipanggil CRM (dibaca app/services/scm_client.py di repo CRM-Manufaktur)
/api/v1/external/... dipanggil Keuangan untuk callback (path ditetapkan di proposal-divisi/API-CONTRACT.md)
/v1/operasional/...  dipanggil HRM (rekap lembur), setelah minta token di /oauth/token
"""
import hmac
import os
import re
import uuid
from datetime import date

import pymysql
from flask import Blueprint, g, jsonify, request

from backend import complaints, procurement, workforce
from backend.db import fetch_all, fetch_one, log_integration, transaction
from backend.procurement import allocate, lock_needs

bp = Blueprint("scm_api", __name__, url_prefix="/v1/scm")
external = Blueprint("external_api", __name__, url_prefix="/api/v1/external")
ops = Blueprint("ops_api", __name__, url_prefix="/v1/operasional")
public = Blueprint("public_api", __name__)  # tanpa token: /oauth/token dan /health


def error(status, code, message):
    return jsonify({"error": {"code": code, "message": message, "request_id": g.get("request_id")}}), status


def _api_tokens():
    # API_TOKENS="CRM:kunci-crm,FINANCE:kunci-keuangan" -> {"CRM": "kunci-crm", ...}
    pairs = (pair.strip().partition(":") for pair in os.getenv("API_TOKENS", "").split(","))
    return {partner: key for partner, _, key in pairs if key}


def _partner_for(token):
    """Token menentukan siapa pemanggilnya."""
    return next((p for p, key in _api_tokens().items() if hmac.compare_digest(token, key)), None)


def authenticate():
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    token = (request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
             or request.headers.get("X-API-Key", "").strip())  # CRM bisa memakai salah satunya
    g.partner = _partner_for(token) if token else None
    if g.partner is None:
        return error(401, "UNAUTHORIZED", "Bearer token / X-API-Key tidak valid")


def log_inbound(resp):
    resp.headers["X-Request-ID"] = g.request_id
    if request.endpoint != "scm_api.integration_logs":  # melihat log tidak perlu dicatat
        log_integration(g.request_id, "IN", g.get("partner") or "UNKNOWN", request.method,
                        request.full_path.rstrip("?"), request.get_data(as_text=True) or None,
                        resp.status_code)
    return resp


for _bp in (bp, external, ops):
    _bp.before_request(authenticate)
    _bp.after_request(log_inbound)


# ---------- Katalog produk (CRM membaca) ----------

PRODUCT_COLS = "id AS product_id, name, category, 'pcs' AS unit, price, finished_stock, is_active"


@bp.get("/products")
def list_products():
    return jsonify({"data": fetch_all(f"SELECT {PRODUCT_COLS} FROM products WHERE is_active ORDER BY id")})


@bp.get("/products/<product_id>")
def get_product(product_id):
    row = fetch_one(f"SELECT {PRODUCT_COLS} FROM products WHERE id = %s AND is_active", (product_id,))
    return jsonify(row) if row else error(404, "NOT_FOUND", f"Produk {product_id} tidak ditemukan")


# ---------- Pesanan produksi dari CRM ----------

# production_request_id = order_id: CRM menyimpan nilai ini lalu memanggil GET /production-requests/{id}
PR_COLS = ("id, order_id AS production_request_id, order_id, requested_date, status,"
           " shipped_qty, shipped_at, shipment_no")


def _order_json(order_id):
    order = fetch_one(f"SELECT {PR_COLS} FROM production_requests WHERE order_id = %s", (order_id,))
    if not order:
        return None
    order["items"] = fetch_all("SELECT product_id, quantity FROM production_request_items"
                               " WHERE production_request_id = %s ORDER BY product_id", (order.pop("id"),))
    if len(order["items"]) == 1:  # bentuk lama (satu produk) tetap ada untuk klien yang membacanya
        order.update(order["items"][0])
    return order


def _parse_items(body):
    """items dari CRM [{product_id, quantity}], atau product_id + quantity datar. Kembalikan (items, pesan error)."""
    items = body.get("items")
    if not items and body.get("product_id") is not None:
        items = [{"product_id": body.get("product_id"), "quantity": body.get("quantity")}]
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        return None, "items wajib berisi minimal satu {product_id, quantity}"
    parsed = {}
    for i in items:
        product_id, quantity = i.get("product_id"), i.get("quantity")
        if not isinstance(product_id, str) or not product_id:
            return None, "product_id wajib string"
        if type(quantity) is not int or quantity <= 0:
            return None, f"quantity {product_id} wajib bilangan bulat > 0"
        if product_id not in parsed and not fetch_one("SELECT 1 FROM products WHERE id = %s AND is_active", (product_id,)):
            return None, f"product_id {product_id} tidak ada di katalog SCM"
        parsed[product_id] = parsed.get(product_id, 0) + quantity  # CRM bisa memecah produk sama per diskon
    return [{"product_id": p, "quantity": q} for p, q in parsed.items()], None


@bp.post("/production-requests")
def create_production_request():
    body = request.get_json(silent=True) or {}
    order_id = body.get("order_id")
    if not isinstance(order_id, str) or not 0 < len(order_id) <= 30:
        return error(422, "VALIDATION_ERROR", "order_id wajib (string, maks 30 karakter)")
    existing = _order_json(order_id)
    if existing:  # kiriman ulang: payload sama -> respons lama; payload beda -> 409 (Idempotency-Key CRM)
        items, problem = _parse_items(body)
        stored = existing["items"]  # sudah terurut product_id dari _order_json
        if problem or sorted(items or [], key=lambda r: r["product_id"]) != stored or (
                body.get("requested_date") not in (None, str(existing["requested_date"]))):
            return error(409, "IDEMPOTENCY_CONFLICT",
                         f"order_id {order_id} sudah dipakai dengan payload berbeda")
        return jsonify(existing), 200
    items, problem = _parse_items(body)
    if problem:
        return error(422, "VALIDATION_ERROR", problem)
    try:
        requested_date = date.fromisoformat(body.get("requested_date") or "")
    except (TypeError, ValueError):
        return error(422, "VALIDATION_ERROR", "requested_date wajib format YYYY-MM-DD")

    try:
        with transaction() as cur:
            needs = lock_needs(cur, items)  # kunci stok supaya tidak dipakai dua pesanan
            ready = all(n["shortage"] == 0 for n in needs)
            cur.execute("INSERT INTO production_requests (order_id, requested_date, status) VALUES (%s, %s, %s)",
                        (order_id, requested_date, "MATERIAL_READY" if ready else "MATERIAL_SHORTAGE"))
            order_pk = cur.lastrowid
            for i in items:
                cur.execute("INSERT INTO production_request_items (production_request_id, product_id, quantity)"
                            " VALUES (%s, %s, %s)", (order_pk, i["product_id"], i["quantity"]))
            if ready:
                allocate(cur, needs)
            # MATERIAL_SHORTAGE: petugas membuat PR dari dashboard (backend/procurement.py)
    except pymysql.err.IntegrityError:  # order_id sama masuk bersamaan
        return jsonify(_order_json(order_id)), 200
    return jsonify({**_order_json(order_id), "materials": needs}), 201


@bp.get("/production-requests/<order_id>")
def get_production_request(order_id):
    row = _order_json(order_id)
    return jsonify(row) if row else error(404, "NOT_FOUND", f"Pesanan {order_id} tidak ditemukan")


# ---------- Komplain kualitas dari CRM ----------

QC_COLS = "complaint_id, order_id, lot_no, description, priority, status, decision, note, created_at"


@bp.post("/quality-complaints")
def create_quality_complaint():
    body = request.get_json(silent=True) or {}
    complaint_id, order_id, description = body.get("complaint_id"), body.get("order_id"), body.get("description")
    lot_no, priority = body.get("lot_no"), body.get("priority")
    if not isinstance(complaint_id, str) or not 0 < len(complaint_id) <= 30:
        return error(422, "VALIDATION_ERROR", "complaint_id wajib (string, maks 30 karakter)")
    if not isinstance(description, str) or not description.strip():
        return error(422, "VALIDATION_ERROR", "description wajib diisi")
    if lot_no is not None and (not isinstance(lot_no, str) or len(lot_no) > 50):
        return error(422, "VALIDATION_ERROR", "lot_no harus string, maks 50 karakter")
    if priority is not None and (not isinstance(priority, str) or len(priority) > 20):
        return error(422, "VALIDATION_ERROR", "priority harus string, maks 20 karakter")

    existing = fetch_one(f"SELECT {QC_COLS} FROM quality_complaints WHERE complaint_id = %s", (complaint_id,))
    if existing:  # kiriman ulang: payload sama -> respons lama; payload beda -> 409 (Idempotency-Key CRM)
        incoming = {"order_id": order_id, "lot_no": lot_no,
                    "description": description.strip(), "priority": priority}
        if incoming != {k: existing[k] for k in incoming}:
            return error(409, "IDEMPOTENCY_CONFLICT",
                         f"complaint_id {complaint_id} sudah dipakai dengan payload berbeda")
        return jsonify(existing), 200
    if not fetch_one("SELECT 1 FROM production_requests WHERE order_id = %s", (order_id,)):
        return error(422, "VALIDATION_ERROR", f"order_id {order_id} tidak dikenal SCM")

    try:
        with transaction() as cur:
            cur.execute("INSERT INTO quality_complaints (complaint_id, order_id, lot_no, description, priority)"
                        " VALUES (%s, %s, %s, %s, %s)", (complaint_id, order_id, lot_no, description.strip(), priority))
    except pymysql.err.IntegrityError:
        return jsonify(fetch_one(f"SELECT {QC_COLS} FROM quality_complaints WHERE complaint_id = %s",
                                 (complaint_id,))), 200
    return jsonify(fetch_one(f"SELECT {QC_COLS} FROM quality_complaints WHERE complaint_id = %s",
                             (complaint_id,))), 201


@bp.get("/quality-complaints/<complaint_id>")
def get_quality_complaint(complaint_id):
    row = fetch_one(f"SELECT {QC_COLS} FROM quality_complaints WHERE complaint_id = %s", (complaint_id,))
    return jsonify(row) if row else error(404, "NOT_FOUND", f"Komplain {complaint_id} tidak ditemukan")


# ---------- Log integrasi ----------

@bp.get("/integration-logs")
def integration_logs():
    return jsonify({"data": fetch_all("SELECT * FROM integration_logs ORDER BY id DESC LIMIT 100")})


# ---------- Callback dari Keuangan ----------

@external.post("/vendor-bills/<bill_no>/status")
def vendor_bill_status(bill_no):
    """Keuangan mengirim {"bill_no", "status": "UNPAID"|"PAID", "payable_minor", "currency"}."""
    if g.partner != "FINANCE":
        return error(403, "FORBIDDEN", "Hanya Keuangan yang boleh memanggil endpoint ini")
    body = request.get_json(silent=True) or {}
    payable = body.get("payable_minor")
    if payable is not None and type(payable) is not int:
        return error(400, "PAYLOAD_INVALID", "payable_minor harus bilangan bulat")
    try:
        procurement.set_bill_status(bill_no, body.get("status"), payable)
    except ValueError as e:
        return error(400, "PAYLOAD_INVALID", str(e))
    except LookupError as e:
        return error(404, "NOT_FOUND", str(e))
    return jsonify({"bill_no": bill_no, "status": body.get("status")})


@external.post("/vendor-debit-notes/<debit_note_no>")
def vendor_debit_note(debit_note_no):
    """Keuangan mengirim {"lot_no", "supplier_code", "amount_minor", "currency"} setelah debit note terbit."""
    if g.partner != "FINANCE":
        return error(403, "FORBIDDEN", "Hanya Keuangan yang boleh memanggil endpoint ini")
    body = request.get_json(silent=True) or {}
    amount = body.get("amount_minor")
    if type(amount) is not int or amount <= 0 or len(debit_note_no) > 30:
        return error(400, "PAYLOAD_INVALID", "amount_minor wajib bilangan bulat > 0")
    try:
        complaints.debit_note_callback(debit_note_no, str(body.get("lot_no") or ""),
                                       str(body.get("supplier_code") or ""), amount)
    except LookupError as e:
        return error(404, "NOT_FOUND", str(e))
    return jsonify({"debit_note_no": debit_note_no, "status": "RECORDED"})


# ---------- Token & health untuk HRM ----------

@public.post("/oauth/token")
def oauth_token():
    """HRM meminta token dengan {client_id, client_secret} sebelum memanggil SCM (OAUTH_BEARER di repo HRM).

    shortcut: token yang diberikan = kunci partner itu di API_TOKENS (tidak kedaluwarsa); ganti dengan token
    acak + tabel token kalau SCM dipakai di luar demo.
    """
    body = request.get_json(silent=True) or request.form
    client_id, secret = str(body.get("client_id", "")), str(body.get("client_secret", ""))
    for entry in os.getenv("OAUTH_CLIENTS", "").split(","):  # OAUTH_CLIENTS="HRM:hrm_kel12:rahasia"
        partner, _, rest = entry.strip().partition(":")
        expected_id, _, expected_secret = rest.partition(":")
        if expected_secret and hmac.compare_digest(client_id, expected_id) and hmac.compare_digest(secret, expected_secret):
            token = _api_tokens().get(partner)
            if token:
                return jsonify({"access_token": token, "token_type": "Bearer", "expires_in": 3600})
    return jsonify({"error": {"code": "INVALID_CLIENT", "message": "client_id / client_secret salah"}}), 401


@public.get("/health")
def health():
    return jsonify({"status": "ok", "service": "SCM Kelompok 8"})


# ---------- Rekap lembur untuk HRM ----------

@ops.get("/lembur")
def overtime_recap():
    if g.partner != "HRM":
        return error(403, "FORBIDDEN", "Hanya HRM yang boleh membaca rekap lembur")
    periode = request.args.get("periode", "")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", periode):
        return error(422, "VALIDATION_ERROR", "periode wajib format YYYY-MM")
    return jsonify({"periode": periode, "items": workforce.overtime_recap(periode)})
