"""Produksi & pengiriman (Tabel 3.5 langkah 8-10):

  MATERIAL_READY -> produksi selesai: bahan keluar dari stok, produk jadi masuk -> PRODUCED
                    -> biaya bahan dikirim ke Keuangan (POST /v1/production-costs)
  PRODUCED       -> kirim: produk jadi keluar -> SHIPPED -> callback ke CRM
                    (PATCH /v1/crm/orders/{order_id}/status; CRM lalu meminta invoice ke Keuangan)

Setiap status MATERIAL_READY, PRODUCED, SHIPPED dikirim ke CRM (PATCH /v1/crm/orders/{order_id}/status).
Pengecualian: pesanan yang langsung MATERIAL_READY saat masuk tidak di-callback, karena CRM masih di tengah
request POST-nya (callback di situ bisa saling menunggu); CRM melihatnya di respons POST / lewat GET, atau
petugas menekan "Kirim status ke CRM" di dashboard.
"""
from datetime import date
from urllib.parse import quote

from backend.db import fetch_one, transaction
from backend.integrations import error_message, ok, send
from backend.procurement import FlowError, lock_needs, order_items


def _lock_order(cur, order_id):
    cur.execute("SELECT * FROM production_requests WHERE order_id = %s FOR UPDATE", (order_id,))
    order = cur.fetchone()
    if not order:
        raise LookupError(f"Pesanan {order_id} tidak ditemukan")
    return order


def _movement(cur, item_type, item_id, direction, qty, ref_type, ref_no, employee_id):
    cur.execute("INSERT INTO stock_movements (item_type, item_id, direction, qty, ref_type, ref_no, employee_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)", (item_type, item_id, direction, qty, ref_type, ref_no, employee_id))


def finish_production(order_id, employee_id=None):
    """Catat pemakaian bahan sesuai BOM, tambah stok produk jadi, lalu kirim biaya ke Keuangan.

    Kembalikan (biaya, (Keuangan menerima?, pesan), (CRM menerima?, pesan))."""
    with transaction() as cur:
        order = _lock_order(cur, order_id)
        if order["status"] != "MATERIAL_READY":
            raise FlowError(f"Pesanan berstatus {order['status']}; produksi hanya untuk MATERIAL_READY")
        items = order_items(cur, order["id"])
        for n in lock_needs(cur, items):
            # bahan ini sudah dialokasikan saat MATERIAL_READY, jadi alokasinya ikut dilepas
            cur.execute("UPDATE raw_materials SET stock = stock - %s, allocated_stock = allocated_stock - %s"
                        " WHERE id = %s AND stock >= %s", (n["need"], n["need"], n["material_id"], n["need"]))
            if cur.rowcount == 0:
                raise FlowError(f"Stok {n['material_id']} kurang dari kebutuhan, cek mutasi stok")
            _movement(cur, "MATERIAL", n["material_id"], "OUT", n["need"], "USAGE", order_id, employee_id)
        for item in items:
            cur.execute("UPDATE products SET finished_stock = finished_stock + %s WHERE id = %s",
                        (item["quantity"], item["product_id"]))
            _movement(cur, "PRODUCT", item["product_id"], "IN", item["quantity"], "PRODUCTION", order_id, employee_id)
        cur.execute("UPDATE production_requests SET status = 'PRODUCED', crm_notified = FALSE WHERE id = %s", (order["id"],))
        # biaya = bahan sesuai BOM x harga terbaru tiap bahan, untuk semua produk pesanan
        cur.execute("SELECT ROUND(SUM(b.qty_per_unit * i.quantity * (SELECT p.price_minor FROM material_prices p"
                    "  WHERE p.material_id = b.material_id ORDER BY p.effective_date DESC, p.id DESC LIMIT 1)))"
                    " AS amount FROM production_request_items i JOIN bill_of_materials b ON b.product_id = i.product_id"
                    " WHERE i.production_request_id = %s", (order["id"],))
        amount = int(cur.fetchone()["amount"] or 0)
        cur.execute("INSERT INTO production_costs (production_request_id, amount_minor, recorded_on)"
                    " VALUES (%s, %s, %s)", (order["id"], amount, date.today()))
    return amount, send_cost_to_finance(order_id), notify_crm(order_id)


