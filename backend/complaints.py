"""Komplain kualitas dari CRM (Tabel 3.5 langkah 11-12):

  CRM POST /v1/scm/quality-complaints -> RECEIVED
  -> petugas menelusuri lot: bahan yang dipakai pesanan + supplier dari goods receipt -> INVESTIGATING
  -> RESOLVED dengan keputusan DITOLAK / PENGGANTIAN / POTONGAN_HARGA
     -> PATCH /v1/crm/complaints/{complaint_id}/status ke CRM (CRM juga bisa membaca lewat GET)
  -> kalau supplier yang salah: minta debit note ke Keuangan (POST /v1/vendor-debit-notes);
     Keuangan memanggil balik POST /api/v1/external/vendor-debit-notes/{debit_note_no}.
"""
from urllib.parse import quote
import pymysql

from backend.db import fetch_all, fetch_one, transaction
from backend.integrations import error_message, ok, send
from backend.procurement import FlowError

STATUSES = ("RECEIVED", "INVESTIGATING", "RESOLVED")
DECISIONS = ("DITOLAK", "PENGGANTIAN", "POTONGAN_HARGA")


def get(complaint_id):
    c = fetch_one("SELECT q.*, s.name AS supplier_name FROM quality_complaints q"
                  " LEFT JOIN suppliers s ON s.id = q.supplier_id WHERE q.complaint_id = %s", (complaint_id,))
    if not c:
        raise LookupError(f"Komplain {complaint_id} tidak ditemukan")
    return c


def trace(order_id):
    """Bahan yang dipakai pesanan ini dan supplier asalnya.

    shortcut: SCM tidak mencatat lot per batch bahan, jadi supplier = goods receipt terakhir sebelum
    produksi; tanpa GR (stok awal) dipakai supplier harga terbaru. Upgrade ke tabel lot kalau perlu FIFO.
    """
    return fetch_all(
        "SELECT u.item_id AS material_id, m.name, m.unit, u.qty, DATE(u.created_at) AS used_on,"
        " (SELECT r.gr_no FROM goods_receipt_details d JOIN goods_receipts r ON r.id = d.gr_id"
        "   WHERE d.material_id = u.item_id AND r.received_at <= DATE(u.created_at)"
        "   ORDER BY r.received_at DESC, r.id DESC LIMIT 1) AS gr_no,"
        " COALESCE((SELECT po.supplier_id FROM goods_receipt_details d JOIN goods_receipts r ON r.id = d.gr_id"
        "   JOIN purchase_orders po ON po.id = r.po_id"
        "   WHERE d.material_id = u.item_id AND r.received_at <= DATE(u.created_at)"
        "   ORDER BY r.received_at DESC, r.id DESC LIMIT 1),"
        "  (SELECT p.supplier_id FROM material_prices p WHERE p.material_id = u.item_id"
        "   ORDER BY p.effective_date DESC, p.id DESC LIMIT 1)) AS supplier_id"
        " FROM stock_movements u JOIN raw_materials m ON m.id = u.item_id"
        " WHERE u.ref_type = 'USAGE' AND u.ref_no = %s ORDER BY u.item_id", (order_id,))


def update(complaint_id, status, decision=None, note=None, supplier_id=None):
    """Majukan status komplain lalu kabari CRM. Kembalikan (CRM menerima?, pesan)."""
    note, decision, supplier_id = (note or "").strip() or None, decision or None, supplier_id or None
    if status not in STATUSES:
        raise FlowError("Status tidak dikenal")
    if decision and decision not in DECISIONS:
        raise FlowError("Keputusan tidak dikenal")
    if status == "RESOLVED" and not decision:
        raise FlowError("Pilih keputusan (ditolak / penggantian / potongan harga) sebelum menyelesaikan komplain")
    if note and len(note) > 255:
        raise FlowError("Catatan maks 255 karakter")
    if supplier_id and not fetch_one("SELECT 1 FROM suppliers WHERE id = %s", (supplier_id,)):
        raise FlowError(f"Supplier {supplier_id} tidak ada")
    with transaction() as cur:
        cur.execute("SELECT * FROM quality_complaints WHERE complaint_id = %s FOR UPDATE", (complaint_id,))
        c = cur.fetchone()
        if not c:
            raise LookupError(f"Komplain {complaint_id} tidak ditemukan")
        if c["status"] == "RESOLVED":
            raise FlowError("Komplain sudah RESOLVED; CRM tidak menerima perubahan lagi")
        if STATUSES.index(status) < STATUSES.index(c["status"]):
            raise FlowError(f"Status tidak boleh mundur dari {c['status']} ke {status}")
        cur.execute("UPDATE quality_complaints SET status = %s, decision = %s, note = %s, supplier_id = %s,"
                    " resolved_on = IF(%s = 'RESOLVED', CURDATE(), NULL), crm_notified = FALSE WHERE id = %s",
                    (status, decision, note, supplier_id, status, c["id"]))
    return notify_crm(complaint_id)


