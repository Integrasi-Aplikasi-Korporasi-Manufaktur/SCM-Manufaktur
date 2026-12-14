"""Alur pengadaan, mengikuti kontrak kelompok besar (proposal-divisi/API-CONTRACT.md):

  pesanan kurang bahan -> PR (internal SCM) + petugas pengadaan dari HRM
  -> PO per supplier -> POST /v1/purchase-orders ke Keuangan (sekaligus reservasi anggaran;
     422 BUDGET_INSUFFICIENT = ditolak) -> goods receipt -> stok + POST /v1/goods-receipts
  -> tagihan supplier -> POST /v1/vendor-bills (three-way match eksak) -> callback status bayar.

Tidak ada persetujuan PR oleh Keuangan dan tidak ada QC (arahan dosen 25 Nov 2026).
Semua panggilan ke modul lain dilakukan SETELAH transaksi lokal di-commit.
"""
import math
import os
import uuid
from collections import defaultdict
from urllib.parse import quote

from backend.bom import material_needs
from backend.db import fetch_all, fetch_one, transaction
from backend.integrations import error_message, ok, send


class FlowError(Exception):
    """Aksi tidak cocok dengan status dokumen sekarang (API: 409, web: pesan flash)."""


def _insert_numbered(cur, table, no_col, prefix, cols):
    """INSERT lalu beri nomor dokumen dari id, mis. PR-0001."""
    names = ", ".join([no_col, *cols])
    marks = ", ".join(["%s"] * (len(cols) + 1))
    cur.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", (uuid.uuid4().hex[:30], *cols.values()))
    row_id = cur.lastrowid
    number = f"{prefix}-{row_id:04d}"
    cur.execute(f"UPDATE {table} SET {no_col} = %s WHERE id = %s", (number, row_id))
    return row_id, number


# ---------- Stok & alokasi ----------

def order_items(cur, order_pk):
    cur.execute("SELECT product_id, quantity FROM production_request_items WHERE production_request_id = %s"
                " ORDER BY product_id", (order_pk,))
    return cur.fetchall()


def lock_needs(cur, items):
    """Kebutuhan bahan untuk semua produk pesanan (bahan yang sama dijumlah).

    items: [{"product_id", "quantity"}]. Baris bahan dikunci (FOR UPDATE) sampai transaksi selesai."""
    rows = {}
    for item in items:
        cur.execute(
            "SELECT b.material_id, m.name, m.unit, b.qty_per_unit, m.stock, m.allocated_stock, m.min_stock"
            " FROM bill_of_materials b JOIN raw_materials m ON m.id = b.material_id"
            " WHERE b.product_id = %s FOR UPDATE", (item["product_id"],))
        for row in cur.fetchall():
            need = row["qty_per_unit"] * item["quantity"]
            if row["material_id"] in rows:
                rows[row["material_id"]]["qty_per_unit"] += need
            else:
                rows[row["material_id"]] = {**row, "qty_per_unit": need}
    return material_needs(list(rows.values()), 1)  # qty_per_unit di sini sudah total kebutuhan


def allocate(cur, needs):
    for n in needs:
        cur.execute("UPDATE raw_materials SET allocated_stock = allocated_stock + %s WHERE id = %s",
                    (n["need"], n["material_id"]))


def allocate_waiting_orders(cur):
    """Setelah barang datang: pesanan MATERIAL_SHORTAGE yang kini cukup -> MATERIAL_READY (urut terlama)."""
    cur.execute("SELECT id, order_id FROM production_requests"
                " WHERE status = 'MATERIAL_SHORTAGE' ORDER BY id FOR UPDATE")
    ready = []
    for order in cur.fetchall():
        needs = lock_needs(cur, order_items(cur, order["id"]))
        if all(n["shortage"] == 0 for n in needs):
            allocate(cur, needs)
            cur.execute("UPDATE production_requests SET status = 'MATERIAL_READY', crm_notified = FALSE WHERE id = %s",
                        (order["id"],))
            ready.append(order["order_id"])
    return ready


