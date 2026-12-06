# Kontrak API SCM — Kelompok 8

Disesuaikan dengan kode yang **sudah ada** di org GitHub `Integrasi-Aplikasi-Korporasi-Manufaktur`
(dicek 2 & 4 Des 2026): `proposal-divisi/API-CONTRACT.md` (kanonik), `CRM-Manufaktur/app/services/scm_client.py`,
`HRM-Manufaktur/docs/KONTRAK_API_HRM.md`, `Keuangan-Manufaktur/README.md`.

Aturan bersama: JSON, `X-Request-ID`, `Idempotency-Key` pada mutasi ke Keuangan, uang `*_minor` integer +
`currency: "IDR"`, error `{"error": {"code", "message", "request_id"}}`.

## Disediakan SCM

| Endpoint | Pemanggil | Catatan |
|---|---|---|
| `GET /v1/scm/products` | CRM | `{"data": [{product_id, name, category, unit, price, finished_stock, is_active}]}` |
| `GET /v1/scm/products/{product_id}` | CRM | |
| `POST /v1/scm/production-requests` | CRM | Bentuk CRM: `order_id` + `items` (boleh beberapa produk; produk sama di beberapa baris dijumlah), atau `product_id`/`quantity` datar. Respons memuat `production_request_id` (= `order_id`), `items`, dan `product_id`/`quantity` datar bila hanya satu produk |
| `GET /v1/scm/production-requests/{order_id}` | CRM | `status`: `MATERIAL_SHORTAGE`, `MATERIAL_READY`, `PRODUCED`, `SHIPPED`; `shipped_qty` = total semua produk |
| `POST /v1/scm/quality-complaints` | CRM | `complaint_id`, `order_id`, `lot_no` (maks 50), `description`, `priority` |
| `GET /v1/scm/quality-complaints/{complaint_id}` | CRM | `status` (`RECEIVED`, `INVESTIGATING`, `RESOLVED`), `decision`, `note` (dibaca sync CRM) |
| `POST /api/v1/external/vendor-bills/{bill_no}/status` | Keuangan | Callback `{"status": "UNPAID"\|"PAID", "payable_minor"}`. Token = `SCM_API_KEY` Keuangan |
| `POST /api/v1/external/vendor-debit-notes/{debit_note_no}` | Keuangan | Callback setelah debit note terbit `{lot_no, supplier_code, amount_minor, currency}`; dicocokkan ke komplain lewat nomor, lalu lot + supplier |
| `POST /oauth/token` | HRM | `{client_id, client_secret}` → `{access_token, token_type, expires_in}`. Client HRM `hrm_kel12` / `rahasia-hrm-ke-scm` (sudah di seed HRM), diatur di `OAUTH_CLIENTS` |
| `GET /v1/operasional/lembur?periode=YYYY-MM` | HRM | Bearer dari `/oauth/token`. `{periode, items: [{periode, kode_karyawan, total_jam_lembur, catatan}]}`, satu baris per karyawan |
| `GET /health` | HRM | Cek koneksi, tanpa token |
| `GET /integration-logs` (web, bukan API) | internal | Halaman HTML log integrasi; API `GET /v1/scm/integration-logs` sudah dihapus |

Auth masuk: `Authorization: Bearer <kunci>` atau `X-API-Key: <kunci>`; kunci per modul diatur di `API_TOKENS`.
Saat demo, beri tahu Keuangan untuk mengisi `SCM_BASE_URL` = alamat SCM (bawaan mereka `http://127.0.0.1:9001`,
jadi jalankan SCM di port 9001) dan CRM mengisi `SCM_NGROK_URL`.

## Dipanggil SCM (sudah diimplementasi)

