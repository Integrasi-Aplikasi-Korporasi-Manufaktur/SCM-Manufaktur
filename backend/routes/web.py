"""Halaman web untuk petugas SCM (Jinja + Bootstrap, template di frontend/templates)."""
from datetime import date
from functools import wraps

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from backend import procurement, production, workforce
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


def _flash_partner(label, sent_ok, message):
    flash(f"{label}: {message}", "success" if sent_ok else "warning")


# ---------- Login & hak akses ----------

@bp.before_request
def require_login():
    if request.endpoint != "web.login" and not session.get("user"):
        return redirect(url_for("web.login", next=request.full_path.rstrip("?")))


def roles(*allowed):
    """Batasi aksi ke role tertentu; ADMIN selalu boleh."""
    def decorate(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if session["user"]["role"] not in (*allowed, "ADMIN"):
                flash(f"Akun {session['user']['username']} ({session['user']['role']}) tidak boleh melakukan aksi ini", "warning")
                return redirect(url_for("web.dashboard"))
            return view(*args, **kwargs)
        return wrapper
    return decorate


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = fetch_one("SELECT username, password_hash, role, employee_id FROM users WHERE username = %s",
                         (request.form.get("username", "").strip(),))
        if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
            session.clear()
            session["user"] = {k: user[k] for k in ("username", "role", "employee_id")}
            target = request.args.get("next", "")
            # hanya path lokal, supaya link login tidak bisa mengarahkan ke situs lain
            safe = target.startswith("/") and not target.startswith("//") and "\\" not in target
            return redirect(target if safe else url_for("web.dashboard"))
        flash("Username atau password salah", "danger")
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("web.login"))


# ---------- Dashboard ----------

@bp.get("/")
def dashboard():
    materials = fetch_all(
        "SELECT id, name, unit, stock, allocated_stock, min_stock,"
        " stock - allocated_stock < min_stock AS below_min FROM raw_materials ORDER BY below_min DESC, id")
    orders = fetch_all(
        "SELECT o.order_id, o.product_id, o.quantity, o.requested_date, o.status, o.shipment_no, o.crm_notified,"
        " (SELECT pr.pr_no FROM purchase_requests pr WHERE pr.production_request_id = o.id LIMIT 1) AS pr_no,"
        " c.id IS NOT NULL AND c.sent_to_finance_at IS NULL AS cost_unsent"
        " FROM production_requests o LEFT JOIN production_costs c ON c.production_request_id = o.id"
        " ORDER BY o.id DESC LIMIT 10")
    return render_template("dashboard.html", materials=materials, orders=orders)


# ---------- Produksi & pengiriman ----------

@bp.post("/orders/<order_id>/produced")
@roles("WAREHOUSE")
def finish_production(order_id):
    result = _run(production.finish_production, order_id)
    if result:
        amount, sent = result
        flash(f"Produksi {order_id} selesai: bahan keluar dari stok, produk jadi bertambah.", "success")
        _flash_partner(f"Biaya produksi Rp {amount:,.0f} ke Keuangan".replace(",", "."), *sent)
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/production-cost")
@roles("WAREHOUSE")
def send_production_cost(order_id):
    result = _run(production.send_cost_to_finance, order_id)
    if result:
        _flash_partner("Biaya produksi ke Keuangan", *result)
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/ship")
@roles("WAREHOUSE")
def ship_order(order_id):
    result = _run(production.ship_order, order_id)
    if result:
        shipment_no, (sent, message) = result
        flash(f"{order_id} dikirim ({shipment_no}).", "success")
        _flash_partner("Callback ke CRM", sent, message)
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/notify-crm")
@roles("WAREHOUSE")
def notify_crm(order_id):
    result = _run(production.notify_crm_shipped, order_id)
    if result:
        _flash_partner("Callback ke CRM", *result)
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
@roles("PROCUREMENT")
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
@roles("PROCUREMENT")
def assign_officer(pr_no):
    _run(procurement.assign_officer, pr_no, request.form.get("employee_code"))
    return redirect(url_for("web.purchase_request", pr_no=pr_no))