# ---------- Purchase request (internal SCM) ----------

def pr_items(cur, pr_id):
    """Item PR + harga (rupiah bulat) & supplier aktif terbaru dari material_prices."""
    cur.execute(
        "SELECT d.material_id, m.name, m.unit, d.qty,"
        " (SELECT p.price_minor FROM material_prices p WHERE p.material_id = d.material_id AND p.supplier_id IN"
        "   (SELECT s.id FROM suppliers s WHERE s.is_active) ORDER BY p.effective_date DESC, p.id DESC LIMIT 1) AS unit_price_minor,"
        " (SELECT p.supplier_id FROM material_prices p WHERE p.material_id = d.material_id AND p.supplier_id IN"
        "   (SELECT s.id FROM suppliers s WHERE s.is_active) ORDER BY p.effective_date DESC, p.id DESC LIMIT 1) AS supplier_id"
        " FROM purchase_request_details d JOIN raw_materials m ON m.id = d.material_id"
        " WHERE d.pr_id = %s ORDER BY d.material_id", (pr_id,))
    return cur.fetchall()


def create_pr_for_order(order_id):
    """Buat PR dari `suggested_purchase` pesanan yang kekurangan bahan. Kembalikan pr_no."""
    with transaction() as cur:
        cur.execute("SELECT id, status FROM production_requests"
                    " WHERE order_id = %s FOR UPDATE", (order_id,))
        order = cur.fetchone()
        if not order:
            raise LookupError(f"Pesanan {order_id} tidak ditemukan")
        cur.execute("SELECT pr_no FROM purchase_requests WHERE production_request_id = %s", (order["id"],))
        existing = cur.fetchone()
        if existing:  # satu pesanan satu PR
            return existing["pr_no"]
        if order["status"] != "MATERIAL_SHORTAGE":
            raise FlowError(f"Pesanan {order_id} berstatus {order['status']}, tidak perlu PR")
        items = [n for n in lock_needs(cur, order_items(cur, order["id"])) if n["suggested_purchase"] > 0]
        if not items:
            raise FlowError("Stok sekarang sudah cukup, tidak perlu PR")
        pr_id, pr_no = _insert_numbered(cur, "purchase_requests", "pr_no", "PR", {
            "production_request_id": order["id"], "reason": f"Kekurangan bahan untuk pesanan {order_id}"})
        for n in items:
            # Keuangan hanya menerima qty bulat -> bulatkan ke atas
            cur.execute("INSERT INTO purchase_request_details (pr_id, material_id, qty) VALUES (%s, %s, %s)",
                        (pr_id, n["material_id"], math.ceil(n["suggested_purchase"])))
    return pr_no


# PR restock (tanpa pesanan) untuk bahan m yang masih berjalan: DRAFT, atau PO-nya belum diterima/ditolak.
OPEN_RESTOCK_PR = (
    "(SELECT pr.pr_no FROM purchase_requests pr JOIN purchase_request_details d ON d.pr_id = pr.id"
    " WHERE d.material_id = m.id AND pr.production_request_id IS NULL AND (pr.status = 'DRAFT' OR EXISTS"
    " (SELECT 1 FROM purchase_orders po JOIN purchase_order_details pd ON pd.po_id = po.id WHERE po.pr_id = pr.id"
    "  AND pd.material_id = m.id AND po.status IN ('PENDING_BUDGET', 'PO_PENDING_APPROVAL', 'ORDERED')))"
    " ORDER BY pr.id DESC LIMIT 1)")


