"""Alur demo Tabel 3.5 (100 filter oli) dari pesanan CRM sampai tagihan supplier lunas.

Butuh MySQL (XAMPP) jalan; memakai database terpisah `scm_panata_test` (data dev tidak tersentuh).
Keuangan & HRM dipalsukan dengan respons sesuai kontrak di repo masing-masing.
"""
import os
from datetime import date
import pathlib

import pymysql
import pytest

from backend import procurement, production
from backend.app import create_app

ROOT = pathlib.Path(__file__).resolve().parent.parent
CRM = {"Authorization": "Bearer test-crm"}
FINANCE = {"Authorization": "Bearer test-finance"}


class FakeResp:
    def __init__(self, status_code, body):
        self.status_code, self._body = status_code, body

    def json(self):
        return self._body


@pytest.fixture
def client(monkeypatch):
    conn_args = dict(host=os.getenv("DB_HOST", "127.0.0.1"), port=int(os.getenv("DB_PORT", "3306")),
                     user=os.getenv("DB_USER", "root"), password=os.getenv("DB_PASSWORD", ""))
    try:
        conn = pymysql.connect(**conn_args, client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS)
    except pymysql.err.OperationalError:
        pytest.skip("MySQL tidak jalan")
    with conn.cursor() as cur:
        for name in ("schema.sql", "seed.sql"):
            cur.execute((ROOT / "database" / name).read_text(encoding="utf-8").replace("scm_panata", "scm_panata_test"))
            while cur.nextset():
                pass
    conn.commit()
    conn.close()
    monkeypatch.setenv("DB_NAME", "scm_panata_test")
    monkeypatch.setenv("SECRET_KEY", "test")
    monkeypatch.setenv("API_TOKENS", "CRM:test-crm,FINANCE:test-finance")
    return create_app().test_client()


@pytest.fixture
def finance(monkeypatch):
    """Palsu Keuangan/HRM/CRM. finance['po'] / finance['crm'] mengatur respons PO dan callback SHIPPED."""
    state = {"calls": [], "po": FakeResp(201, {"status": "RECEIVED"}), "crm": FakeResp(200, {"status": "SHIPPED"})}

    def fake_send(partner, method, path, payload=None, idempotency_key=None):
        state["calls"].append((partner, path, payload, idempotency_key))
        if path.startswith("/api/v1/external/employees"):
            return FakeResp(200, {"items": [{"employee_code": "EMP-003", "full_name": "Operator Gudang"}]})
        if path == "/v1/purchase-orders":
            return state["po"]
        if path == "/v1/goods-receipts":
            return FakeResp(201, {"status": "RECEIVED"})
        if path == "/v1/vendor-bills":
            subtotal = sum(i["qty"] * i["unit_price_minor"] for i in payload["items"])
            return FakeResp(201, {"status": "MATCHED", "payable_minor": subtotal + subtotal * 11 // 100})
        if path.startswith("/v1/crm/orders/"):
            return state["crm"]
        raise AssertionError(path)

    monkeypatch.setattr(procurement, "send", fake_send)
    monkeypatch.setattr(production, "send", fake_send)
    return state


def db(sql, args=()):
    conn = pymysql.connect(host=os.getenv("DB_HOST", "127.0.0.1"), user=os.getenv("DB_USER", "root"),
                           password=os.getenv("DB_PASSWORD", ""), database="scm_panata_test",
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
    assert payload["items"] == [{"item_code": "MAT-001", "qty": 60, "unit_price_minor": 12000}]
    assert "Catat penerimaan" in client.get("/purchase-orders/PO-0001").text

    r = client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "61", "received_at": "2026-12-05"},
                    follow_redirects=True)
    assert "melebihi" in r.text  # Keuangan menolak GR > PO, jadi SCM menolak duluan
    client.post("/purchase-orders/PO-0001/receive", data={"qty_MAT-001": "60", "received_at": "2026-12-05"})
    material = db("SELECT stock, allocated_stock FROM raw_materials WHERE id = 'MAT-001'")
    assert (material["stock"], material["allocated_stock"]) == (120, 100)  # Tabel 3.5 langkah 5
    assert db("SELECT status FROM production_requests WHERE order_id = 'ORD-001'")["status"] == "MATERIAL_READY"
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
    assert client.get("/v1/scm/products", headers={"X-API-Key": "test-crm"}).status_code == 200
    r = client.post("/v1/scm/production-requests", headers=CRM, json={
        "order_id": "ORD-9", "requested_date": "2026-12-10",
        "items": [{"product_id": "OIL-001", "quantity": 1}, {"product_id": "AIR-001", "quantity": 1}]})
    assert r.status_code == 422 and r.json["error"]["code"] == "MULTI_PRODUCT_NOT_SUPPORTED"


def test_produksi_kirim_dan_callback_shipped(client, finance):
    assert order(client, "ORD-7", "AIR-001", 10).json["status"] == "MATERIAL_READY"  # stok bahan cukup
    r = client.post("/orders/ORD-7/ship", follow_redirects=True)
    assert "hanya pesanan PRODUCED" in r.text  # belum diproduksi

    client.post("/orders/ORD-7/produced")
    assert db("SELECT stock, allocated_stock FROM raw_materials WHERE id = 'MAT-004'") ==         {"stock": 190, "allocated_stock": 0}
    assert db("SELECT finished_stock FROM products WHERE id = 'AIR-001'")["finished_stock"] == 30
    assert "produksi hanya untuk MATERIAL_READY" in client.post("/orders/ORD-7/produced", follow_redirects=True).text
    assert db("SELECT status FROM production_requests WHERE order_id = 'ORD-7'")["status"] == "PRODUCED"

    finance["crm"] = None  # CRM mati: barang tetap terkirim, callback bisa diulang
    client.post("/orders/ORD-7/ship")
    o = db("SELECT status, shipped_qty, shipment_no, crm_notified FROM production_requests WHERE order_id = 'ORD-7'")
    assert o == {"status": "SHIPPED", "shipped_qty": 10, "shipment_no": "SHP-0001", "crm_notified": 0}
    assert db("SELECT finished_stock FROM products WHERE id = 'AIR-001'")["finished_stock"] == 20
    assert "Kirim ulang ke CRM" in client.get("/").text

    finance["crm"] = FakeResp(200, {"status": "SHIPPED"})
    client.post("/orders/ORD-7/notify-crm")
    partner, path, payload, _ = finance["calls"][-1]
    assert (partner, path) == ("CRM", "/v1/crm/orders/ORD-7/status")
    assert payload == {"order_id": "ORD-7", "status": "SHIPPED", "shipped_qty": 10,
                       "shipped_at": date.today().isoformat(), "shipment_no": "SHP-0001"}
    assert db("SELECT crm_notified FROM production_requests WHERE order_id = 'ORD-7'")["crm_notified"] == 1
    assert "Kirim ulang ke CRM" not in client.get("/").text
    assert client.get("/v1/scm/production-requests/ORD-7", headers=CRM).json["status"] == "SHIPPED"
