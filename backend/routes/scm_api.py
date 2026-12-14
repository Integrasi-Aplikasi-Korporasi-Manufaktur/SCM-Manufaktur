"""Endpoint yang DISEDIAKAN SCM untuk modul lain.

/v1/scm/...          dipanggil CRM (dibaca app/services/scm_client.py di repo CRM-Manufaktur)
/api/v1/external/... dipanggil Keuangan untuk callback (path ditetapkan di proposal-divisi/API-CONTRACT.md)
/v1/operasional/...  dipanggil HRM (rekap lembur), setelah minta token di /oauth/token
"""
import hmac
import os
import hashlib
import json
import re
import uuid
from datetime import date

import pymysql
from flask import Blueprint, g, jsonify, request

from backend import complaints, procurement, workforce
from backend.db import fetch_all, fetch_one, log_integration, transaction
from backend.oauth import PARTNER_OF, TOKEN_TTL, new_token, token_hash, verify_client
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


def _lookup_token(token):
    """Baris client pemilik token (hash SHA-256 + belum expired), atau None."""
    try:
        return fetch_one(
            "SELECT c.client_id, c.scopes FROM oauth_tokens t JOIN oauth_clients c"
            " ON c.client_id = t.client_id WHERE t.token_hash = %s AND t.expires_at > NOW()",
            (token_hash(token),))
    except Exception:
        return None  # tabel OAuth belum dimigrasi: commit1 jatuh ke jalur lama, sesudahnya 401


def authenticate():
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    token = (request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
             or request.headers.get("X-API-Key", "").strip())  # CRM bisa memakai salah satunya
    row = _lookup_token(token) if token else None
    if row:  # token OAuth: partner & scope dari client penerbit token
        g.partner = PARTNER_OF.get(row["client_id"], row["client_id"])
        g.scopes = row["scopes"].split()
    else:  # jalur lama (commit 1 dual-accept): kunci statis env, semua scope
        g.partner = _partner_for(token) if token else None
        g.scopes = ["read", "write", "lembur:read"] if g.partner else []
    if g.partner is None:
        return error(401, "UNAUTHORIZED", "Bearer token / X-API-Key tidak valid")
    required = "read" if request.method == "GET" else "write"
    if required not in g.scopes:
        return error(403, "FORBIDDEN", f"Token kekurangan scope {required}")


def log_inbound(resp):
    resp.headers["X-Request-ID"] = g.request_id
    log_integration(g.request_id, "IN", g.get("partner") or "UNKNOWN", request.method,
                    request.full_path.rstrip("?"), request.get_data(as_text=True) or None,
                    resp.status_code)
    return resp


def log_outbound(resp):  # blueprint public: /oauth/token dan /health
    resp.headers["X-Request-ID"] = g.get("request_id") or str(uuid.uuid4())  # 405/404 bisa terjadi sebelum view
    return resp


for _bp in (bp, external, ops):
    _bp.before_request(authenticate)
    _bp.after_request(log_inbound)
public.after_request(log_outbound)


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
        return error(400, "PAYLOAD_INVALID", "order_id wajib (string, maks 30 karakter)")
    existing = _order_json(order_id)
    if existing:  # dedupe per order_id (kontrak §3.1): kiriman ulang apa pun payloadnya dibalas respons lama
        return jsonify(existing), 200
    items, problem = _parse_items(body)
    if problem:
        return error(400, "PAYLOAD_INVALID", problem)
    try:
        requested_date = date.fromisoformat(body.get("requested_date") or "")
    except (TypeError, ValueError):
        return error(400, "PAYLOAD_INVALID", "requested_date wajib format YYYY-MM-DD")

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
        return error(400, "PAYLOAD_INVALID", "complaint_id wajib (string, maks 30 karakter)")
    if not isinstance(description, str) or not description.strip():
        return error(400, "PAYLOAD_INVALID", "description wajib diisi")
    if lot_no is not None and (not isinstance(lot_no, str) or len(lot_no) > 50):
        return error(400, "PAYLOAD_INVALID", "lot_no harus string, maks 50 karakter")
    if priority is not None and (not isinstance(priority, str) or len(priority) > 20):
        return error(400, "PAYLOAD_INVALID", "priority harus string, maks 20 karakter")

    existing = fetch_one(f"SELECT {QC_COLS} FROM quality_complaints WHERE complaint_id = %s", (complaint_id,))
    if existing:  # dedupe per complaint_id (kontrak §3.1): kiriman ulang apa pun payloadnya dibalas respons lama
        return jsonify(existing), 200
    if not fetch_one("SELECT 1 FROM production_requests WHERE order_id = %s", (order_id,)):
        return error(400, "PAYLOAD_INVALID", f"order_id {order_id} tidak dikenal SCM")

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


