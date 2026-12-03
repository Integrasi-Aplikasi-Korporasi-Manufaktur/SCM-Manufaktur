# SCM PT Panata Jaya Mandiri — UAS IAK Kelompok 8

Modul Supply Chain Management (simulasi akademik) yang terintegrasi dengan CRM (Kel. 7), HRM (Kel. 12), dan
Keuangan (Kel. 2) lewat REST API. Stack: Python Flask · MySQL (XAMPP) · Bootstrap.
Kontrak antarmodul: [`docs/api-contract.md`](docs/api-contract.md).

## Menjalankan

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

Nyalakan MySQL di XAMPP, lalu buat database + data simulasi:

```powershell
cmd /c "C:\xampp\mysql\bin\mysql.exe -u root < database\schema.sql"
cmd /c "C:\xampp\mysql\bin\mysql.exe -u root < database\seed.sql"
```

Jalankan di port 9001 (port bawaan `SCM_BASE_URL` di repo Keuangan), buka http://localhost:9001:

```powershell
flask --app backend.app run --debug --port 9001
```

Tes (butuh MySQL jalan; memakai database terpisah `scm_panata_test`): `python -m pytest`

Coba API (kunci dari `API_TOKENS` di `.env`):

```powershell
curl.exe -H "Authorization: Bearer ganti-kunci-crm-ke-scm" http://localhost:9001/v1/scm/products
```

Demo antarkelompok: `ngrok http 9001`, bagikan URL-nya ke CRM (`SCM_NGROK_URL`) dan Keuangan (`SCM_BASE_URL`).
HRM sudah live di https://hrm-panata-jaya-mandiri.up.railway.app. Keuangan dijalankan dari repo mereka
(`docker compose up -d --build`, port 8000).

## Alur pengadaan (demo Tabel 3.5)

1. CRM mengirim pesanan → SCM menghitung BOM. Stok kurang → status `MATERIAL_SHORTAGE`.
2. Dashboard → **Buat PR**: jumlah = usulan beli (kebutuhan + stok minimum − stok tersedia).
3. Pilih **petugas pengadaan** dari daftar staf SCM di HRM (arahan dosen).
4. **Buat PO**: satu PO per supplier, langsung dikirim ke Keuangan. Keuangan mereservasi anggaran → `ORDERED`,
   atau menolak (`BUDGET_INSUFFICIENT`) → `BUDGET_REJECTED`. Kalau Keuangan mati, PO tetap `PENDING_BUDGET`
   dan bisa dikirim ulang (aman, tidak dobel).
5. **Terima barang**: stok bertambah, mutasi tercatat, GR dikirim ke Keuangan, pesanan yang menunggu otomatis
   jadi `MATERIAL_READY`.
6. **Tagihan supplier** → Keuangan mencocokkan PO/GR/tagihan. Status bayar datang lewat callback.
7. Dashboard → **Produksi selesai**: bahan keluar sesuai BOM, produk jadi bertambah → `PRODUCED`.
8. **Kirim**: produk jadi keluar, nomor `SHP-xxxx` → `SHIPPED`, lalu SCM memberi tahu CRM
   (`PATCH /v1/crm/orders/{order_id}/status`) dan CRM meminta invoice ke Keuangan. Kalau CRM mati, muncul
   tombol **Kirim ulang ke CRM**.

## Struktur

```
backend/
  app.py              create_app(), daftar blueprint
  db.py               koneksi MySQL, transaction(), log_integration()
  bom.py              hitung kebutuhan bahan (Tabel 2.1 proposal)
  procurement.py      alur PR → PO → GR → tagihan
  production.py       produksi selesai, pengiriman, callback SHIPPED ke CRM
  integrations.py     send(): panggil CRM/HRM/Keuangan (OAuth, Idempotency-Key) + catat log
  routes/scm_api.py   /v1/scm/* untuk CRM, /api/v1/external/* untuk callback Keuangan
  routes/web.py       halaman untuk petugas SCM
frontend/templates    Jinja + Bootstrap
database/             schema.sql, seed.sql
docs/api-contract.md  kontrak API, disesuaikan dengan repo kelompok lain
tests/
```

## Status

Sudah: skema 19 tabel, data simulasi 4 kategori filter + BOM, katalog produk, pesanan dari CRM + hitung BOM +
alokasi stok, komplain kualitas, alur pengadaan lengkap ke Keuangan, petugas pengadaan dari HRM, callback status
tagihan, produksi + pengiriman + callback SHIPPED ke CRM, log integrasi, auth per modul, anti-duplikat, dashboard stok.

Belum (detail endpoint di `docs/api-contract.md`):

- [ ] Biaya produksi per pesanan ke Keuangan (`POST /v1/production-costs`)
- [ ] Endpoint lembur yang ditarik HRM (`GET /v1/operasional/lembur`) + permintaan tenaga kerja ke HRM
- [ ] Login / logout + hak akses (tabel `users` sudah ada). Halaman web sekarang terbuka tanpa login
- [ ] Master data CRUD: supplier, bahan, produk, BOM
- [ ] Koleksi Postman

QC bahan baku tidak dibuat sesuai arahan dosen (25 Nov 2026).
