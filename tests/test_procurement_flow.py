"""Alur demo Tabel 3.5 (100 filter oli) dari pesanan CRM sampai tagihan supplier lunas.

Butuh MySQL (XAMPP) jalan; memakai database terpisah `scm_panata_test` (data dev tidak tersentuh).
Keuangan & HRM dipalsukan dengan respons sesuai kontrak di repo masing-masing.
"""
import os
from datetime import date
import pathlib
import re

import pymysql
import pytest

from backend import complaints, procurement, production, workforce
from backend.app import create_app
from backend.oauth import seed_clients

ROOT = pathlib.Path(__file__).resolve().parent.parent
CRM = {"Authorization": "Bearer test-crm"}
FINANCE = {"Authorization": "Bearer test-finance"}
HRM = {"Authorization": "Bearer test-hrm"}


class FakeResp:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


def db_env() -> dict:
    """Kredensial MySQL untuk tes.

    DB_* adalah nama resmi aplikasi; MYSQL_* diterima karena image mysql/mariadb hanya
    mengisi nama itu. Tanpa alias, seluruh flow test di-skip padahal MySQL hidup.
    """
    return dict(host=os.getenv("DB_HOST") or os.getenv("MYSQL_HOST", "127.0.0.1"),
                port=int(os.getenv("DB_PORT") or os.getenv("MYSQL_PORT", "3306")),
                user=os.getenv("DB_USER") or os.getenv("MYSQL_USER", "root"),
                password=os.getenv("DB_PASSWORD") or os.getenv("MYSQL_PASSWORD", ""))


@pytest.fixture
def client(monkeypatch):
    conn_args = db_env()
    try:
        conn = pymysql.connect(**conn_args, client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS)
    except pymysql.err.OperationalError:
        pytest.skip("MySQL tidak jalan")
    # Aplikasi di bawah tes hanya membaca DB_*, jadi samakan nilainya dengan yang dipakai tes.
    monkeypatch.setenv("DB_HOST", conn_args["host"])
    monkeypatch.setenv("DB_PORT", str(conn_args["port"]))
    monkeypatch.setenv("DB_USER", conn_args["user"])
    monkeypatch.setenv("DB_PASSWORD", conn_args["password"])
    with conn.cursor() as cur:
        for name in ("schema.sql", "seed.sql"):
            cur.execute((ROOT / "database" / name).read_text(encoding="utf-8").replace("scm_panata", "scm_panata_test"))
            while cur.nextset():
                pass
    conn.commit()
    conn.close()
    monkeypatch.setenv("DB_NAME", "scm_panata_test")
    monkeypatch.setenv("SECRET_KEY", "test")
    client_secrets = {"crm_kel7": "test-crm-secret", "keuangan": "test-finance-secret",
                      "hrm_kel12": "rahasia-hrm-ke-scm"}
    monkeypatch.setenv("SCM_CLIENT_CRM_KEL7_SECRET", client_secrets["crm_kel7"])
    monkeypatch.setenv("SCM_CLIENT_KEUANGAN_SECRET", client_secrets["keuangan"])
    monkeypatch.setenv("SCM_CLIENT_HRM_KEL12_SECRET", client_secrets["hrm_kel12"])
    conn = pymysql.connect(**conn_args, database="scm_panata_test")
    with conn.cursor() as cur:
        seed_clients(cur)
    conn.commit()
    conn.close()
    client = create_app().test_client()

    def bearer(client_id):
        r = client.post("/oauth/token", json={"client_id": client_id,
                                              "client_secret": client_secrets[client_id],
                                              "grant_type": "client_credentials"})
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json['access_token']}"}

    globals().update(CRM=bearer("crm_kel7"), FINANCE=bearer("keuangan"), HRM=bearer("hrm_kel12"))
    login(client, "admin")
    return client


def login(client, username):
    return client.post("/login", data={"username": username, "password": "panata123"})


