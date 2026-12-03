"""Halaman web untuk petugas SCM (Jinja + Bootstrap, template di frontend/templates)."""
from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from backend import procurement, production
from backend.db import fetch_all, fetch_one, get_db
from backend.procurement import FlowError

bp = Blueprint("web", __name__)


def _run(action, *args):
    """Jalankan aksi alur; kesalahan status jadi pesan flash, bukan halaman error."""
    try:
        return action(*args)
    except FlowError as e:
        flash(str(e), "warning")
    except LookupError:
        abort(404)
    return None


def _flash_finance(label, sent_ok, message):
    flash(f"{label}: {message}", "success" if sent_ok else "warning")


@bp.get("/")
def dashboard():
    materials = fetch_all(
        "SELECT id, name, unit, stock, allocated_stock, min_stock,"
        " stock - allocated_stock < min_stock AS below_min FROM raw_materials ORDER BY below_min DESC, id")
    orders = fetch_all(
        "SELECT o.order_id, o.product_id, o.quantity, o.requested_date, o.status, o.shipment_no, o.crm_notified,"
        " (SELECT pr.pr_no FROM purchase_requests pr WHERE pr.production_request_id = o.id LIMIT 1) AS pr_no"
        " FROM production_requests o ORDER BY o.id DESC LIMIT 10")
    return render_template("dashboard.html", materials=materials, orders=orders)


# ---------- Produksi & pengiriman ----------

@bp.post("/orders/<order_id>/produced")
def finish_production(order_id):
    if _run(production.finish_production, order_id):
        flash(f"Produksi {order_id} selesai: bahan keluar dari stok, produk jadi bertambah.", "success")
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/ship")
def ship_order(order_id):
    result = _run(production.ship_order, order_id)
    if result:
        shipment_no, (sent, message) = result
        flash(f"{order_id} dikirim ({shipment_no}).", "success")
        _flash_finance("Callback ke CRM", sent, message)
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/notify-crm")
def notify_crm(order_id):
    result = _run(production.notify_crm_shipped, order_id)
    if result:
        _flash_finance("Callback ke CRM", *result)
    return redirect(url_for("web.dashboard"))


# ---------- Pengadaan ----------

@bp.get("/procurement")
def procurement_list():
    prs = fetch_all(
        "SELECT pr.pr_no, o.order_id, pr.status, pr.assigned_officer_id, pr.created_at"
        " FROM purchase_requests pr LEFT JOIN production_requests o ON o.id = pr.production_request_id"
        " ORDER BY pr.id DESC")
    pos = fetch_all(
        "SELECT po.po_no, pr.pr_no, s.name AS supplier, po.status, po.bill_status,"
        " (SELECT SUM(d.qty * d.unit_price_minor) FROM purchase_order_details d WHERE d.po_id = po.id) AS total"
        " FROM purchase_orders po JOIN purchase_requests pr ON pr.id = po.pr_id"
        " JOIN suppliers s ON s.id = po.supplier_id ORDER BY po.id DESC")
    return render_template("procurement.html", prs=prs, pos=pos)


@bp.post("/orders/<order_id>/purchase-request")
def create_purchase_request(order_id):
    pr_no = _run(procurement.create_pr_for_order, order_id)
    return redirect(url_for("web.purchase_request", pr_no=pr_no) if pr_no else url_for("web.dashboard"))


@bp.get("/purchase-requests/<pr_no>")
def purchase_request(pr_no):
    pr = fetch_one("SELECT pr.*, o.order_id FROM purchase_requests pr"
                   " LEFT JOIN production_requests o ON o.id = pr.production_request_id WHERE pr.pr_no = %s", (pr_no,))
    if not pr:
        abort(404)
    with get_db().cursor() as cur:
        items = procurement.pr_items(cur, pr["id"])
    pos = fetch_all("SELECT po_no, status FROM purchase_orders WHERE pr_id = %s ORDER BY id", (pr["id"],))
    officers = procurement.fetch_procurement_officers() if pr["status"] == "DRAFT" else []
    return render_template("purchase_request.html", pr=pr, items=items, pos=pos, officers=officers)


@bp.post("/purchase-requests/<pr_no>/officer")
def assign_officer(pr_no):
    _run(procurement.assign_officer, pr_no, request.form.get("employee_code"))
    return redirect(url_for("web.purchase_request", pr_no=pr_no))


