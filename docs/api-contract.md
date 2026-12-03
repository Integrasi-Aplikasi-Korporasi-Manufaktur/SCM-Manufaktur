# Kontrak API SCM — Kelompok 8

Disesuaikan dengan kode yang **sudah ada** di org GitHub `Integrasi-Aplikasi-Korporasi-Manufaktur`
(dicek 2 Des 2026): `proposal-divisi/API-CONTRACT.md` (kanonik), `CRM-Manufaktur/app/services/scm_client.py`,
`HRM-Manufaktur/docs/KONTRAK_API_HRM.md`, `Keuangan-Manufaktur/README.md`.

Aturan bersama: JSON, `X-Request-ID`, `Idempotency-Key` pada mutasi ke Keuangan, uang `*_minor` integer +
`currency: "IDR"`, error `{"error": {"code", "message", "request_id"}}`.

## Disediakan SCM

| Endpoint | Pemanggil | Catatan |
|---|---|---|
| `GET /v1/scm/products` | CRM | `{"data": [{product_id, name, category, price, finished_stock}]}` |
| `GET /v1/scm/products/{product_id}` | CRM | |
| `POST /v1/scm/production-requests` | CRM | Menerima bentuk CRM (`order_id` + `items` 1 produk, atau `product_id`/`quantity` datar). Respons memuat `production_request_id` (= `order_id`) |
| `GET /v1/scm/production-requests/{order_id}` | CRM | `status`: `MATERIAL_SHORTAGE`, `MATERIAL_READY`, `PRODUCED`, `SHIPPED` |
| `POST /v1/scm/quality-complaints` | CRM | `complaint_id`, `order_id`, `lot_no`, `description` |
| `GET /v1/scm/quality-complaints/{complaint_id}` | CRM | `RECEIVED`, `INVESTIGATING`, `RESOLVED` |
| `POST /api/v1/external/vendor-bills/{bill_no}/status` | Keuangan | Callback `{"status": "UNPAID"\|"PAID", "payable_minor"}`. Token = `SCM_API_KEY` Keuangan |
| `GET /v1/scm/integration-logs` | semua | Untuk pengujian |

Auth masuk: `Authorization: Bearer <kunci>` atau `X-API-Key: <kunci>`; kunci per modul diatur di `API_TOKENS`.
Saat demo, beri tahu Keuangan untuk mengisi `SCM_BASE_URL` = alamat SCM (bawaan mereka `http://127.0.0.1:9001`,
jadi jalankan SCM di port 9001) dan CRM mengisi `SCM_NGROK_URL`.

## Dipanggil SCM (sudah diimplementasi)

| Endpoint | Penyedia | Idempotency-Key | Kapan |
|---|---|---|---|
| `POST /oauth/token` | Keuangan, HRM | — | Otomatis, token di-cache |
| `GET /api/v1/external/employees?role=SCM_OPS&status=AKTIF` | HRM | — | Pilih petugas pengadaan di PR (✔ diuji ke HRM live) |
| `POST /v1/purchase-orders` | Keuangan | `purchase-order:{po_code}` | Buat PO. Sekaligus reservasi anggaran; `422 BUDGET_INSUFFICIENT` = PO ditolak |
| `POST /v1/goods-receipts` | Keuangan | `goods-receipt:{gr_code}` | Catat penerimaan; `ownership: "BUYER"` |
| `POST /v1/vendor-bills` | Keuangan | `vendor-bill:{supplier_invoice_no}` | Tagihan supplier, three-way match eksak |
| `PATCH /v1/crm/orders/{order_id}/status` | CRM | — (CRM mengabaikan status yang sama) | Saat pesanan dikirim: `{order_id, status: "SHIPPED", shipped_qty, shipped_at, shipment_no}`. CRM lalu meminta invoice ke Keuangan. Token `CRM_API_TOKEN` = `CRM_KEY_FOR_SCM` di CRM |

Contoh PO yang dikirim (demo 100 filter oli):

```json
{"po_code": "PO-0001", "supplier_code": "SUP-001", "cost_center": "PRD-01", "period": "2026-12",
 "items": [{"item_code": "MAT-001", "qty": 60, "unit_price_minor": 12000}], "currency": "IDR"}
```

## Berbeda dari proposal SCM kita (sudah diikuti di kode)

- **Tidak ada persetujuan PR oleh Keuangan.** Persetujuan = respons `POST /v1/purchase-orders` (reservasi anggaran).
  Endpoint `PATCH /v1/scm/purchase-requests/{id}/approval` dan `PATCH /v1/scm/purchase-orders/{id}/payment` dihapus.
- Path Keuangan tanpa `/finance/`: `/v1/purchase-orders`, `/v1/goods-receipts`, `/v1/vendor-bills`, `/v1/production-costs`.
- Jumlah ke Keuangan harus **bilangan bulat**; GR tidak boleh melebihi PO dan harga harus sama.
- HRM memakai `/api/v1/external/...`, bukan `/v1/hrm/...`.

## Belum dibuat (urut prioritas demo)

| Endpoint | Arah | Catatan |
|---|---|---|
| `POST /v1/production-costs` | SCM → Keuangan | `{order_code, amount_minor, recorded_on, currency}` |
| `GET /v1/operasional/lembur?periode=YYYY-MM` | HRM → SCM | **HRM yang menarik** lembur dari SCM: `{periode, items: [{periode, kode_karyawan, total_jam_lembur, catatan}]}` |
| `POST /api/v1/external/manpower-requests` | SCM → HRM | `{requester_system: "SCM", department_code, cost_center, period, position_title, headcount, estimated_salary, reason}` |
| `POST /api/v1/external/vendor-debit-notes/{debit_note_no}` | Keuangan → SCM | Klaim balik ke supplier dari komplain kualitas |

## Item terbuka

- Bentuk `production-requests` multi-produk (CRM bisa mengirim >1 item). SCM sekarang menolak dengan
  `422 MULTI_PRODUCT_NOT_SUPPORTED`. Perlu disepakati CRM + SCM.
- Cost center SCM di Keuangan: `PRD-01` (ada di seed Keuangan). HRM memakai `CC-100`…`CC-500`. Belum disamakan.