@pytest.fixture
def finance(monkeypatch):
    """Palsu Keuangan/HRM/CRM. finance['po'] / finance['crm'] mengatur respons PO dan callback SHIPPED."""
    state = {"calls": [], "po": FakeResp(201, {"status": "RECEIVED"}), "crm": FakeResp(200, {"status": "SHIPPED"}),
             "cost": FakeResp(201, {"status": "POSTED"}),
             "hrm": FakeResp(201, {"request_code": "MR-2026-002", "status": "OPEN"}),
             "complaint": FakeResp(200, {"status": "IN_PROGRESS"}),
             "debit": FakeResp(201, {"debit_note_no": "VDN-001", "status": "ISSUED", "amount_minor": 340000}),
             "budget": FakeResp(200, {"cost_center": "CC-200", "period": "2026-12", "remaining_minor": 250000000}),
             "budget_report": FakeResp(200, {"budgets": {"CC-200": 250000000, "WH-01": 3500000}}),
             "manpower_list": FakeResp(200, {"total": 1, "items": [{"request_code": "MR-2026-002",
                "finance_budget_status": "APPROVED", "hiring_status": "OPEN"}]})}

    def fake_send(partner, method, path, payload=None, idempotency_key=None):
        state["calls"].append((partner, path, payload, idempotency_key))
        if path.startswith("/api/v1/external/employees"):
            return FakeResp(200, {"items": [{"employee_code": "EMP-003", "full_name": "Operator Gudang"}]})
        if path.startswith("/v1/budgets/"):
            return state["budget"]
        if path.startswith("/v1/reports/budget"):
            return state["budget_report"]
        if method == "GET" and path == "/api/v1/external/manpower-requests":
            return state["manpower_list"]
        if path == "/v1/purchase-orders":
            return state["po"]
        if path == "/v1/goods-receipts":
            return FakeResp(201, {"status": "RECEIVED"})
        if path == "/v1/vendor-bills":
            subtotal = sum(i["qty"] * i["unit_price_minor"] for i in payload["items"])
            return FakeResp(201, {"status": "MATCHED", "payable_minor": subtotal + subtotal * 11 // 100})
        if path.startswith("/v1/crm/orders/"):
            return state["crm"]
        if path == "/v1/production-costs":
            return state["cost"]
        if path == "/api/v1/external/manpower-requests":
            return state["hrm"]
        if path.startswith("/v1/crm/complaints/"):
            return state["complaint"]
        if path == "/v1/vendor-debit-notes":
            return state["debit"]
        raise AssertionError(path)

    monkeypatch.setattr(procurement, "send", fake_send)
    monkeypatch.setattr(production, "send", fake_send)
    monkeypatch.setattr(workforce, "send", fake_send)
    monkeypatch.setattr(complaints, "send", fake_send)
    return state


def db(sql, args=()):
    conn = pymysql.connect(**db_env(), database="scm_panata_test",
                           cursorclass=pymysql.cursors.DictCursor)
    with conn.cursor() as cur:
        cur.execute(sql, args)
        row = cur.fetchone()
    conn.close()
    return row


def order(client, order_id="ORD-001", product="OIL-001", qty=100):
    # bentuk yang benar-benar dikirim CRM: daftar items, satu produk
    return client.post("/v1/scm/production-requests", headers=CRM, json={
        "order_id": order_id, "requested_date": "2026-12-10",
        "items": [{"product_id": product, "quantity": qty}]})


def test_alur_pengadaan_lengkap(client, finance):
    r = order(client)
    assert r.status_code == 201 and r.json["status"] == "MATERIAL_SHORTAGE"
    assert r.json["production_request_id"] == "ORD-001"  # CRM menyimpan ini untuk GET status
    assert order(client).status_code == 200  # kiriman ulang tidak membuat pesanan ganda
    repeat = order(client, qty=101)  # order_id sama, payload beda: kontrak §3.1 tetap respons lama
    assert repeat.status_code == 200 and repeat.json["items"] == [{"product_id": "OIL-001", "quantity": 100}]

    client.post("/orders/ORD-001/purchase-request")
    assert db("SELECT qty FROM purchase_request_details WHERE material_id = 'MAT-001'")["qty"] == 60

    # tanpa petugas pengadaan, PO tidak boleh dibuat (arahan dosen)
    r = client.post("/purchase-requests/PR-0001/purchase-orders", follow_redirects=True)
    assert "Pilih petugas pengadaan" in r.text
    assert "Operator Gudang" in client.get("/purchase-requests/PR-0001").text  # daftar dari HRM
    client.post("/purchase-requests/PR-0001/officer", data={"employee_code": "EMP-003"})
    client.post("/purchase-requests/PR-0001/purchase-orders")

    po = db("SELECT * FROM purchase_orders WHERE po_no = 'PO-0001'")
    assert po["status"] == "ORDERED" and po["supplier_id"] == "SUP-001" and po["assigned_officer_id"] == "EMP-003"
    _, path, payload, key = next(c for c in finance["calls"] if c[1] == "/v1/purchase-orders")
    assert key == "purchase-order:PO-0001" and payload["currency"] == "IDR"
    assert payload["items"] == [{"item_code": "MAT-001", "item_name": "Media filter selulosa", "qty": 60,
                                 "unit_price_minor": 12000}]
    assert any(c[0] == "FINANCE" and c[1].startswith("/v1/budgets/CC-200/remaining") and "period=" in c[1]
               for c in finance["calls"])  # sisa anggaran dibaca sebelum PO dikirim
    assert "sisa anggaran CC-200" in po["finance_note"] and "total PO 720000 minor" in po["finance_note"]
    home = client.get("/").text
    assert "Sisa anggaran Keuangan" in home and "250000000" in home  # GET /v1/reports/budget tampil di dashboard
    assert "Catat penerimaan" in client.get("/purchase-orders/PO-0001").text

    r = client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "61", "received_at": "2026-12-05"},
                    follow_redirects=True)
    assert "melebihi" in r.text  # Keuangan menolak GR > PO, jadi SCM menolak duluan
    client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "60", "received_at": "2026-12-05"})
    material = db("SELECT stock, allocated_stock FROM raw_materials WHERE id = 'MAT-001'")
    assert (material["stock"], material["allocated_stock"]) == (120, 100)  # Tabel 3.5 langkah 5
    assert db("SELECT status FROM production_requests WHERE order_id = 'ORD-001'")["status"] == "MATERIAL_READY"
    # status bahan siap ikut dikirim ke CRM
    assert ("CRM", "/v1/crm/orders/ORD-001/status", {"order_id": "ORD-001", "status": "MATERIAL_READY"},
            "sales-order-status:ORD-001:MATERIAL_READY") in finance["calls"]
    assert db("SELECT sent_to_finance FROM goods_receipts WHERE gr_no = 'GR-0001'")["sent_to_finance"] == 1

    client.post("/purchase-orders/PO-0001/vendor-bill", data={"supplier_invoice_no": "SI-001", "bill_date": "2026-12-06"})
    _, _, bill, key = finance["calls"][-1]
    assert key == "vendor-bill:SI-001" and bill["gr_code"] == "GR-0001" and bill["items"][0]["qty"] == 60
    assert db("SELECT bill_status, payable_minor FROM purchase_orders WHERE po_no = 'PO-0001'") == \
        {"bill_status": "MATCHED", "payable_minor": 799200}

    # callback Keuangan: hanya token Keuangan, PAID tidak bisa mundur
    assert client.post("/api/v1/external/vendor-bills/SI-001/status", headers=CRM,
                       json={"status": "PAID"}).status_code == 403
    for status in ("PAID", "UNPAID"):
        assert client.post("/api/v1/external/vendor-bills/SI-001/status", headers=FINANCE,
                           json={"bill_no": "SI-001", "status": status, "currency": "IDR"}).status_code == 200
    assert db("SELECT bill_status FROM purchase_orders WHERE po_no = 'PO-0001'")["bill_status"] == "PAID"
    for page in ("/", "/procurement", "/purchase-orders/PO-0001", "/purchase-requests/PR-0001", "/integration-logs"):
        assert client.get(page).status_code == 200, page
    assert client.post("/api/v1/external/vendor-bills/SI-999/status", headers=FINANCE,
                       json={"status": "PAID"}).status_code == 404


