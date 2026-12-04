"""Produksi & pengiriman (Tabel 3.5 langkah 8-10):

  MATERIAL_READY -> produksi selesai: bahan keluar dari stok, produk jadi masuk -> PRODUCED
                    -> biaya bahan dikirim ke Keuangan (POST /v1/production-costs)
  PRODUCED       -> kirim: produk jadi keluar -> SHIPPED -> callback ke CRM
                    (PATCH /v1/crm/orders/{order_id}/status; CRM lalu meminta invoice ke Keuangan)

Status lain (MATERIAL_READY, PRODUCED) tidak di-push: CRM membacanya lewat GET /v1/scm/production-requests/{id}.
"""
from datetime import date
from urllib.parse import quote

from backend.db import fetch_one, transaction
from backend.integrations import error_message, ok, send
from backend.procurement import FlowError


def _lock_order(cur, order_id):
    cur.execute("SELECT * FROM production_requests WHERE order_id = %s FOR UPDATE", (order_id,))
    order = cur.fetchone()
    if not order:
        raise LookupError(f"Pesanan {order_id} tidak ditemukan")
    return order


def finish_production(order_id):
    """Catat pemakaian bahan sesuai BOM, tambah stok produk jadi, lalu kirim biaya ke Keuangan.

    Kembalikan (biaya, (Keuangan menerima?, pesan))."""
    with transaction() as cur:
        order = _lock_order(cur, order_id)
        if order["status"] != "MATERIAL_READY":
            raise FlowError(f"Pesanan berstatus {order['status']}; produksi hanya untuk MATERIAL_READY")
        cur.execute("SELECT b.material_id, b.qty_per_unit * %s AS need, m.stock FROM bill_of_materials b"
                    " JOIN raw_materials m ON m.id = b.material_id WHERE b.product_id = %s FOR UPDATE",
                    (order["quantity"], order["product_id"]))
        for row in cur.fetchall():
            if row["stock"] < row["need"]:
                raise FlowError(f"Stok {row['material_id']} kurang dari kebutuhan, cek mutasi stok")
            # bahan ini sudah dialokasikan saat MATERIAL_READY, jadi alokasinya ikut dilepas
            cur.execute("UPDATE raw_materials SET stock = stock - %s, allocated_stock = allocated_stock - %s"
                        " WHERE id = %s", (row["need"], row["need"], row["material_id"]))
            cur.execute("INSERT INTO stock_movements (item_type, item_id, direction, qty, ref_type, ref_no)"
                        " VALUES ('MATERIAL', %s, 'OUT', %s, 'USAGE', %s)", (row["material_id"], row["need"], order_id))
        cur.execute("UPDATE products SET finished_stock = finished_stock + %s WHERE id = %s",
                    (order["quantity"], order["product_id"]))
        cur.execute("INSERT INTO stock_movements (item_type, item_id, direction, qty, ref_type, ref_no)"
                    " VALUES ('PRODUCT', %s, 'IN', %s, 'PRODUCTION', %s)", (order["product_id"], order["quantity"], order_id))
        cur.execute("UPDATE production_requests SET status = 'PRODUCED' WHERE id = %s", (order["id"],))
        # biaya = bahan sesuai BOM x harga terbaru tiap bahan
        cur.execute("SELECT ROUND(SUM(b.qty_per_unit * %s * (SELECT p.price_minor FROM material_prices p"
                    "  WHERE p.material_id = b.material_id ORDER BY p.effective_date DESC, p.id DESC LIMIT 1)))"
                    " AS amount FROM bill_of_materials b WHERE b.product_id = %s",
                    (order["quantity"], order["product_id"]))
        amount = int(cur.fetchone()["amount"] or 0)
        cur.execute("INSERT INTO production_costs (production_request_id, amount_minor, recorded_on)"
                    " VALUES (%s, %s, %s)", (order["id"], amount, date.today()))
    return amount, send_cost_to_finance(order_id)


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
    # 409 PRODUCTION_COST_EXISTS = Keuangan sudah punya biaya pesanan ini, jadi dianggap terkirim
    if not ok(resp) and not (resp is not None and resp.status_code == 409):
        return False, f"Keuangan belum menerima ({error_message(resp)}). Kirim ulang dari dashboard."
    with transaction() as cur:
        cur.execute("UPDATE production_costs SET sent_to_finance_at = NOW() WHERE id = %s", (cost["id"],))
    return True, "biaya tercatat sebagai HPP di Keuangan"


def ship_order(order_id, shipped_at=None):
    """Kirim seluruh pesanan: produk jadi keluar, status SHIPPED, lalu beri tahu CRM.

    Kembalikan (shipment_no, (CRM menerima?, pesan))."""
    shipped_at = shipped_at or date.today()
    with transaction() as cur:
        order = _lock_order(cur, order_id)
        if order["status"] != "PRODUCED":
            raise FlowError(f"Pesanan berstatus {order['status']}; hanya pesanan PRODUCED yang bisa dikirim")
        cur.execute("SELECT finished_stock FROM products WHERE id = %s FOR UPDATE", (order["product_id"],))
        if cur.fetchone()["finished_stock"] < order["quantity"]:
            raise FlowError("Stok produk jadi tidak cukup untuk dikirim")
        shipment_no = f"SHP-{order['id']:04d}"
        cur.execute("UPDATE products SET finished_stock = finished_stock - %s WHERE id = %s",
                    (order["quantity"], order["product_id"]))
        cur.execute("INSERT INTO stock_movements (item_type, item_id, direction, qty, ref_type, ref_no)"
                    " VALUES ('PRODUCT', %s, 'OUT', %s, 'SHIPMENT', %s)", (order["product_id"], order["quantity"], shipment_no))
        cur.execute("UPDATE production_requests SET status = 'SHIPPED', shipped_qty = quantity, shipped_at = %s,"
                    " shipment_no = %s WHERE id = %s", (shipped_at, shipment_no, order["id"]))
    return shipment_no, notify_crm_shipped(order_id)


def notify_crm_shipped(order_id):
    """Callback SHIPPED ke CRM. Aman diulang: CRM mengabaikan status yang sama. Kembalikan (berhasil?, pesan)."""
    order = fetch_one("SELECT id, status, shipped_qty, shipped_at, shipment_no FROM production_requests"
                      " WHERE order_id = %s", (order_id,))
    if not order:
        raise LookupError(f"Pesanan {order_id} tidak ditemukan")
    if order["status"] != "SHIPPED":
        raise FlowError("Pesanan belum dikirim")
    payload = {"order_id": order_id, "status": "SHIPPED", "shipped_qty": order["shipped_qty"],
               "shipped_at": order["shipped_at"], "shipment_no": order["shipment_no"]}
    resp = send("CRM", "PATCH", f"/v1/crm/orders/{quote(order_id, safe='')}/status", payload)
    if not ok(resp):
        return False, f"CRM belum menerima ({error_message(resp)}). CRM tetap bisa membaca status lewat GET."
    with transaction() as cur:
        cur.execute("UPDATE production_requests SET crm_notified = TRUE WHERE id = %s", (order["id"],))
    return True, "CRM menerima status SHIPPED dan akan meminta invoice ke Keuangan"
