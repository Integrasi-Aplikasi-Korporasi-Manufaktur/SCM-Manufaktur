"""Halaman web untuk petugas SCM (Jinja + Bootstrap, template di frontend/templates)."""
from datetime import date, datetime
from functools import wraps

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from backend import complaints, events, master_data, procurement, production, workforce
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

@bp.app_context_processor
def role_helpers():
    # tombol yang tidak boleh dipakai role ini tidak ditampilkan; @roles tetap menjaga di server
    return {"can": lambda *allowed: session.get("user", {}).get("role") in (*allowed, "ADMIN")}


def _actor():
    """Siapa yang memindahkan stok: employee_code HRM, atau username kalau akun tidak terhubung ke HRM."""
    return session["user"]["employee_id"] or session["user"]["username"][:20]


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
    # shortcut: daftar akun di halaman login memudahkan demo; kembalikan ke input teks sebelum dipakai sungguhan
    return render_template("login.html", users=fetch_all("SELECT username, role FROM users ORDER BY id"))


@bp.get("/events")
def event_stream():
    """SSE: browser petugas menerima tanda saat CRM/HRM/Keuangan mengubah data lewat API."""
    return Response(events.stream(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("web.login"))


# ---------- Dashboard ----------

@bp.get("/")
def dashboard():
    period = request.args.get("period") or date.today().strftime("%Y-%m")
    budgets, budget_error = procurement.budget_report(period)
    materials = fetch_all(
        "SELECT m.id, m.name, m.unit, m.stock - m.allocated_stock AS available, m.min_stock,"
        f" m.min_stock > m.stock - m.allocated_stock AS below_min, {procurement.OPEN_RESTOCK_PR} AS restock_pr"
        " FROM raw_materials m ORDER BY m.min_stock = 0, (m.stock - m.allocated_stock) / NULLIF(m.min_stock, 0), m.id")
    orders = fetch_all(
        "SELECT o.order_id, o.requested_date,"
        " (SELECT GROUP_CONCAT(CONCAT(i.product_id, ' × ', i.quantity) ORDER BY i.product_id SEPARATOR ', ')"
        "   FROM production_request_items i WHERE i.production_request_id = o.id) AS products, o.status,"
        " c.amount_minor AS cost_minor, c.sent_to_finance_at AS cost_sent_at, c.approval_status AS cost_approval, o.shipment_no, o.crm_notified,"
        " (SELECT pr.pr_no FROM purchase_requests pr WHERE pr.production_request_id = o.id LIMIT 1) AS pr_no,"
        " c.id IS NOT NULL AND c.sent_to_finance_at IS NULL AS cost_unsent,"
        " o.status <> 'SHIPPED' AND o.requested_date < CURDATE() AS is_late"
        " FROM production_requests o LEFT JOIN production_costs c ON c.production_request_id = o.id"
        " ORDER BY o.id DESC LIMIT 10")
    stats = fetch_one(
        "SELECT COUNT(*) AS shipped, SUM(shipped_at <= requested_date) AS on_time,"
        " AVG(DATEDIFF(shipped_at, DATE(created_at))) AS cycle_days,"
        " (SELECT COUNT(*) FROM purchase_orders WHERE status IN ('PENDING_BUDGET', 'PO_PENDING_APPROVAL')) AS po_waiting,"
        " (SELECT SUM(m.stock * (SELECT p.price_minor FROM material_prices p WHERE p.material_id = m.id"
        "   ORDER BY p.effective_date DESC, p.id DESC LIMIT 1)) FROM raw_materials m) AS inventory_value"
        " FROM production_requests WHERE status = 'SHIPPED' AND shipped_at IS NOT NULL")
    pipeline = {r["status"]: r["n"] for r in fetch_all(
        "SELECT status, COUNT(*) AS n FROM production_requests GROUP BY status")}
    health = _integration_health()
    hour = datetime.now().hour
    greeting = "pagi" if hour < 11 else "siang" if hour < 15 else "sore" if hour < 18 else "malam"
    return render_template("dashboard.html", materials=materials, orders=orders, stats=stats,
                           greeting=greeting, budgets=budgets, budget_period=period, budget_error=budget_error,
                           pipeline=pipeline, health=health, actions=_actions(materials, health))


PARTNERS = {"CRM": ("CRM", "Kel. 7"), "HRM": ("HRM", "Kel. 12"), "FINANCE": ("Keuangan", "Kel. 2")}
FAILED = "(status_code IS NULL OR status_code >= 400)"  # same rule as the Log integrasi page


def _integration_health():
    """Success rate per partner over the last 7 days, plus whether the latest outbound call failed."""
    rows = {r["partner"]: r for r in fetch_all(
        f"SELECT partner, COUNT(*) AS total, SUM(NOT {FAILED}) AS ok, MAX(created_at) AS last_call,"
        f" MAX(CASE WHEN {FAILED} THEN created_at END) AS last_fail,"
        f" SUM({FAILED} AND direction = 'OUT' AND created_at >= NOW() - INTERVAL 1 DAY) AS fails_24h"
        " FROM integration_logs WHERE created_at >= NOW() - INTERVAL 7 DAY GROUP BY partner")}
    down = {r["partner"] for r in fetch_all(
        f"SELECT l.partner, {FAILED} AS failed FROM integration_logs l JOIN (SELECT partner, MAX(id) AS id"
        " FROM integration_logs WHERE direction = 'OUT' GROUP BY partner) last ON last.id = l.id") if r["failed"]}
    health = []
    for key, (name, group) in PARTNERS.items():
        r = rows.get(key) or {"total": 0, "ok": 0, "last_call": None, "last_fail": None, "fails_24h": 0}
        pct = round(100 * int(r["ok"] or 0) / r["total"]) if r["total"] else None
        tone = None if pct is None else "green" if pct >= 90 else "amber" if pct >= 60 else "red"
        health.append({**r, "key": key, "name": name, "group": group, "pct": pct, "tone": tone,
                       "ok": int(r["ok"] or 0), "fails_24h": int(r["fails_24h"] or 0), "down": key in down})
    return health


def _actions(materials, health):
    """Everything blocked right now, worst first: the 'Perlu tindakan' list."""
    acts = []
    for o in fetch_all(
            "SELECT order_id, requested_date, status, DATEDIFF(CURDATE(), requested_date) AS days FROM production_requests"
            " WHERE status <> 'SHIPPED' AND requested_date < CURDATE() ORDER BY requested_date"):
        acts.append(("red", f"{o['order_id']} terlambat dikirim", f"Diminta {o['requested_date']} · status {o['status']}",
                     f"{o['days']} hari", url_for("web.dashboard") + "#pesanan"))
    for o in fetch_all("SELECT order_id FROM production_requests WHERE status = 'MATERIAL_SHORTAGE' ORDER BY id"):
        acts.append(("red", f"{o['order_id']} kekurangan bahan", "Produksi tertahan sampai bahan masuk",
                     "", url_for("web.dashboard") + "#pesanan"))
    for po in fetch_all(
            "SELECT po_no, status, bill_status FROM purchase_orders"
            " WHERE status = 'BUDGET_REJECTED' OR bill_status = 'VENDOR_BILL_REJECTED' ORDER BY id DESC"):
        what = "anggaran ditolak Keuangan" if po["status"] == "BUDGET_REJECTED" else "tagihan supplier ditolak Keuangan"
        acts.append(("red", f"{po['po_no']}: {what}", "Perlu direvisi atau dibatalkan", "",
                     url_for("web.purchase_order", po_no=po["po_no"])))
    for c in fetch_all(
            "SELECT complaint_id, order_id, priority, DATEDIFF(CURDATE(), DATE(created_at)) AS days"
            " FROM quality_complaints WHERE status <> 'RESOLVED' ORDER BY created_at"):
        acts.append(("red" if c["priority"] == "HIGH" else "amber", f"Komplain {c['complaint_id']} belum selesai",
                     f"Prioritas {c['priority']} · pesanan {c['order_id']}", f"{c['days']} hari",
                     url_for("web.complaint_detail", complaint_id=c["complaint_id"])))
    for x in materials:
        if x["below_min"]:
            detail = f"{x['id']} · tersedia {x['available']:g} dari minimum {x['min_stock']:g} {x['unit']}"
            if x["restock_pr"]:
                acts.append(("amber", f"{x['name']} di bawah minimum", f"{detail} · restock {x['restock_pr']} berjalan",
                             "", url_for("web.purchase_request", pr_no=x["restock_pr"])))
            else:
                acts.append(("amber", f"{x['name']} di bawah minimum", f"{detail} · belum ada PR restock",
                             "", url_for("web.dashboard") + "#stok"))
    for h in health:
        if h["down"]:
            acts.append(("amber", f"{h['name']} tidak merespons",
                         f"{h['fails_24h']} panggilan gagal dalam 24 jam terakhir", str(h["last_fail"] or "")[11:16],
                         url_for("web.integration_logs")))
    acts.sort(key=lambda a: a[0] != "red")  # stable: red first, each group keeps its order
    return [dict(zip(("tone", "title", "detail", "age", "href"), a)) for a in acts]



# ---------- Produksi & pengiriman ----------

@bp.post("/orders/<order_id>/produced")
@roles("WAREHOUSE")
def finish_production(order_id):
    result = _run(production.finish_production, order_id, _actor())
    if result:
        amount, sent, crm = result
        flash(f"Produksi {order_id} selesai: bahan keluar dari stok, produk jadi bertambah.", "success")
        _flash_partner(f"Biaya produksi Rp {amount:,.0f} ke Keuangan".replace(",", "."), *sent)
        _flash_partner("Status PRODUCED ke CRM", *crm)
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
    result = _run(production.ship_order, order_id, None, _actor())
    if result:
        shipment_no, (sent, message) = result
        flash(f"{order_id} dikirim ({shipment_no}).", "success")
        _flash_partner("Callback ke CRM", sent, message)
    return redirect(url_for("web.dashboard"))


@bp.post("/orders/<order_id>/notify-crm")
@roles("WAREHOUSE")
def notify_crm(order_id):
    result = _run(production.notify_crm, order_id)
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


@bp.post("/materials/<material_id>/restock")
@roles("PROCUREMENT")
def create_restock_pr(material_id):
    pr_no = _run(procurement.create_restock_pr, material_id)
    return redirect(url_for("web.purchase_request", pr_no=pr_no) if pr_no else request.referrer or url_for("web.dashboard"))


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
        # bahan PO tanpa isian ikut terkirim 0, supaya penerimaan sebagian tertolak eksplisit, bukan lolos sebagai lengkap
        quantities = {k.removeprefix("qty_"): int(v or 0) for k, v in request.form.items() if k.startswith("qty_")}
    except ValueError:
        flash("Tanggal atau jumlah tidak valid (jumlah harus bilangan bulat)", "warning")
        return redirect(url_for("web.purchase_order", po_no=po_no))
    result = _run(procurement.receive_goods, po_no, quantities, received_at, _actor())
    if result:
        gr_no, ready_orders, (sent, message) = result
        flash(f"{gr_no} dicatat, stok bertambah.", "success")
        if ready_orders:
            flash(f"Bahan siap untuk pesanan {', '.join(ready_orders)} (MATERIAL_READY).", "success")
            for ready in ready_orders:  # setelah transaksi GR di-commit
                _flash_partner(f"Status {ready} ke CRM", *production.notify_crm(ready))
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
        if body.get("status") == "PENDING":
            flash(f"Tagihan menunggu approval Keuangan (approval_id={body.get('approval_id')}). Utang belum tercatat sampai disetujui.", "warning")
        else:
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
@roles("WAREHOUSE", "MANAGER")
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
@roles("WAREHOUSE", "MANAGER")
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
@roles("WAREHOUSE", "MANAGER")
def send_manpower_request(request_id):
    result = _run(workforce.send_manpower_request, request_id)
    if result:
        _flash_partner("Permintaan tenaga kerja ke HRM", *result)
    return redirect(url_for("web.workforce_page"))


@bp.post("/workforce/manpower/" "\x3cint:request_id\x3e/sync")
@roles("WAREHOUSE", "MANAGER")
def sync_manpower_request(request_id):
    result = _run(workforce.sync_manpower_request, request_id)
    if result:
        _flash_partner("Sinkron status manpower dari HRM", *result)
    return redirect(url_for("web.workforce_page"))


# ---------- Komplain kualitas (dari CRM) ----------

@bp.get("/complaints")
def complaint_list():
    rows = fetch_all("SELECT q.complaint_id, q.order_id, q.lot_no, q.priority, q.status, q.decision,"
                     " q.crm_notified, q.debit_note_no, q.created_at FROM quality_complaints q ORDER BY q.id DESC")
    return render_template("complaints.html", complaints=rows)


@bp.get("/complaints/<complaint_id>")
def complaint_detail(complaint_id):
    try:
        c = complaints.get(complaint_id)
    except LookupError:
        abort(404)
    return render_template("complaint.html", c=c, trace=complaints.trace(c["order_id"]),
                           suppliers=fetch_all("SELECT id, name FROM suppliers ORDER BY id"),
                           statuses=complaints.STATUSES, decisions=complaints.DECISIONS)


@bp.post("/complaints/<complaint_id>/status")
@roles("WAREHOUSE", "MANAGER")
def update_complaint(complaint_id):
    f = request.form
    result = _run(complaints.update, complaint_id, f.get("status"), f.get("decision"), f.get("note"),
                  f.get("supplier_id"))
    if result:
        _flash_partner(f"Komplain {complaint_id} ke CRM", *result)
    return redirect(url_for("web.complaint_detail", complaint_id=complaint_id))


@bp.post("/complaints/<complaint_id>/notify-crm")
@roles("WAREHOUSE", "MANAGER")
def notify_crm_complaint(complaint_id):
    result = _run(complaints.notify_crm, complaint_id)
    if result:
        _flash_partner(f"Komplain {complaint_id} ke CRM", *result)
    return redirect(url_for("web.complaint_detail", complaint_id=complaint_id))


@bp.post("/complaints/<complaint_id>/debit-note")
@roles("PROCUREMENT", "MANAGER")
def request_debit_note(complaint_id):
    result = _run(complaints.request_debit_note, complaint_id)
    if result:
        _flash_partner("Debit note ke Keuangan", *result)
    return redirect(url_for("web.complaint_detail", complaint_id=complaint_id))


# ---------- Master data ----------

@bp.get("/master-data")
def master_data_page():
    return render_template(
        "master_data.html", categories=master_data.CATEGORIES,
        suppliers=fetch_all("SELECT * FROM suppliers ORDER BY id"),
        materials=fetch_all(
            "SELECT m.*, m.min_stock > m.stock - m.allocated_stock AS below_min, p.price_minor, p.supplier_id,"
            f" p.effective_date, {procurement.OPEN_RESTOCK_PR} AS restock_pr FROM raw_materials m"
            " LEFT JOIN material_prices p ON p.id = (SELECT x.id FROM material_prices x WHERE x.material_id = m.id"
            "  ORDER BY x.effective_date DESC, x.id DESC LIMIT 1) ORDER BY m.id"),
        products=fetch_all(
            "SELECT p.*, (SELECT GROUP_CONCAT(CONCAT(b.material_id, ' × ', 0 + b.qty_per_unit)"
            "  ORDER BY b.material_id SEPARATOR ', ') FROM bill_of_materials b WHERE b.product_id = p.id) AS bom"
            " FROM products p ORDER BY p.id"))


@bp.post("/master-data/<kind>")
@roles("PROCUREMENT")
def add_master_data(kind):
    action = {"supplier": master_data.add_supplier, "material": master_data.add_material,
              "product": master_data.add_product, "price": master_data.add_price}.get(kind)
    if not action:
        abort(404)
    if _run(action, request.form):
        flash("Master data tersimpan.", "success")
    return redirect(url_for("web.master_data_page"))


@bp.post("/master-data/<table>/<row_id>/<column>")
@roles("PROCUREMENT")
def update_master_data(table, row_id, column):
    if _run(master_data.update, table, row_id, column, request.form.get("value")):
        flash(f"{row_id} diperbarui.", "success")
    return redirect(url_for("web.master_data_page"))


# ---------- Mutasi stok ----------

@bp.get("/stock-movements")
def stock_movements():
    rows = fetch_all("SELECT s.*, COALESCE(m.name, p.name) AS name FROM stock_movements s"
                     " LEFT JOIN raw_materials m ON s.item_type = 'MATERIAL' AND m.id = s.item_id"
                     " LEFT JOIN products p ON s.item_type = 'PRODUCT' AND p.id = s.item_id"
                     " ORDER BY s.id DESC LIMIT 200")
    return render_template("stock_movements.html", movements=rows)


# ---------- Log integrasi ----------

@bp.get("/integration-logs")
def integration_logs():
    logs = fetch_all("SELECT * FROM integration_logs ORDER BY id DESC LIMIT 100")
    return render_template("integration_logs.html", logs=logs)