def test_anggaran_ditolak_dan_keuangan_mati(client, finance):
    order(client)
    client.post("/orders/ORD-001/purchase-request")
    client.post("/purchase-requests/PR-0001/officer", data={"employee_code": "emp-003"})

    finance["po"] = None  # Keuangan tidak bisa dihubungi
    finance["budget"] = FakeResp(404, {"error": {"code": "BUDGET_NOT_FOUND", "message": "Budget tidak ada"}})  # gagal budget-read tidak menghalangi PO
    client.post("/purchase-requests/PR-0001/purchase-orders")
    assert db("SELECT status FROM purchase_orders WHERE po_no = 'PO-0001'")["status"] == "PENDING_BUDGET"

    finance["po"] = FakeResp(422, {"error": {"code": "BUDGET_INSUFFICIENT", "message": "Sisa anggaran kurang"}})
    client.post("/purchase-orders/PO-0001/send")
    po = db("SELECT status, finance_note FROM purchase_orders WHERE po_no = 'PO-0001'")
    assert po["status"] == "BUDGET_REJECTED" and "BUDGET_INSUFFICIENT" in po["finance_note"]
    r = client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "60", "received_at": "2026-12-05"},
                    follow_redirects=True)
    assert "hanya bisa diterima untuk PO ORDERED" in r.text