def send_cost_to_finance(order_id):
    """POST /v1/production-costs. Aman diulang (Idempotency-Key tetap). Kembalikan (berhasil?, pesan)."""
    cost = fetch_one("SELECT c.id, c.amount_minor, c.recorded_on FROM production_costs c JOIN production_requests o"
                     " ON o.id = c.production_request_id WHERE o.order_id = %s", (order_id,))
    if not cost:
        raise FlowError("Biaya produksi belum ada; selesaikan produksi dulu")
    resp = send("FINANCE", "POST", "/v1/production-costs",
                {"order_code": order_id, "amount_minor": cost["amount_minor"],
                 "recorded_on": cost["recorded_on"], "currency": "IDR"},
                idempotency_key=f"production-cost:{order_id}")
    if resp is not None and resp.status_code == 202:  # gerbang approval manual: belum terposting, jangan tandai terkirim
        try:
            approval_id = resp.json().get("approval_id")
        except (ValueError, AttributeError):
            approval_id = None
        with transaction() as cur:
            cur.execute("UPDATE production_costs SET approval_id = %s,"
                        " approval_status = 'PRODUCTION_COST_PENDING_APPROVAL' WHERE id = %s", (approval_id, cost["id"]))
        return False, f"Biaya menunggu approval Keuangan (approval_id={approval_id}). Cek lagi setelah diputuskan."
    try:
        kode = (resp.json().get("error") or {}).get("code") if resp is not None else None
    except (ValueError, AttributeError):
        kode = None
    # 409 PRODUCTION_COST_EXISTS = Keuangan sudah punya biaya pesanan ini (sukses);
    # 409 IDEMPOTENCY_CONFLICT dan kode lain = gagal, jangan tandai terkirim.
    if not ok(resp) and not (resp is not None and resp.status_code == 409 and kode == "PRODUCTION_COST_EXISTS"):
        return False, f"Keuangan belum menerima ({error_message(resp)}). Kirim ulang dari dashboard."
    with transaction() as cur:
        cur.execute("UPDATE production_costs SET sent_to_finance_at = NOW() WHERE id = %s", (cost["id"],))
    return True, "biaya tercatat sebagai HPP di Keuangan"


def ship_order(order_id, shipped_at=None, employee_id=None):
    """Kirim seluruh pesanan: produk jadi keluar, status SHIPPED, lalu beri tahu CRM.

    Kembalikan (shipment_no, (CRM menerima?, pesan))."""
    shipped_at = shipped_at or date.today()
    with transaction() as cur:
        order = _lock_order(cur, order_id)
        if order["status"] != "PRODUCED":
            raise FlowError(f"Pesanan berstatus {order['status']}; hanya pesanan PRODUCED yang bisa dikirim")
        shipment_no = f"SHP-{order['id']:04d}"
        items = order_items(cur, order["id"])
        for item in items:
            cur.execute("UPDATE products SET finished_stock = finished_stock - %s WHERE id = %s AND finished_stock >= %s",
                        (item["quantity"], item["product_id"], item["quantity"]))
            if cur.rowcount == 0:
                raise FlowError(f"Stok produk jadi {item['product_id']} tidak cukup untuk dikirim")
            _movement(cur, "PRODUCT", item["product_id"], "OUT", item["quantity"], "SHIPMENT", shipment_no, employee_id)
        cur.execute("UPDATE production_requests SET status = 'SHIPPED', shipped_qty = %s, shipped_at = %s,"
                    " shipment_no = %s, crm_notified = FALSE WHERE id = %s",
                    (sum(i["quantity"] for i in items), shipped_at, shipment_no, order["id"]))
    return shipment_no, notify_crm(order_id)


def notify_crm(order_id):
    """Kirim status pesanan sekarang (MATERIAL_READY / PRODUCED / SHIPPED) ke CRM.

    Aman diulang per transisi: Idempotency-Key per status boundary (sales-order-status:{order_id}:{status}),
    jadi retry transisi yang sama aman, tetapi transisi berikutnya tidak tertolak sebagai replay. Kembalikan (berhasil?, pesan)."""
    order = fetch_one("SELECT id, status, shipped_qty, shipped_at, shipment_no FROM production_requests"
                      " WHERE order_id = %s", (order_id,))
    if not order:
        raise LookupError(f"Pesanan {order_id} tidak ditemukan")
    if order["status"] not in ("MATERIAL_READY", "PRODUCED", "SHIPPED"):
        raise FlowError(f"Status {order['status']} tidak dikirim ke CRM")
    payload = {"order_id": order_id, "status": order["status"]}
    if order["status"] == "SHIPPED":
        payload.update(shipped_qty=order["shipped_qty"], shipped_at=order["shipped_at"], shipment_no=order["shipment_no"])
    resp = send("CRM", "PATCH", f"/v1/crm/orders/{quote(order_id, safe='')}/status", payload,
                idempotency_key=f"sales-order-status:{order_id}:{order['status']}")
    if not ok(resp):
        return False, f"CRM belum menerima ({error_message(resp)}). CRM tetap bisa membaca status lewat GET."
    with transaction() as cur:
        cur.execute("UPDATE production_requests SET crm_notified = TRUE WHERE id = %s AND status = %s",
                    (order["id"], order["status"]))
    if order["status"] == "SHIPPED":
        return True, "CRM menerima status SHIPPED dan akan meminta invoice ke Keuangan"
    return True, f"CRM menerima status {order['status']}"