def create_restock_pr(material_id):
    """PR tanpa pesanan untuk bahan di bawah stok minimum. Kembalikan pr_no.

    Jumlah = maks(0, stok minimum - stok tersedia), rumus usulan beli proposal dengan kebutuhan 0."""
    with transaction() as cur:
        cur.execute(f"SELECT m.id, m.stock - m.allocated_stock AS available, m.min_stock, {OPEN_RESTOCK_PR} AS open_pr"
                    " FROM raw_materials m WHERE m.id = %s FOR UPDATE", (material_id,))
        m = cur.fetchone()
        if not m:
            raise LookupError(f"Bahan {material_id} tidak ditemukan")
        if m["open_pr"]:  # satu PR restock berjalan per bahan
            return m["open_pr"]
        if m["available"] >= m["min_stock"]:
            raise FlowError(f"Stok {material_id} tidak di bawah minimum, tidak perlu restock")
        pr_id, pr_no = _insert_numbered(cur, "purchase_requests", "pr_no", "PR", {
            "production_request_id": None, "reason": f"Restock {material_id}: di bawah stok minimum"})
        cur.execute("INSERT INTO purchase_request_details (pr_id, material_id, qty) VALUES (%s, %s, %s)",
                    (pr_id, material_id, math.ceil(m["min_stock"] - m["available"])))
    return pr_no

def _get_pr(cur, pr_no):
    cur.execute("SELECT * FROM purchase_requests WHERE pr_no = %s FOR UPDATE", (pr_no,))
    pr = cur.fetchone()
    if not pr:
        raise LookupError(f"PR {pr_no} tidak ditemukan")
    return pr


def fetch_procurement_officers():
    """Staf SCM aktif dari HRM (GET /api/v1/external/employees?role=SCM_OPS), atau None kalau HRM tak terjangkau."""
    resp = send("HRM", "GET", "/api/v1/external/employees?role=SCM_OPS&status=AKTIF")
    if not ok(resp):
        return None
    try:
        return resp.json().get("items", [])
    except ValueError:
        return None


def assign_officer(pr_no, employee_code):
    employee_code = (employee_code or "").strip().upper()
    if not employee_code or len(employee_code) > 20:
        raise FlowError("Kode petugas pengadaan wajib diisi (mis. EMP-003)")
    with transaction() as cur:
        pr = _get_pr(cur, pr_no)
        if pr["status"] != "DRAFT":
            raise FlowError("Petugas hanya bisa diganti saat PR masih DRAFT")
        cur.execute("UPDATE purchase_requests SET assigned_officer_id = %s WHERE id = %s", (employee_code, pr["id"]))


# ---------- Purchase order + anggaran Keuangan ----------

def create_pos(pr_no):
    """PR DRAFT -> satu PO per supplier, lalu kirim tiap PO ke Keuangan. Kembalikan [(po_no, status, pesan)]."""
    with transaction() as cur:
        pr = _get_pr(cur, pr_no)
        if pr["status"] != "DRAFT":
            raise FlowError("PO untuk PR ini sudah dibuat")
        if not pr["assigned_officer_id"]:
            raise FlowError("Pilih petugas pengadaan dulu (arahan dosen: pengadaan di-assign ke orang)")
        by_supplier = defaultdict(list)
        for item in pr_items(cur, pr["id"]):
            if item["supplier_id"] is None:
                raise FlowError(f"Bahan {item['material_id']} belum punya harga dari supplier aktif (Master data)")
            by_supplier[item["supplier_id"]].append(item)
        po_nos = []
        for supplier_id, items in sorted(by_supplier.items()):
            po_id, po_no = _insert_numbered(cur, "purchase_orders", "po_no", "PO", {
                "pr_id": pr["id"], "supplier_id": supplier_id, "assigned_officer_id": pr["assigned_officer_id"]})
            for i in items:
                cur.execute("INSERT INTO purchase_order_details (po_id, material_id, qty, unit_price_minor)"
                            " VALUES (%s, %s, %s, %s)", (po_id, i["material_id"], i["qty"], i["unit_price_minor"]))
            po_nos.append(po_no)
        cur.execute("UPDATE purchase_requests SET status = 'PO_CREATED' WHERE id = %s", (pr["id"],))
    return [(po_no, *send_po_to_finance(po_no)) for po_no in po_nos]


def _po(po_no, lock=False, cur=None):
    sql = "SELECT * FROM purchase_orders WHERE po_no = %s" + (" FOR UPDATE" if lock else "")
    if cur is None:
        po = fetch_one(sql, (po_no,))
    else:
        cur.execute(sql, (po_no,))
        po = cur.fetchone()
    if not po:
        raise LookupError(f"PO {po_no} tidak ditemukan")
    return po