def test_api_menolak_token_salah_dan_pesanan_multi_produk(client, finance):
    assert client.get("/v1/scm/products", headers={"Authorization": "Bearer salah"}).status_code == 401
    assert client.get("/v1/scm/products", headers={"X-API-Key": "test-crm"}).status_code == 401  # jalur lama dicabut
    bad = client.post("/v1/scm/production-requests", headers=CRM, json={
        "order_id": "ORD-8", "requested_date": "2026-12-10", "items": [{"product_id": "XXX-001", "quantity": 1}]})
    assert bad.status_code == 400 and bad.json["error"]["code"] == "PAYLOAD_INVALID"
    assert "XXX-001" in bad.json["error"]["message"]

    # OIL-001 dan FUEL-001 sama-sama memakai gasket (MAT-002) & rumah filter (MAT-003): kebutuhan dijumlah
    r = client.post("/v1/scm/production-requests", headers=CRM, json={
        "order_id": "ORD-9", "requested_date": "2026-12-10",
        "items": [{"product_id": "OIL-001", "quantity": 6, "unit_price": 85000},
                  {"product_id": "FUEL-001", "quantity": 5}, {"product_id": "OIL-001", "quantity": 4}]})
    assert r.status_code == 201 and r.json["status"] == "MATERIAL_READY" and "product_id" not in r.json
    assert {m["material_id"]: m["need"] for m in r.json["materials"]}["MAT-002"] == 15
    assert db("SELECT allocated_stock FROM raw_materials WHERE id = 'MAT-003'")["allocated_stock"] == 15

    client.post("/orders/ORD-9/produced")
    _, path, payload, _ = next(c for c in finance["calls"] if c[1] == "/v1/production-costs")
    assert payload["amount_minor"] ==         10 * (12000 + 3500 + 18000) + 5 * (14000 + 3500 + 18000)
    assert db("SELECT stock, allocated_stock FROM raw_materials WHERE id = 'MAT-002'") ==         {"stock": 135, "allocated_stock": 0}
    client.post("/orders/ORD-9/ship")
    assert db("SELECT shipped_qty FROM production_requests WHERE order_id = 'ORD-9'")["shipped_qty"] == 15
    assert db("SELECT finished_stock FROM products WHERE id = 'FUEL-001'")["finished_stock"] == 10
    got = client.get("/v1/scm/production-requests/ORD-9", headers=CRM).json
    assert got["status"] == "SHIPPED" and got["items"] == [
        {"product_id": "FUEL-001", "quantity": 5}, {"product_id": "OIL-001", "quantity": 10}]
    # compare visible text: each product sits in its own span so codes never break across lines
    assert "FUEL-001 × 5, OIL-001 × 10" in re.sub(r"<[^>]+>", "", client.get("/").text)