@bp.post("/purchase-requests/<pr_no>/purchase-orders")
def create_purchase_orders(pr_no):
    for po_no, status, note in _run(procurement.create_pos, pr_no) or []:
        _flash_finance(f"{po_no} {status}", status == "ORDERED", note)
    return redirect(url_for("web.purchase_request", pr_no=pr_no))


@bp.get("/purchase-orders/<po_no>")
def purchase_order(po_no):
    po = fetch_one("SELECT po.*, pr.pr_no, s.name AS supplier FROM purchase_orders po"
                   " JOIN purchase_requests pr ON pr.id = po.pr_id JOIN suppliers s ON s.id = po.supplier_id"
                   " WHERE po.po_no = %s", (po_no,))
    if not po:
        abort(404)
    items = fetch_all(
        "SELECT d.material_id, m.name, m.unit, d.qty, d.unit_price_minor,"
        " (SELECT SUM(g.qty_received) FROM goods_receipt_details g JOIN goods_receipts r ON r.id = g.gr_id"
        "   WHERE r.po_id = d.po_id AND g.material_id = d.material_id) AS qty_received"
        " FROM purchase_order_details d JOIN raw_materials m ON m.id = d.material_id"
        " WHERE d.po_id = %s ORDER BY d.material_id", (po["id"],))
    receipt = fetch_one("SELECT gr_no, received_at, sent_to_finance FROM goods_receipts WHERE po_id = %s", (po["id"],))
    return render_template("purchase_order.html", po=po, items=items, receipt=receipt, today=date.today())


@bp.post("/purchase-orders/<po_no>/send")
def send_purchase_order(po_no):
    result = _run(procurement.send_po_to_finance, po_no)
    if result:
        status, note = result
        _flash_finance(f"{po_no} {status}", status == "ORDERED", note)
    return redirect(url_for("web.purchase_order", po_no=po_no))


@bp.post("/purchase-orders/<po_no>/receive")
def receive_goods(po_no):
    try:
        received_at = date.fromisoformat(request.form.get("received_at", ""))
        quantities = {k.removeprefix("qty_"): int(v) for k, v in request.form.items() if k.startswith("qty_")}
    except ValueError:
        flash("Tanggal atau jumlah tidak valid (jumlah harus bilangan bulat)", "warning")
        return redirect(url_for("web.purchase_order", po_no=po_no))
    result = _run(procurement.receive_goods, po_no, quantities, received_at)
    if result:
        gr_no, ready_orders, (sent, message) = result
        flash(f"{gr_no} dicatat, stok bertambah.", "success")
        if ready_orders:
            flash(f"Bahan siap untuk pesanan {', '.join(ready_orders)} (MATERIAL_READY).", "success")
        _flash_finance(f"{gr_no} ke Keuangan", sent, message)
    return redirect(url_for("web.purchase_order", po_no=po_no))


@bp.post("/goods-receipts/<gr_no>/send")
def send_goods_receipt(gr_no):
    po = fetch_one("SELECT po.po_no FROM goods_receipts r JOIN purchase_orders po ON po.id = r.po_id"
                   " WHERE r.gr_no = %s", (gr_no,))
    if not po:
        abort(404)
    result = _run(procurement.send_gr_to_finance, gr_no)
    if result:
        _flash_finance(f"{gr_no} ke Keuangan", *result)
    return redirect(url_for("web.purchase_order", po_no=po["po_no"]))


@bp.post("/purchase-orders/<po_no>/vendor-bill")
def submit_vendor_bill(po_no):
    try:
        bill_date = date.fromisoformat(request.form.get("bill_date", ""))
    except ValueError:
        flash("Tanggal tagihan tidak valid", "warning")
        return redirect(url_for("web.purchase_order", po_no=po_no))
    body = _run(procurement.submit_vendor_bill, po_no, request.form.get("supplier_invoice_no"), bill_date)
    if body:
        flash(f"Tagihan cocok dengan PO & GR ({body.get('status', 'MATCHED')}), utang tercatat di Keuangan.", "success")
    return redirect(url_for("web.purchase_order", po_no=po_no))


# ---------- Log integrasi ----------

@bp.get("/integration-logs")
def integration_logs():
    logs = fetch_all("SELECT * FROM integration_logs ORDER BY id DESC LIMIT 100")
    return render_template("integration_logs.html", logs=logs)