def _po_items(po_id):
    return fetch_all("SELECT d.material_id AS item_code, m.name AS item_name, d.qty, d.unit_price_minor"
                     " FROM purchase_order_details d JOIN raw_materials m ON m.id = d.material_id"
                     " WHERE d.po_id = %s ORDER BY d.material_id", (po_id,))


def remaining_budget(cost_center=None, period=None):
    """GET /v1/budgets/{cost_center}/remaining?period=YYYY-MM ke Keuangan.
    Kembalikan (remaining_minor | None, pesan). None = Keuangan tak terjangkau atau budget tak ditemukan;
    pemanggil tetap boleh lanjut karena POST /v1/purchase-orders adalah keputusan final Keuangan."""
    cc = cost_center or os.getenv("FINANCE_COST_CENTER", "CC-200")
    path = f"/v1/budgets/{quote(cc, safe='')}/remaining"
    if period:
        path += f"?period={period}"
    resp = send("FINANCE", "GET", path)
    if not ok(resp):
        return None, error_message(resp)
    try:
        value = int(resp.json()["remaining_minor"])
    except (ValueError, KeyError, TypeError):
        return None, "Respons Keuangan tidak berisi remaining_minor"
    label = f"sisa anggaran {cc} {period}" if period else f"sisa anggaran {cc}"
    return value, f"{label}: {value} minor"


def budget_report(period=None):
    """GET /v1/reports/budget?period=YYYY-MM ke Keuangan.
    Kembalikan (dict cost_center -> remaining_minor | None, pesan error | None)."""
    path = "/v1/reports/budget" + (f"?period={period}" if period else "")
    resp = send("FINANCE", "GET", path)
    if not ok(resp):
        return None, error_message(resp)
    try:
        budgets = resp.json()["budgets"]
        return {str(k): int(v) for k, v in budgets.items()}, None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, "Respons Keuangan tidak berisi budgets"


def send_po_to_finance(po_no):
    """POST /v1/purchase-orders. Bisa diulang: Idempotency-Key sama -> Keuangan membalas respons lama.

    Kembalikan (status PO baru, pesan Keuangan)."""
    po = _po(po_no)
    if po["status"] != "PENDING_BUDGET":
        raise FlowError(f"PO berstatus {po['status']}, tidak perlu dikirim lagi")
    payload = {
        "po_code": po_no, "supplier_code": po["supplier_id"],
        "cost_center": os.getenv("FINANCE_COST_CENTER", "CC-200"),
        "period": po["created_at"][:7],  # dari tanggal PO, supaya payload kiriman ulang selalu sama
        "items": _po_items(po["id"]), "currency": "IDR",
    }
    remaining, budget_note = remaining_budget(payload["cost_center"], payload["period"])
    total = sum(i["qty"] * i["unit_price_minor"] for i in payload["items"])
    budget_prefix = f"{budget_note}; total PO {total} minor. " if remaining is not None else ""
    approval_id = None
    resp = send("FINANCE", "POST", "/v1/purchase-orders", payload, idempotency_key=f"purchase-order:{po_no}")
    if resp is not None and resp.status_code == 202:  # gerbang approval manual: belum terposting, jangan ORDERED
        try:
            approval_id = resp.json().get("approval_id")
        except (ValueError, AttributeError):
            approval_id = None
        status, note = "PO_PENDING_APPROVAL", budget_prefix + f"Menunggu approval Keuangan (approval_id={approval_id})"
    elif ok(resp):
        status, note = "ORDERED", budget_prefix + "Anggaran direservasi Keuangan"
    elif resp is not None and resp.status_code == 422:  # BUDGET_INSUFFICIENT dll.: keputusan final Keuangan
        status, note = "BUDGET_REJECTED", budget_prefix + error_message(resp)
    else:
        status, note = "PENDING_BUDGET", budget_prefix + f"Belum terkirim ({error_message(resp)}), kirim ulang nanti"
    with transaction() as cur:
        cur.execute("UPDATE purchase_orders SET status = %s, finance_note = %s, approval_id = %s"
                    " WHERE id = %s AND status = 'PENDING_BUDGET'", (status, note[:255], approval_id, po["id"]))
    return status, note