def test_produksi_kirim_dan_callback_shipped(client, finance):
    assert order(client, "ORD-7", "AIR-001", 10).json["status"] == "MATERIAL_READY"  # stok bahan cukup
    r = client.post("/orders/ORD-7/ship", follow_redirects=True)
    assert "hanya pesanan PRODUCED" in r.text  # belum diproduksi

    finance["cost"] = None  # Keuangan mati saat produksi selesai: biaya tetap tersimpan, bisa dikirim ulang
    client.post("/orders/ORD-7/produced")
    assert "Kirim ulang biaya ke Keuangan" in client.get("/").text
    assert ("/v1/crm/orders/ORD-7/status", {"order_id": "ORD-7", "status": "PRODUCED"}) in [(c[1], c[2]) for c in finance["calls"]]
    finance["cost"] = FakeResp(409, {"error": {"code": "PRODUCTION_COST_EXISTS", "message": "sudah ada"}})
    client.post("/orders/ORD-7/production-cost")  # 409 = Keuangan sudah punya, dianggap terkirim
    partner, path, payload, key = finance["calls"][-1]
    assert (path, key) == ("/v1/production-costs", "production-cost:ORD-7")
    assert payload == {"order_code": "ORD-7", "amount_minor": 10 * (15000 + 9000 + 4000),
                       "recorded_on": date.today().isoformat(), "currency": "IDR"}
    assert "Kirim ulang biaya ke Keuangan" not in client.get("/").text
    assert db("SELECT stock, allocated_stock FROM raw_materials WHERE id = 'MAT-004'") ==         {"stock": 190, "allocated_stock": 0}
    assert db("SELECT finished_stock FROM products WHERE id = 'AIR-001'")["finished_stock"] == 30
    assert "produksi hanya untuk MATERIAL_READY" in client.post("/orders/ORD-7/produced", follow_redirects=True).text
    assert db("SELECT status FROM production_requests WHERE order_id = 'ORD-7'")["status"] == "PRODUCED"

    finance["crm"] = None  # CRM mati: barang tetap terkirim, callback bisa diulang
    client.post("/orders/ORD-7/ship")
    o = db("SELECT status, shipped_qty, shipment_no, crm_notified FROM production_requests WHERE order_id = 'ORD-7'")
    assert o == {"status": "SHIPPED", "shipped_qty": 10, "shipment_no": "SHP-0001", "crm_notified": 0}
    assert db("SELECT finished_stock FROM products WHERE id = 'AIR-001'")["finished_stock"] == 20
    assert "Kirim status ke CRM" in client.get("/").text

    finance["crm"] = FakeResp(200, {"status": "SHIPPED"})
    client.post("/orders/ORD-7/notify-crm")
    partner, path, payload, _ = finance["calls"][-1]
    assert (partner, path) == ("CRM", "/v1/crm/orders/ORD-7/status")
    assert payload == {"order_id": "ORD-7", "status": "SHIPPED", "shipped_qty": 10,
                       "shipped_at": date.today().isoformat(), "shipment_no": "SHP-0001"}
    assert db("SELECT crm_notified FROM production_requests WHERE order_id = 'ORD-7'")["crm_notified"] == 1
    assert "Kirim status ke CRM" not in client.get("/").text
    assert client.get("/v1/scm/production-requests/ORD-7", headers=CRM).json["status"] == "SHIPPED"


def test_lembur_ditarik_hrm_dengan_token_oauth(client, finance):
    for emp, day, hours in (("EMP-003", "2026-12-01", "3"), ("emp-003", "2026-12-02", "2.5"), ("EMP-004", "2026-11-30", "4")):
        client.post("/workforce/overtime", data={"employee_code": emp, "work_date": day, "hours": hours,
                                                 "note": f"Lembur {day}"})
    r = client.post("/workforce/overtime", data={"employee_code": "EMP-003", "work_date": "2026-12-03",
                                                 "hours": "13", "note": "x"}, follow_redirects=True)
    assert "paling banyak 12" in r.text

    # HRM: minta token dulu (OAUTH_BEARER di repo HRM), lalu tarik rekap
    assert client.post("/oauth/token", json={"client_id": "hrm_kel12", "client_secret": "salah",
                                             "grant_type": "client_credentials"}).status_code == 401
    assert client.post("/oauth/token", json={"client_id": "hrm_kel12",
                                             "client_secret": "rahasia-hrm-ke-scm"}).status_code == 400  # grant_type wajib
    assert client.post("/oauth/token", json={"client_id": "hrm_kel12", "client_secret": "rahasia-hrm-ke-scm",
                                             "grant_type": "password"}).status_code == 400
    token = client.post("/oauth/token", json={"client_id": "hrm_kel12",
                                              "client_secret": "rahasia-hrm-ke-scm",
                                              "grant_type": "client_credentials"}).json["access_token"]
    r = client.get("/v1/operasional/lembur?periode=2026-12", headers={"Authorization": f"Bearer {token}"})
    assert r.json == {"periode": "2026-12", "items": [
        {"periode": "2026-12", "kode_karyawan": "EMP-003", "total_jam_lembur": 5.5,
         "catatan": "Lembur 2026-12-01; Lembur 2026-12-02"}]}
    assert db("SELECT COUNT(*) AS n FROM overtime_logs WHERE pulled_by_hrm_at IS NOT NULL")["n"] == 2
    assert client.get("/v1/operasional/lembur?periode=2026-13", headers=HRM).status_code == 400
    assert client.get("/v1/operasional/lembur?periode=2026-12", headers=CRM).status_code == 403
    assert client.get("/health").json["status"] == "ok"


