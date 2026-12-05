"""Lembur & permintaan tenaga kerja (integrasi HRM Kel. 12).

- Lembur dicatat di SCM; HRM yang MENARIK rekapnya per bulan (GET /v1/operasional/lembur, lihat routes/scm_api.py)
  lalu memakainya untuk payroll.
- Permintaan tenaga kerja dikirim SCM ke HRM: POST /api/v1/external/manpower-requests.
"""
from backend.db import fetch_all, fetch_one, transaction
from backend.integrations import error_message, ok, send
from backend.procurement import FlowError


def add_overtime(employee_code, work_date, hours, note, order_id=None):
    employee_code = (employee_code or "").strip().upper()
    note = (note or "").strip()
    if not employee_code or len(employee_code) > 20:
        raise FlowError("Kode karyawan wajib diisi (mis. EMP-003)")
    if not 0 < hours <= 12:
        raise FlowError("Jam lembur harus lebih dari 0 dan paling banyak 12")
    if not note or len(note) > 255:
        raise FlowError("Catatan lembur wajib diisi (maks 255 karakter)")
    if order_id and not fetch_one("SELECT 1 FROM production_requests WHERE order_id = %s", (order_id,)):
        raise FlowError(f"Pesanan {order_id} tidak ada")
    with transaction() as cur:
        cur.execute("INSERT INTO overtime_logs (employee_id, work_date, hours, note, order_id)"
                    " VALUES (%s, %s, %s, %s, %s)", (employee_code, work_date, hours, note, order_id or None))
    return True


def overtime_recap(periode):
    """Rekap per karyawan untuk satu bulan (YYYY-MM), bentuk yang dibaca HRM. Tandai baris sudah ditarik."""
    items = fetch_all(
        "SELECT %s AS periode, employee_id AS kode_karyawan, SUM(hours) AS total_jam_lembur,"
        " GROUP_CONCAT(note ORDER BY work_date SEPARATOR '; ') AS catatan FROM overtime_logs"
        " WHERE DATE_FORMAT(work_date, '%%Y-%%m') = %s GROUP BY employee_id ORDER BY employee_id",
        (periode, periode))
    with transaction() as cur:
        cur.execute("UPDATE overtime_logs SET pulled_by_hrm_at = NOW() WHERE DATE_FORMAT(work_date, '%%Y-%%m') = %s",
                    (periode,))
    return items


def create_manpower_request(department_code, position_title, headcount, reason, order_id=None):
    """Simpan permintaan dulu (tidak hilang kalau HRM mati), lalu kirim. Kembalikan (id, (diterima?, pesan))."""
    position_title, reason = (position_title or "").strip(), (reason or "").strip()
    if department_code not in ("PRD", "SCM"):
        raise FlowError("Departemen harus PRD (produksi) atau SCM (gudang)")
    if not 2 <= len(position_title) <= 100:
        raise FlowError("Posisi wajib diisi (2-100 karakter)")
    if not 3 <= len(reason) <= 255:
        raise FlowError("Alasan wajib diisi (3-255 karakter)")
    if headcount < 1:
        raise FlowError("Jumlah orang minimal 1")
    if order_id and not fetch_one("SELECT 1 FROM production_requests WHERE order_id = %s", (order_id,)):
        raise FlowError(f"Pesanan {order_id} tidak ada")
    with transaction() as cur:
        cur.execute("INSERT INTO manpower_requests (order_id, department_code, position_title, headcount, reason)"
                    " VALUES (%s, %s, %s, %s, %s)", (order_id or None, department_code, position_title, headcount, reason))
        request_id = cur.lastrowid
    return request_id, send_manpower_request(request_id)


def send_manpower_request(request_id):
    req = fetch_one("SELECT * FROM manpower_requests WHERE id = %s", (request_id,))
    if not req:
        raise LookupError(f"Permintaan {request_id} tidak ditemukan")
    if req["hrm_request_code"]:
        return True, f"sudah diterima HRM ({req['hrm_request_code']})"
    reason = f"{req['reason']} (pesanan {req['order_id']})" if req["order_id"] else req["reason"]
    resp = send("HRM", "POST", "/api/v1/external/manpower-requests", {
        "requester_system": "SCM", "department_code": req["department_code"],
        "position_title": req["position_title"], "headcount": req["headcount"],
        "period": req["created_at"][:7], "reason": reason,
    }, idempotency_key=f"manpower-request:SCM-MR-{request_id:04d}")  # kode stabil milik SCM; HRM membalas respons lama kalau dikirim ulang
    if not ok(resp):
        return False, f"HRM belum menerima ({error_message(resp)}). Kirim ulang dari halaman ini."
    try:
        code = resp.json()["request_code"]
    except (ValueError, KeyError, TypeError):
        return False, "Respons HRM tidak berisi request_code"
    with transaction() as cur:
        cur.execute("UPDATE manpower_requests SET hrm_request_code = %s WHERE id = %s", (code, request_id))
    return True, f"tercatat di HRM sebagai {code}"


def sync_manpower_request(request_id):
    """GET /api/v1/external/manpower-requests ke HRM; cocokkan hrm_request_code, simpan status anggaran + hiring."""
    req = fetch_one("SELECT * FROM manpower_requests WHERE id = %s", (request_id,))
    if not req:
        raise LookupError(f"Permintaan {request_id} tidak ditemukan")
    code = req["hrm_request_code"]
    if not code:
        return False, "belum diterima HRM; kirim dulu"
    resp = send("HRM", "GET", "/api/v1/external/manpower-requests")
    if not ok(resp):
        return False, f"status HRM belum bisa dibaca ({error_message(resp)})"
    try:
        data = resp.json()
        items = data.get("items") or [] if isinstance(data, dict) else data
    except (ValueError, TypeError):
        return False, "Respons HRM tidak berisi items"
    row = next((i for i in items if isinstance(i, dict) and str(i.get("request_code")) == code), None)
    if row is None:
        return False, f"{code} tidak ditemukan di HRM"
    budget = str(row.get("finance_budget_status") or "")[:30] or None
    hiring = str(row.get("hiring_status") or "")[:30] or None
    with transaction() as cur:
        cur.execute("UPDATE manpower_requests SET hrm_finance_budget_status = %s, hrm_hiring_status = %s"
                    " WHERE id = %s", (budget, hiring, request_id))
    return True, f"status HRM {code}: anggaran {budget or '-'}, hiring {hiring or '-'}"