# ---------- Goods receipt ----------

def receive_goods(po_no, quantities, received_at, employee_id=None):
    """Catat goods receipt: stok bertambah, mutasi tercatat, pesanan yang menunggu dialokasikan.

    quantities: {material_id: jumlah diterima (int >= 0)}. Kembalikan (gr_no, order yang jadi siap, (ok, pesan)).
    """
    with transaction() as cur:
        po = _po(po_no, lock=True, cur=cur)
        if po["status"] != "ORDERED":
            raise FlowError(f"PO berstatus {po['status']}; barang hanya bisa diterima untuk PO ORDERED")
        cur.execute("SELECT material_id, qty FROM purchase_order_details WHERE po_id = %s", (po["id"],))
        ordered = {r["material_id"]: r["qty"] for r in cur.fetchall()}
        if set(quantities) - set(ordered):
            raise FlowError("Ada bahan yang tidak ada di PO")
        if any(type(q) is not int or q < 0 for q in quantities.values()) or not any(quantities.values()):
            raise FlowError("Jumlah diterima harus bilangan bulat >= 0 dan minimal satu bahan > 0")
        if any(q > ordered[m] for m, q in quantities.items()):  # Keuangan menolak GR melebihi PO
            raise FlowError("Jumlah diterima tidak boleh melebihi jumlah di PO")
        if quantities != ordered:  # D10: three-way match eksak, penerimaan sebagian ditolak
            raise FlowError("Penerimaan sebagian tidak diizinkan kontrak: isi sesuai jumlah PO")
        gr_id, gr_no = _insert_numbered(cur, "goods_receipts", "gr_no", "GR", {
            "po_id": po["id"], "received_at": received_at, "employee_id": employee_id})
        for material_id, qty in quantities.items():
            if qty == 0:
                continue
            cur.execute("INSERT INTO goods_receipt_details (gr_id, material_id, qty_received) VALUES (%s, %s, %s)",
                        (gr_id, material_id, qty))
            cur.execute("UPDATE raw_materials SET stock = stock + %s WHERE id = %s", (qty, material_id))
            cur.execute("INSERT INTO stock_movements (item_type, item_id, direction, qty, ref_type, ref_no, employee_id)"
                        " VALUES ('MATERIAL', %s, 'IN', %s, 'GOODS_RECEIPT', %s, %s)",
                        (material_id, qty, gr_no, employee_id))
        cur.execute("UPDATE purchase_orders SET status = 'RECEIVED' WHERE id = %s", (po["id"],))
        ready_orders = allocate_waiting_orders(cur)
    return gr_no, ready_orders, send_gr_to_finance(gr_no)


def _gr_items(gr_id):
    return fetch_all(
        "SELECT g.material_id AS item_code, m.name AS item_name, g.qty_received AS qty, d.unit_price_minor"
        " FROM goods_receipt_details g JOIN goods_receipts r ON r.id = g.gr_id"
        " JOIN raw_materials m ON m.id = g.material_id"
        " JOIN purchase_order_details d ON d.po_id = r.po_id AND d.material_id = g.material_id"
        " WHERE g.gr_id = %s ORDER BY g.material_id", (gr_id,))


def send_gr_to_finance(gr_no):
    """POST /v1/goods-receipts (ownership BUYER, bukan konsinyasi). Kembalikan (berhasil?, pesan)."""
    gr = fetch_one("SELECT r.*, po.po_no FROM goods_receipts r JOIN purchase_orders po ON po.id = r.po_id"
                   " WHERE r.gr_no = %s", (gr_no,))
    if not gr:
        raise LookupError(f"GR {gr_no} tidak ditemukan")
    payload = {"gr_code": gr_no, "po_code": gr["po_no"], "items": _gr_items(gr["id"]),
               "ownership": "BUYER", "currency": "IDR"}
    resp = send("FINANCE", "POST", "/v1/goods-receipts", payload, idempotency_key=f"goods-receipt:{gr_no}")
    if ok(resp):
        with transaction() as cur:
            cur.execute("UPDATE goods_receipts SET sent_to_finance = TRUE WHERE id = %s", (gr["id"],))
        return True, "GR diterima Keuangan"
    return False, error_message(resp)