def test_permintaan_tenaga_kerja_ke_hrm(client, finance):
    order(client)
    form = {"department_code": "PRD", "position_title": "Operator Produksi Filter", "headcount": "3",
            "reason": "Pesanan besar", "order_id": "ORD-001"}
    finance["hrm"] = None  # HRM mati: permintaan tetap tersimpan
    client.post("/workforce/manpower", data=form)
    assert db("SELECT hrm_request_code FROM manpower_requests")["hrm_request_code"] is None
    assert "Kirim ulang" in client.get("/workforce").text

    finance["hrm"] = FakeResp(201, {"request_code": "MR-2026-002", "status": "OPEN"})
    client.post("/workforce/manpower/1/send")
    partner, path, payload, key = finance["calls"][-1]
    assert (partner, key) == ("HRM", "manpower-request:SCM-MR-0001")
    assert payload["requester_system"] == "SCM" and payload["headcount"] == 3 and payload["department_code"] == "PRD"
    assert payload["reason"] == "Pesanan besar (pesanan ORD-001)" and len(payload["period"]) == 7
    assert db("SELECT hrm_request_code FROM manpower_requests")["hrm_request_code"] == "MR-2026-002"
    client.post("/workforce/manpower/1/sync")  # status anggaran + hiring ditarik dari HRM
    row = db("SELECT hrm_finance_budget_status, hrm_hiring_status FROM manpower_requests")
    assert (row["hrm_finance_budget_status"], row["hrm_hiring_status"]) == ("APPROVED", "OPEN")
    assert "APPROVED" in client.get("/workforce").text


def test_login_dan_hak_akses(client, finance):
    anon = client.application.test_client()
    r = anon.get("/procurement")
    assert r.status_code == 302 and "/login?next=/procurement" in r.headers["Location"]
    assert "salah" in anon.post("/login", data={"username": "admin", "password": "x"}).text
    r = anon.post("/login?next=//evil.example", data={"username": "gudang", "password": "panata123"})
    assert r.headers["Location"] == "/"  # next ke situs lain diabaikan

    order(client)  # gudang tidak boleh membuat PR, pengadaan boleh
    assert "Buat PR" not in anon.get("/").text and "Buat PR" in client.get("/").text  # tombol disembunyikan
    r = anon.post("/orders/ORD-001/purchase-request", follow_redirects=True)
    assert "tidak boleh" in r.text and db("SELECT COUNT(*) AS n FROM purchase_requests")["n"] == 0
    login(anon, "pengadaan")
    anon.post("/orders/ORD-001/purchase-request")
    assert db("SELECT COUNT(*) AS n FROM purchase_requests")["n"] == 1
    anon.post("/logout")
    assert anon.get("/").status_code == 302


def test_manajer_lembur_dan_komplain(client, finance):
    manajer = client.application.test_client()
    assert 'value="manajer"' in manajer.get("/login").text  # dropdown akun
    login(manajer, "manajer")
    assert "Catat lembur" in manajer.get("/workforce").text
    manajer.post("/workforce/overtime", data={"employee_code": "EMP-004", "work_date": "2026-12-01",
                                             "hours": "2", "note": "Lembur demo"})
    assert db("SELECT COUNT(*) AS n FROM overtime_logs")["n"] == 1
    order(client)  # selain Lembur & SDM, manajer hanya memantau
    r = manajer.post("/orders/ORD-001/purchase-request", follow_redirects=True)
    assert "tidak boleh" in r.text and db("SELECT COUNT(*) AS n FROM purchase_requests")["n"] == 0

    # komplain: manajer punya hak yang sama dengan admin
    assert client.post("/v1/scm/quality-complaints", headers=CRM, json={
        "complaint_id": "CMP-M1", "order_id": "ORD-001", "lot_no": "LOT-1",
        "description": "Seal bocor", "priority": "HIGH"}).status_code == 201
    manajer.post("/complaints/CMP-M1/status", data={"status": "INVESTIGATING"})
    assert db("SELECT status FROM quality_complaints WHERE complaint_id = 'CMP-M1'")["status"] == "INVESTIGATING"