| Endpoint | Penyedia | Idempotency-Key | Kapan |
|---|---|---|---|
| `POST /oauth/token` | Keuangan, HRM | — | Otomatis, token di-cache |
| `GET /api/v1/external/employees?role=SCM_OPS&status=AKTIF` | HRM | — | Pilih petugas pengadaan di PR (✔ diuji ke HRM live) |
| `GET /v1/budgets/{cost_center}/remaining?period=YYYY-MM` | Keuangan | — | Sebelum kirim PO: sisa anggaran + total PO dicatat di `finance_note`. Gagal/404 tidak menghalangi POST PO (keputusan final tetap di POST PO) |
| `GET /v1/reports/budget?period=YYYY-MM` | Keuangan | — | Dashboard: sisa anggaran per cost center periode berjalan (bisa diganti lewat `?period=`); gagal tampil sebagai catatan, bukan error halaman |
| `POST /v1/purchase-orders` | Keuangan | `purchase-order:{po_code}` | Buat PO. Sekaligus reservasi anggaran; `422 BUDGET_INSUFFICIENT` = PO ditolak |
| `POST /v1/goods-receipts` | Keuangan | `goods-receipt:{gr_code}` | Catat penerimaan; `ownership: "BUYER"` |
| `POST /v1/vendor-bills` | Keuangan | `vendor-bill:{supplier_invoice_no}` | Tagihan supplier, three-way match eksak |
| `POST /v1/production-costs` | Keuangan | `production-cost:{order_id}` | Saat produksi selesai: `{order_code, amount_minor, recorded_on, currency}`. Biaya = bahan BOM × harga terbaru. `409 PRODUCTION_COST_EXISTS` dianggap sudah terkirim |
| `POST /api/v1/external/manpower-requests` | HRM | `manpower-request:SCM-MR-{id:04d}` | Halaman Lembur & SDM: `{requester_system: "SCM", department_code: "PRD"\|"SCM", position_title, headcount, period, reason}`. Kode stabil milik SCM dibuat dari id baris lokal; disimpan `request_code` dari HRM |
| `GET /api/v1/external/manpower-requests` | HRM | — | Tombol "Sinkron status": cocokkan `hrm_request_code`, simpan `finance_budget_status` + `hiring_status` dari HRM |
| `PATCH /v1/crm/complaints/{complaint_id}/status` | CRM | — (status tidak mundur) | Saat komplain ditindaklanjuti: `{status, note, decision: DITOLAK\|PENGGANTIAN\|POTONGAN_HARGA}`. Kalau CRM mati, ada tombol kirim ulang |
| `POST /v1/vendor-debit-notes` | Keuangan | `vendor-debit-note:{complaint_id}` | Komplain RESOLVED + supplier penyebab: `{complaint_id, supplier_code, lot_no, issued_on, currency}`. `422 COMPLAINT_NOT_APPROVED` = CRM belum membuat credit note |
| `PATCH /v1/crm/orders/{order_id}/status` | CRM | — (CRM mengabaikan status yang sama) | Setiap status berubah: `{order_id, status: "MATERIAL_READY"\|"PRODUCED"}`, dan saat dikirim `{order_id, status: "SHIPPED", shipped_qty, shipped_at, shipment_no}` (CRM lalu meminta invoice ke Keuangan). Pesanan yang langsung MATERIAL_READY saat masuk tidak di-callback (CRM masih di tengah request POST-nya); tombol **Kirim status ke CRM** di dashboard. Token `CRM_API_TOKEN` = `CRM_KEY_FOR_SCM` di CRM |

Contoh PO yang dikirim (demo 100 filter oli):

```json
{"po_code": "PO-0001", "supplier_code": "SUP-001", "cost_center": "CC-200", "period": "2026-12",
 "items": [{"item_code": "MAT-001", "qty": 60, "unit_price_minor": 12000}], "currency": "IDR"}
```

## Berbeda dari proposal SCM kita (sudah diikuti di kode)

- **Tidak ada persetujuan PR oleh Keuangan.** Persetujuan = respons `POST /v1/purchase-orders` (reservasi anggaran).
  Endpoint `PATCH /v1/scm/purchase-requests/{id}/approval` dan `PATCH /v1/scm/purchase-orders/{id}/payment` dihapus.
- Path Keuangan tanpa `/finance/`: `/v1/purchase-orders`, `/v1/goods-receipts`, `/v1/vendor-bills`, `/v1/production-costs`.
- Jumlah ke Keuangan harus **bilangan bulat**; GR tidak boleh melebihi PO dan harga harus sama.
- HRM memakai `/api/v1/external/...`, bukan `/v1/hrm/...`.

## Sengaja tidak dibuat

- `POST /v1/material-consumptions` Keuangan: hanya untuk stok konsinyasi (`ownership: SUPPLIER`); bahan SCM
  dibeli putus (`BUYER`), jadi tidak berlaku.
- QC bahan baku (arahan dosen 25 Nov 2026).

## Item terbuka

- Cost center produksi kanonik: `CC-200` (sama di SCM, Keuangan, dan HRM untuk departemen produksi).