def _payload_hash(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def _idem_replay(key, body):
    """Respons replay bila key+payload sama persis, 409 bila key sama payload beda; None bila key baru/kosong."""
    if not key:
        return None
    row = fetch_one("SELECT payload_hash, response_status, response_body FROM callback_idempotency"
                    " WHERE idempotency_key = %s", (key,))
    if not row:
        return None
    if row["payload_hash"] != _payload_hash(body):
        return error(409, "IDEMPOTENCY_CONFLICT", "Idempotency-Key yang sama dipakai dengan payload berbeda")
    return jsonify(json.loads(row["response_body"])), row["response_status"]


def _idem_store(key, body, resp_body, status):
    if not key:
        return
    try:
        with transaction() as cur:
            cur.execute("INSERT INTO callback_idempotency (idempotency_key, payload_hash, response_status, response_body)"
                        " VALUES (%s, %s, %s, %s)", (key, _payload_hash(body), status, json.dumps(resp_body)))
    except pymysql.err.IntegrityError:
        pass  # kiriman ganda balapan; yang menang sudah tersimpan untuk replay berikutnya

# ---------- Callback dari Keuangan ----------

@external.post("/vendor-bills/<bill_no>/status")
def vendor_bill_status(bill_no):
    """Keuangan mengirim {"bill_no", "status": "UNPAID"|"PAID", "payable_minor", "currency"}."""
    if g.partner != "FINANCE":
        return error(403, "FORBIDDEN", "Hanya Keuangan yang boleh memanggil endpoint ini")
    body = request.get_json(silent=True) or {}
    key = (request.headers.get("Idempotency-Key") or "").strip()
    replay = _idem_replay(key, body)
    if replay:
        return replay
    if body.get("bill_no") is not None and str(body.get("bill_no")) != bill_no:
        return error(409, "CALLBACK_ID_MISMATCH", "bill_no di path tidak sama dengan bill_no di body")
    payable = body.get("payable_minor")
    if payable is not None and type(payable) is not int:
        return error(400, "PAYLOAD_INVALID", "payable_minor harus bilangan bulat")
    try:
        procurement.set_bill_status(bill_no, body.get("status"), payable)
    except ValueError as e:
        return error(400, "PAYLOAD_INVALID", str(e))
    except LookupError as e:
        return error(404, "NOT_FOUND", str(e))
    resp_body = {"bill_no": bill_no, "status": body.get("status")}
    _idem_store(key, body, resp_body, 200)
    return jsonify(resp_body)


@external.post("/vendor-debit-notes/<debit_note_no>")
def vendor_debit_note(debit_note_no):
    """Keuangan mengirim {"lot_no", "supplier_code", "amount_minor", "currency"} setelah debit note terbit."""
    if g.partner != "FINANCE":
        return error(403, "FORBIDDEN", "Hanya Keuangan yang boleh memanggil endpoint ini")
    body = request.get_json(silent=True) or {}
    key = (request.headers.get("Idempotency-Key") or "").strip()
    replay = _idem_replay(key, body)
    if replay:
        return replay
    if body.get("debit_note_no") is not None and str(body.get("debit_note_no")) != debit_note_no:
        return error(409, "CALLBACK_ID_MISMATCH", "debit_note_no di path tidak sama dengan debit_note_no di body")
    amount = body.get("amount_minor")
    if type(amount) is not int or amount <= 0 or len(debit_note_no) > 30:
        return error(400, "PAYLOAD_INVALID", "amount_minor wajib bilangan bulat > 0")
    try:
        complaints.debit_note_callback(debit_note_no, str(body.get("lot_no") or ""),
                                       str(body.get("supplier_code") or ""), amount)
    except LookupError as e:
        return error(404, "NOT_FOUND", str(e))
    resp_body = {"debit_note_no": debit_note_no, "status": "RECORDED"}
    _idem_store(key, body, resp_body, 200)
    return jsonify(resp_body)

def _apply_approval(approval_id, kind, reference, decision, result, reason):
    """Sinkronkan status lokal dari keputusan approval Keuangan. Kembalikan True bila entitas terkait ditemukan.

    Payload Keuangan (repository.py _enqueue_decision): approval_id, kind, reference, status, reason,
    decided_by, decided_at, result. Field yang tidak ada di payload tidak dikarang di sini.
    """
    approved = decision == "APPROVED"
    result = result if isinstance(result, dict) else {}
    if kind == "PURCHASE_ORDER":
        with transaction() as cur:
            cur.execute("SELECT id FROM purchase_orders WHERE po_no = %s FOR UPDATE", (reference,))
            po = cur.fetchone()
            if not po:
                raise LookupError(f"PO {reference} tidak ditemukan")
            if approved:
                cur.execute("UPDATE purchase_orders SET status = 'ORDERED', approval_id = %s,"
                            " finance_note = %s WHERE id = %s AND status IN ('PENDING_BUDGET', 'PO_PENDING_APPROVAL')",
                            (approval_id, f"Approval {approval_id} disetujui Keuangan; anggaran terposting", po["id"]))
            else:  # ditolak: kembali ke PENDING_BUDGET supaya bisa dikirim ulang manual
                note = f"Approval {approval_id} ditolak Keuangan: {reason or '-'}; kirim ulang manual"
                cur.execute("UPDATE purchase_orders SET status = 'PENDING_BUDGET', approval_id = %s,"
                            " finance_note = %s WHERE id = %s AND status = 'PO_PENDING_APPROVAL'",
                            (approval_id, note[:255], po["id"]))
            return cur.rowcount > 0
    if kind == "VENDOR_BILL":
        with transaction() as cur:
            cur.execute("SELECT id, bill_status, payable_minor FROM purchase_orders"
                        " WHERE supplier_invoice_no = %s OR approval_id = %s ORDER BY supplier_invoice_no = %s DESC LIMIT 1 FOR UPDATE",
                        (reference, approval_id, reference))
            po = cur.fetchone()
            if not po:
                raise LookupError(f"Tagihan {reference} tidak ditemukan")
            if po["bill_status"] == "PAID":
                return False
            if approved:  # result posting asli Keuangan: {status, payable_minor, ...} bila ada
                bill_status = result.get("status") if result.get("status") in ("UNPAID", "PAID") else "UNPAID"
                payable = result.get("payable_minor") if type(result.get("payable_minor")) is int else None
                cur.execute("UPDATE purchase_orders SET bill_status = %s, payable_minor = COALESCE(%s, payable_minor),"
                            " approval_id = %s WHERE id = %s", (bill_status, payable, approval_id, po["id"]))
            else:  # ditolak: lepas nomor tagihan supaya bisa dikirim ulang manual
                cur.execute("UPDATE purchase_orders SET bill_status = 'VENDOR_BILL_REJECTED', supplier_invoice_no = NULL,"
                            " payable_minor = NULL, approval_id = %s WHERE id = %s", (approval_id, po["id"]))
            return True
    if kind == "PRODUCTION_COST":
        with transaction() as cur:
            cur.execute("SELECT c.id FROM production_costs c JOIN production_requests o ON o.id = c.production_request_id"
                        " WHERE o.order_id = %s OR c.approval_id = %s ORDER BY o.order_id = %s DESC LIMIT 1 FOR UPDATE",
                        (reference, approval_id, reference))
            cost = cur.fetchone()
            if not cost:
                raise LookupError(f"Biaya produksi {reference} tidak ditemukan")
            if approved:
                cur.execute("UPDATE production_costs SET sent_to_finance_at = NOW(), approval_status = 'APPROVED',"
                            " approval_id = %s WHERE id = %s", (approval_id, cost["id"]))
            else:  # sent_to_finance_at tetap NULL, jadi tetap bisa dikirim ulang manual
                cur.execute("UPDATE production_costs SET approval_status = 'REJECTED', approval_id = %s WHERE id = %s",
                            (approval_id, cost["id"]))
            return True
    if kind == "VENDOR_DEBIT_NOTE":
        with transaction() as cur:
            cur.execute("SELECT id, debit_note_no FROM quality_complaints"
                        " WHERE complaint_id = %s OR approval_id = %s ORDER BY complaint_id = %s DESC LIMIT 1 FOR UPDATE",
                        (reference, approval_id, reference))
            complaint = cur.fetchone()
            if not complaint:
                raise LookupError(f"Komplain {reference} tidak ditemukan")
            if approved and complaint["debit_note_no"] is None \
                    and type(result.get("debit_note_no")) is str and type(result.get("amount_minor")) is int:
                # result posting asli Keuangan membawa nomor+nominal; tanpa itu jangan dikarang
                cur.execute("UPDATE quality_complaints SET debit_note_no = %s, debit_amount_minor = %s,"
                            " approval_status = 'APPROVED', approval_id = %s WHERE id = %s",
                            (result["debit_note_no"], result["amount_minor"], approval_id, complaint["id"]))
            else:  # ditolak (atau result tanpa nomor): debit_note_no tetap NULL, bisa dikirim ulang manual
                cur.execute("UPDATE quality_complaints SET approval_status = %s, approval_id = %s WHERE id = %s",
                            ("APPROVED" if approved else "REJECTED", approval_id, complaint["id"]))
            return True
    return False  # kind SCM lain (mis. reservasi anggaran material): tidak ada entitas lokal yang disinkronkan di sini


@external.post("/approvals/\u003cint:approval_id\u003e")
def approval_callback(approval_id):
    """Callback keputusan gerbang approval Keuangan: {approval_id, kind, reference, status, reason, decided_by, decided_at, result}."""
    if g.partner != "FINANCE":
        return error(403, "FORBIDDEN", "Hanya Keuangan yang boleh memanggil endpoint ini")
    body = request.get_json(silent=True) or {}
    decision = body.get("status")
    key = (request.headers.get("Idempotency-Key") or "").strip() or (f"approval:{approval_id}:{decision}" if decision else "")
    replay = _idem_replay(key, body)
    if replay:
        return replay
    if body.get("approval_id") is not None:
        try:
            mismatch = int(body.get("approval_id")) != approval_id
        except (TypeError, ValueError):
            mismatch = True
        if mismatch:
            return error(409, "CALLBACK_ID_MISMATCH", "approval_id di path tidak sama dengan approval_id di body")
    if decision not in ("APPROVED", "REJECTED"):
        return error(400, "PAYLOAD_INVALID", "status keputusan wajib APPROVED atau REJECTED")
    kind = body.get("kind")
    if not kind:
        return error(400, "PAYLOAD_INVALID", "kind wajib ada di payload callback")
    try:
        applied = _apply_approval(approval_id, kind, body.get("reference"), decision, body.get("result"), body.get("reason"))
    except LookupError as e:
        return error(404, "NOT_FOUND", str(e))
    resp_body = {"approval_id": approval_id, "kind": kind, "reference": body.get("reference"),
                 "status": decision, "applied": applied}
    _idem_store(key, body, resp_body, 200)
    return jsonify(resp_body)


# ---------- Token & health untuk HRM ----------

@public.post("/oauth/token")
def oauth_token():
    """Client credentials -> token opaque (hash SHA-256 tersimpan, exp 3600).

    Commit 1: grant_type kosong masih ditoleransi, nilai lain -> 400; commit 2 mewajibkannya.
    """
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    body = request.get_json(silent=True) or request.form
    grant_type = str(body.get("grant_type", ""))
    if grant_type and grant_type != "client_credentials":
        return error(400, "INVALID_GRANT", "grant_type wajib client_credentials")
    client_id, secret = str(body.get("client_id", "")), str(body.get("client_secret", ""))
    row = fetch_one("SELECT secret_hash, scopes FROM oauth_clients WHERE client_id = %s", (client_id,))
    if not verify_client(row, secret):
        return error(401, "INVALID_CLIENT", "client_id / client_secret salah")
    token, thash = new_token()
    with transaction() as cur:
        cur.execute("INSERT INTO oauth_tokens (token_hash, client_id, expires_at)"
                    " VALUES (%s, %s, DATE_ADD(NOW(), INTERVAL %s SECOND))", (thash, client_id, TOKEN_TTL))
    return jsonify({"access_token": token, "token_type": "Bearer", "expires_in": TOKEN_TTL, "scope": row["scopes"]})


@public.get("/health")
def health():
    g.request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    return jsonify({"status": "ok", "service": "SCM Kelompok 8", "request_id": g.request_id})


# ---------- Rekap lembur untuk HRM ----------

@ops.get("/lembur")
def overtime_recap():
    if "lembur:read" not in g.scopes:
        return error(403, "FORBIDDEN", "Hanya HRM (scope lembur:read) yang boleh membaca rekap lembur")
    periode = request.args.get("periode", "")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", periode):
        return error(400, "PAYLOAD_INVALID", "periode wajib format YYYY-MM")
    return jsonify({"periode": periode, "items": workforce.overtime_recap(periode)})