def test_komplain_telusur_lot_dan_debit_note(client, finance):
    order(client, "ORD-5", "AIR-001", 10)
    client.post("/orders/ORD-5/produced")
    complaint = {"complaint_id": "CMP-001", "order_id": "ORD-5", "lot_no": "LOT-" + "X" * 46,
                 "description": "Seal bocor", "priority": "HIGH"}
    assert client.post("/v1/scm/quality-complaints", headers=CRM, json=complaint).status_code == 201
    assert client.post("/v1/scm/quality-complaints", headers=CRM, json=complaint).status_code == 200  # identik
    repeat = client.post("/v1/scm/quality-complaints", headers=CRM,
                         json={**complaint, "description": "Beda isi"})
    assert repeat.status_code == 200 and repeat.json["description"] == "Seal bocor"  # kiriman ulang dibalas respons lama
    assert "MAT-006" in client.get("/complaints/CMP-001").text  # bahan yang dipakai pesanan ini

    r = client.post("/complaints/CMP-001/status", data={"status": "RESOLVED"}, follow_redirects=True)
    assert "Pilih keputusan" in r.text
    finance["complaint"] = None  # CRM mati: keputusan tetap tersimpan, bisa dikirim ulang
    client.post("/complaints/CMP-001/status", data={"status": "RESOLVED", "decision": "PENGGANTIAN",
                                                   "supplier_id": "SUP-002", "note": "Seal cacat"})
    assert "Kirim ulang status ke CRM" in client.get("/complaints/CMP-001").text
    finance["complaint"] = FakeResp(200, {"status": "RESOLVED"})
    client.post("/complaints/CMP-001/notify-crm")
    partner, path, payload, _ = finance["calls"][-1]
    assert (partner, path) == ("CRM", "/v1/crm/complaints/CMP-001/status")
    assert payload == {"status": "RESOLVED", "note": "Seal cacat", "decision": "PENGGANTIAN"}
    got = client.get("/v1/scm/quality-complaints/CMP-001", headers=CRM).json
    assert (got["status"], got["decision"], got["note"]) == ("RESOLVED", "PENGGANTIAN", "Seal cacat")
    r = client.post("/complaints/CMP-001/status", data={"status": "INVESTIGATING"}, follow_redirects=True)
    assert "sudah RESOLVED" in r.text

    finance["debit"] = FakeResp(422, {"error": {"code": "COMPLAINT_NOT_APPROVED", "message": "belum disetujui"}})
    r = client.post("/complaints/CMP-001/debit-note", follow_redirects=True)
    assert "menunggu credit note dari CRM" in r.text
    # Keuangan menerbitkan lewat jalur lain lalu memanggil balik SCM
    cb = {"lot_no": complaint["lot_no"], "supplier_code": "SUP-002", "amount_minor": 340000, "currency": "IDR"}
    assert client.post("/api/v1/external/vendor-debit-notes/VDN-001", headers=CRM, json=cb).status_code == 403
    assert client.post("/api/v1/external/vendor-debit-notes/VDN-001", headers=FINANCE, json=cb).status_code == 200
    assert db("SELECT debit_note_no, debit_amount_minor FROM quality_complaints") ==         {"debit_note_no": "VDN-001", "debit_amount_minor": 340000}
    _, path, payload, key = finance["calls"][-1]
    assert key == "vendor-debit-note:CMP-001" and payload["supplier_code"] == "SUP-002"
    assert payload["issued_on"] == date.today().isoformat()


def test_master_data_dan_pencatat_mutasi_stok(client, finance):
    assert client.post("/master-data/supplier", data={"id": "sup-004", "name": "PT Baru"}).status_code == 302
    r = client.post("/master-data/supplier", data={"id": "SUP-004", "name": "Ganda"}, follow_redirects=True)
    assert "sudah ada" in r.text
    client.post("/master-data/price", data={"material_id": "MAT-001", "supplier_id": "SUP-004", "price_minor": "11000"})
    client.post("/master-data/products/OIL-001/price", data={"value": "90000"})
    assert client.get("/v1/scm/products/OIL-001", headers=CRM).json["price"] == 90000
    r = client.post("/master-data/products/OIL-001/finished_stock", data={"value": "999"}, follow_redirects=True)
    assert "tidak bisa diubah" in r.text  # stok hanya lewat mutasi

    # supplier nonaktif tidak dipakai di PO; harga aktif terbaru yang dipakai
    client.post("/master-data/suppliers/SUP-004/is_active", data={"value": "0"})
    order(client)
    client.post("/orders/ORD-001/purchase-request")
    client.post("/purchase-requests/PR-0001/officer", data={"employee_code": "EMP-003"})
    client.post("/purchase-requests/PR-0001/purchase-orders")
    assert db("SELECT supplier_id FROM purchase_orders")["supplier_id"] == "SUP-001"

    gudang = client.application.test_client()
    login(gudang, "gudang")
    assert "Tambah supplier" not in gudang.get("/master-data").text
    gudang.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "60", "received_at": "2026-12-05"})
    assert db("SELECT employee_id FROM stock_movements WHERE ref_type = 'GOODS_RECEIPT'")["employee_id"] == "EMP-004"
    assert "EMP-004" in client.get("/stock-movements").text