# ---------- Tagihan supplier (three-way match) ----------

def submit_vendor_bill(po_no, supplier_invoice_no, bill_date):
    """Kirim tagihan supplier ke Keuangan. Item = isi GR, jadi PO/GR/tagihan cocok persis."""
    supplier_invoice_no = (supplier_invoice_no or "").strip()
    if not supplier_invoice_no or len(supplier_invoice_no) > 30:
        raise FlowError("Nomor tagihan supplier wajib diisi (maks 30 karakter)")
    po = _po(po_no)
    if po["status"] != "RECEIVED" or po["supplier_invoice_no"]:
        raise FlowError("Tagihan hanya untuk PO yang barangnya sudah diterima dan belum ditagihkan")
    gr = fetch_one("SELECT id, gr_no, sent_to_finance FROM goods_receipts WHERE po_id = %s", (po["id"],))
    if not gr["sent_to_finance"]:
        raise FlowError(f"{gr['gr_no']} belum diterima Keuangan; kirim ulang GR dulu")
    payload = {"supplier_invoice_no": supplier_invoice_no, "po_code": po_no, "gr_code": gr["gr_no"],
               "bill_date": str(bill_date), "items": _gr_items(gr["id"]), "currency": "IDR"}
    resp = send("FINANCE", "POST", "/v1/vendor-bills", payload,
                idempotency_key=f"vendor-bill:{supplier_invoice_no}")
    if resp is not None and resp.status_code == 202:  # gerbang approval: catat pending, utang belum terposting di Keuangan
        try:
            body = resp.json()
        except (ValueError, AttributeError):
            body = {}
        with transaction() as cur:
            cur.execute("UPDATE purchase_orders SET supplier_invoice_no = %s, bill_date = %s,"
                        " bill_status = 'VENDOR_BILL_PENDING_APPROVAL', approval_id = %s"
                        " WHERE id = %s AND supplier_invoice_no IS NULL",
                        (supplier_invoice_no, bill_date, body.get("approval_id"), po["id"]))
        return body
    if not ok(resp):
        raise FlowError(f"Keuangan menolak tagihan: {error_message(resp)}")
    body = resp.json()
    bill_status = body.get("status") if body.get("status") in (
        "MATCHED", "UNPAID", "PAID", "VENDOR_BILL_PENDING_APPROVAL", "VENDOR_BILL_REJECTED") else "MATCHED"
    with transaction() as cur:
        cur.execute("UPDATE purchase_orders SET supplier_invoice_no = %s, bill_date = %s, bill_status = %s,"
                    " payable_minor = %s WHERE id = %s AND supplier_invoice_no IS NULL",
                    (supplier_invoice_no, bill_date, bill_status, body.get("payable_minor"),
                     po["id"]))
    return body


def set_bill_status(bill_no, status, payable_minor=None):
    """Callback Keuangan POST /api/v1/external/vendor-bills/{bill_no}/status. Status PAID tidak bisa mundur."""
    if status not in ("UNPAID", "PAID"):
        raise ValueError("status harus UNPAID atau PAID")
    with transaction() as cur:
        cur.execute("SELECT id, bill_status FROM purchase_orders WHERE supplier_invoice_no = %s FOR UPDATE",
                    (bill_no,))
        po = cur.fetchone()
        if not po:
            raise LookupError(f"Tagihan {bill_no} tidak dikenal SCM")
        if po["bill_status"] != "PAID":
            cur.execute("UPDATE purchase_orders SET bill_status = %s, payable_minor = COALESCE(%s, payable_minor)"
                        " WHERE id = %s", (status, payable_minor, po["id"]))