@bp.post("/purchase-requests/<pr_no>/purchase-orders")
@roles("PROCUREMENT")
def create_purchase_orders(pr_no):
    for po_no, status, note in _run(procurement.create_pos, pr_no) or []:
        _flash_partner(f"{po_no} {status}", status == "ORDERED", note)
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
@roles("PROCUREMENT")
def send_purchase_order(po_no):
    result = _run(procurement.send_po_to_finance, po_no)
    if result:
        status, note = result
        _flash_partner(f"{po_no} {status}", status == "ORDERED", note)
    return redirect(url_for("web.purchase_order", po_no=po_no))


@bp.post("/purchase-orders/<po_no>/receive")
@roles("WAREHOUSE")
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
        _flash_partner(f"{gr_no} ke Keuangan", sent, message)
    return redirect(url_for("web.purchase_order", po_no=po_no))


@bp.post("/goods-receipts/<gr_no>/send")
@roles("WAREHOUSE")
def send_goods_receipt(gr_no):
    po = fetch_one("SELECT po.po_no FROM goods_receipts r JOIN purchase_orders po ON po.id = r.po_id"
                   " WHERE r.gr_no = %s", (gr_no,))
    if not po:
        abort(404)
    result = _run(procurement.send_gr_to_finance, gr_no)
    if result:
        _flash_partner(f"{gr_no} ke Keuangan", *result)
    return redirect(url_for("web.purchase_order", po_no=po["po_no"]))


@bp.post("/purchase-orders/<po_no>/vendor-bill")
@roles("PROCUREMENT")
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


# ---------- Lembur & tenaga kerja (HRM) ----------

@bp.get("/workforce")
def workforce_page():
    return render_template(
        "workforce.html", today=date.today(),
        overtime=fetch_all("SELECT * FROM overtime_logs ORDER BY work_date DESC, id DESC LIMIT 50"),
        manpower=fetch_all("SELECT * FROM manpower_requests ORDER BY id DESC LIMIT 20"),
        orders=fetch_all("SELECT order_id FROM production_requests WHERE status <> 'SHIPPED' ORDER BY id DESC"),
        employees=procurement.fetch_procurement_officers())


@bp.post("/workforce/overtime")
@roles("WAREHOUSE")
def add_overtime():
    try:
        work_date = date.fromisoformat(request.form.get("work_date", ""))
        hours = float(request.form.get("hours", ""))
    except ValueError:
        flash("Tanggal atau jam lembur tidak valid", "warning")
        return redirect(url_for("web.workforce_page"))
    if _run(workforce.add_overtime, request.form.get("employee_code"), work_date, hours,
            request.form.get("note"), request.form.get("order_id") or None):
        flash("Lembur dicatat. HRM menariknya saat memproses payroll bulan itu.", "success")
    return redirect(url_for("web.workforce_page"))


@bp.post("/workforce/manpower")
@roles("WAREHOUSE")
def create_manpower_request():
    try:
        headcount = int(request.form.get("headcount", ""))
    except ValueError:
        flash("Jumlah orang harus bilangan bulat", "warning")
        return redirect(url_for("web.workforce_page"))
    f = request.form
    result = _run(workforce.create_manpower_request, f.get("department_code"), f.get("position_title"),
                  headcount, f.get("reason"), f.get("order_id") or None)
    if result:
        _flash_partner("Permintaan tenaga kerja ke HRM", *result[1])
    return redirect(url_for("web.workforce_page"))


@bp.post("/workforce/manpower/<int:request_id>/send")
@roles("WAREHOUSE")
def send_manpower_request(request_id):
    result = _run(workforce.send_manpower_request, request_id)
    if result:
        _flash_partner("Permintaan tenaga kerja ke HRM", *result)
    return redirect(url_for("web.workforce_page"))


# ---------- Log integrasi ----------

@bp.get("/integration-logs")
def integration_logs():
    logs = fetch_all("SELECT * FROM integration_logs ORDER BY id DESC LIMIT 100")
    return render_template("integration_logs.html", logs=logs)