def test_penerimaan_sebagian_ditolak_selama_po_belum_lengkap(client, finance):
    order(client)
    client.post("/orders/ORD-001/purchase-request")
    client.post("/purchase-requests/PR-0001/officer", data={"employee_code": "EMP-003"})
    client.post("/purchase-requests/PR-0001/purchase-orders")

    r = client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "59", "received_at": "2026-12-05"},
                    follow_redirects=True)
    assert "Penerimaan sebagian tidak diizinkan" in r.text
    assert db("SELECT status FROM purchase_orders WHERE po_no = 'PO-0001'")["status"] == "ORDERED"
    assert db("SELECT COUNT(*) AS n FROM goods_receipts")["n"] == 0



def test_pr_restock_tanpa_pesanan(client, finance):
    conn = pymysql.connect(**db_env(), database="scm_panata_test", autocommit=True)
    with conn.cursor() as cur:  # gasket terpakai di luar pesanan: tersedia 10, minimum 30
        cur.execute("UPDATE raw_materials SET stock = 10 WHERE id = 'MAT-002'")
    conn.close()
    assert "belum ada PR restock" in client.get("/").text

    gudang = client.application.test_client()
    login(gudang, "gudang")
    assert "Buat PR restock" not in gudang.get("/").text
    gudang.post("/materials/MAT-002/restock")
    assert db("SELECT COUNT(*) AS n FROM purchase_requests")["n"] == 0  # hanya pengadaan

    r = client.post("/materials/MAT-003/restock", follow_redirects=True)
    assert "tidak di bawah minimum" in r.text  # stok cukup: tidak ada PR

    client.post("/materials/MAT-002/restock")
    pr = db("SELECT pr_no, production_request_id, reason FROM purchase_requests")
    assert pr["pr_no"] == "PR-0001" and pr["production_request_id"] is None and "Restock MAT-002" in pr["reason"]
    assert db("SELECT material_id, qty FROM purchase_request_details") == {"material_id": "MAT-002", "qty": 20}
    client.post("/materials/MAT-002/restock")  # klik dua kali: tetap satu PR berjalan
    assert db("SELECT COUNT(*) AS n FROM purchase_requests")["n"] == 1
    assert "restock PR-0001 berjalan" in client.get("/").text

    # sisanya alur PR biasa: petugas -> PO ke Keuangan -> penerimaan menaikkan stok
    client.post("/purchase-requests/PR-0001/officer", data={"employee_code": "EMP-003"})
    client.post("/purchase-requests/PR-0001/purchase-orders")
    assert db("SELECT status FROM purchase_orders WHERE po_no = 'PO-0001'")["status"] == "ORDERED"
    client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-002": "20", "received_at": "2026-12-12"})
    assert db("SELECT stock FROM raw_materials WHERE id = 'MAT-002'")["stock"] == 30
    for page in ("/", "/procurement", "/master-data", "/purchase-requests/PR-0001"):
        assert client.get(page).status_code == 200, page
    assert "Buat PR restock" not in client.get("/").text  # kembali ke minimum: tidak ada lagi


def test_api_partner_mendorong_event_ke_browser(client, finance):
    from backend import events
    stream = events.stream(heartbeat=0.01)
    assert next(stream).startswith("retry:")  # berlangganan
    client.get("/v1/scm/products", headers=CRM)  # baca saja: tidak ada event
    assert next(stream) == ": ping\n\n"
    client.post("/v1/scm/production-requests", headers=CRM, json={
        "order_id": "ORD-SSE", "requested_date": "2026-12-10", "items": [{"product_id": "OIL-001", "quantity": 1}]})
    assert '"path": "/v1/scm/production-requests"' in next(stream)
    stream.close()
    assert not events._subscribers  # tab ditutup -> berhenti berlangganan
    r = client.get("/events")
    assert r.mimetype == "text/event-stream"
    r.close()