def notify_crm(complaint_id):
    c = get(complaint_id)
    resp = send("CRM", "PATCH", f"/v1/crm/complaints/{quote(complaint_id, safe='')}/status",
                {"status": c["status"], "note": c["note"], "decision": c["decision"]})
    if not ok(resp):
        return False, f"CRM belum menerima ({error_message(resp)}). CRM tetap bisa membaca status lewat GET."
    with transaction() as cur:
        cur.execute("UPDATE quality_complaints SET crm_notified = TRUE WHERE id = %s", (c["id"],))
    return True, f"CRM menerima status {c['status']}"


def request_debit_note(complaint_id):
    """Minta Keuangan menagih balik supplier. Kembalikan (diterbitkan?, pesan)."""
    c = get(complaint_id)
    if c["debit_note_no"]:
        return True, f"debit note {c['debit_note_no']} sudah terbit"
    if c["status"] != "RESOLVED" or c["decision"] == "DITOLAK" or not c["supplier_id"]:
        raise FlowError("Debit note hanya untuk komplain RESOLVED yang diterima dan sudah ada supplier penyebabnya")
    resp = send("FINANCE", "POST", "/v1/vendor-debit-notes", {
        "complaint_id": complaint_id, "supplier_code": c["supplier_id"], "lot_no": c["lot_no"] or c["order_id"],
        "issued_on": c["resolved_on"], "currency": "IDR",
    }, idempotency_key=f"vendor-debit-note:{complaint_id}")
    if resp is not None and resp.status_code == 202:  # gerbang approval manual: belum terbit, jangan catat debit_note_no
        try:
            approval_id = resp.json().get("approval_id")
        except (ValueError, AttributeError):
            approval_id = None
        with transaction() as cur:
            cur.execute("UPDATE quality_complaints SET approval_id = %s,"
                        " approval_status = 'VENDOR_DEBIT_NOTE_PENDING_APPROVAL' WHERE id = %s", (approval_id, c["id"]))
        return False, f"Debit note menunggu approval Keuangan (approval_id={approval_id}). Cek lagi setelah diputuskan."
    if resp is not None and resp.status_code == 422 and "COMPLAINT_NOT_APPROVED" in error_message(resp):
        return False, "Keuangan menunggu credit note dari CRM untuk komplain ini; coba lagi setelah CRM menyetujui."
    if not ok(resp):
        return False, f"Keuangan belum menerima ({error_message(resp)}). Coba lagi dari halaman ini."
    try:
        body = resp.json()
        save_debit_note(c["id"], body["debit_note_no"], body["amount_minor"])
    except pymysql.err.IntegrityError:
        fresh = get(complaint_id)
        if fresh and fresh["debit_note_no"] == body.get("debit_note_no"):
            return True, f"debit note {body['debit_note_no']} terbit"
        return False, "Debit note sudah tercatat di komplain lain (callback Keuangan masuk duluan)"
    except (ValueError, KeyError, TypeError):
        return False, "Respons Keuangan tidak berisi debit_note_no"
    return True, f"debit note {body['debit_note_no']} terbit"


def save_debit_note(complaint_pk, debit_note_no, amount_minor):
    with transaction() as cur:
        cur.execute("UPDATE quality_complaints SET debit_note_no = %s, debit_amount_minor = %s WHERE id = %s",
                    (debit_note_no, amount_minor, complaint_pk))


def debit_note_callback(debit_note_no, lot_no, supplier_code, amount_minor):
    """Callback Keuangan. Body tidak membawa complaint_id, jadi dicocokkan lewat nomor lalu lot + supplier."""
    c = fetch_one("SELECT id FROM quality_complaints WHERE debit_note_no = %s", (debit_note_no,)) or fetch_one(
        "SELECT id FROM quality_complaints WHERE debit_note_no IS NULL AND supplier_id = %s"
        " AND COALESCE(lot_no, order_id) = %s ORDER BY id DESC LIMIT 1", (supplier_code, lot_no))
    if not c:
        raise LookupError(f"Tidak ada komplain untuk debit note {debit_note_no}")
    save_debit_note(c["id"], debit_note_no, amount_minor)
