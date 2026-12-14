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

Database lama yang dibuat sebelum kolom sinkron status manpower
(`hrm_finance_budget_status`, `hrm_hiring_status`) ada: tambah kolomnya dengan
`python database/migrate.py` (idempotent, aman diulang). Database baru dari
`schema.sql` di atas sudah memuat kedua kolom itu.

Jalankan di port 9001 (port bawaan `SCM_BASE_URL` di repo Keuangan), buka http://localhost:9001.
Akun demo (password `panata123`, dari `database/seed.sql`): `admin` (semua), `pengadaan` (PR, PO, tagihan),
`gudang` (terima barang, produksi, kirim, lembur, SDM), `manajer` (memantau semua halaman, mengoperasikan Lembur & SDM dan Komplain).
Database lama: jalankan `python database/migrate.py` untuk menambah akun `manajer`.

```powershell
flask --app backend.app run --debug --port 9001
```

Tes (butuh MySQL jalan; memakai database terpisah `scm_panata_test`): `python -m pytest`

Coba API (minta token dulu; client & secret dari env `SCM_CLIENT_*_SECRET` di `.env`, di-seed via `python database/migrate.py`):

```powershell
curl.exe -H "Content-Type: application/json" -d "{\"client_id\":\"crm_kel7\",\"client_secret\":\"demo\",\"grant_type\":\"client_credentials\"}" http://localhost:9001/oauth/token
curl.exe -H "Authorization: Bearer <access_token>" http://localhost:9001/v1/scm/products
```

Demo antarkelompok: `ngrok http 9001`, bagikan URL-nya ke CRM (`SCM_NGROK_URL`) dan Keuangan (`SCM_BASE_URL`).
HRM sudah live di https://hrm-panata-jaya-mandiri.up.railway.app. Keuangan dijalankan dari repo mereka
(`docker compose up -d --build`, port 8000).

## Alur pengadaan (demo Tabel 3.5)

1. CRM mengirim pesanan (boleh beberapa produk) → SCM menjumlah kebutuhan bahan dari BOM semua produk.
   Stok kurang → status `MATERIAL_SHORTAGE`.
2. Dashboard → **Buat PR**: jumlah = usulan beli (kebutuhan + stok minimum − stok tersedia).
3. Pilih **petugas pengadaan** dari daftar staf SCM di HRM (arahan dosen).
4. **Buat PO**: satu PO per supplier, langsung dikirim ke Keuangan. Keuangan mereservasi anggaran → `ORDERED`,
   atau menolak (`BUDGET_INSUFFICIENT`) → `BUDGET_REJECTED`. Kalau Keuangan mati, PO tetap `PENDING_BUDGET`
   dan bisa dikirim ulang (aman, tidak dobel).
5. **Terima barang**: stok bertambah, mutasi tercatat, GR dikirim ke Keuangan, pesanan yang menunggu otomatis
   jadi `MATERIAL_READY` dan statusnya dikirim ke CRM.
6. **Tagihan supplier** → Keuangan mencocokkan PO/GR/tagihan. Status bayar datang lewat callback.
7. Dashboard → **Produksi selesai**: bahan keluar sesuai BOM, produk jadi bertambah → `PRODUCED`. Biaya bahan
   dikirim ke Keuangan sebagai HPP (`POST /v1/production-costs`), status `PRODUCED` dikirim ke CRM.
8. **Kirim**: produk jadi keluar, nomor `SHP-xxxx` → `SHIPPED`, lalu SCM memberi tahu CRM
   (`PATCH /v1/crm/orders/{order_id}/status`) dan CRM meminta invoice ke Keuangan. Kalau CRM mati, muncul
   tombol **Kirim status ke CRM** (berlaku untuk semua status yang dikirim ke CRM).

Halaman **Komplain**: komplain kualitas dari CRM. Penelusuran lot menampilkan bahan yang dipakai pesanan dan
supplier asalnya (dari GR). Petugas gudang memajukan status `INVESTIGATING` → `RESOLVED` dengan keputusan
(ditolak / penggantian / potongan harga); status dikirim ke CRM. Kalau supplier penyebabnya, akun pengadaan
meminta debit note ke Keuangan (setelah CRM membuat credit note untuk pelanggan).

Halaman **Master data**: tambah supplier, bahan, produk; ubah harga jual, stok minimum, harga beli baru;
nonaktifkan supplier/produk. Stok tidak bisa diubah manual, hanya lewat mutasi (lihat halaman **Mutasi stok**).

Halaman **Lembur & SDM**: catat lembur (HRM menariknya per bulan untuk payroll) dan kirim permintaan tenaga
kerja ke HRM. Saat demo, HRM perlu mengisi alamat SCM (ngrok) di konfigurasi partner `scm` mereka.

## Struktur

```
backend/
  app.py              create_app(), daftar blueprint
  db.py               koneksi MySQL, transaction(), log_integration()
  bom.py              hitung kebutuhan bahan (Tabel 2.1 proposal)
  procurement.py      alur PR → PO → GR → tagihan
  complaints.py       komplain kualitas: telusur lot, status ke CRM, debit note ke Keuangan
  master_data.py      supplier, bahan + harga, produk
  production.py       produksi selesai + biaya ke Keuangan, pengiriman, callback SHIPPED ke CRM
  workforce.py        lembur (ditarik HRM) dan permintaan tenaga kerja ke HRM
  integrations.py     send(): panggil CRM/HRM/Keuangan (OAuth, Idempotency-Key) + catat log
  routes/scm_api.py   /v1/scm/* untuk CRM, /api/v1/external/* untuk Keuangan, /v1/operasional/* + /oauth/token untuk HRM
  routes/web.py       halaman petugas SCM, login + hak akses per role
frontend/templates    Jinja + Bootstrap
database/             schema.sql, seed.sql
docs/api-contract.md  kontrak API, disesuaikan dengan repo kelompok lain
tests/
```

## Status

Sudah: skema 20 tabel, data simulasi 4 kategori filter + BOM, katalog produk, pesanan multi-produk dari CRM +
hitung BOM + alokasi stok, alur pengadaan lengkap ke Keuangan, petugas pengadaan dari HRM, callback status
tagihan, produksi + biaya ke Keuangan, pengiriman + callback SHIPPED ke CRM, komplain kualitas + telusur lot +
status ke CRM + debit note, lembur & permintaan tenaga kerja ke HRM, master data, mutasi stok (tercatat siapa),
login + role (tombol disembunyikan sesuai role), log integrasi, auth per modul, anti-duplikat. 12 tes.

Batasan yang disengaja: BOM hanya bisa dilihat (diubah lewat `seed.sql`); asal bahan di penelusuran lot = GR
terakhir sebelum produksi (tidak ada lot per batch).

QC bahan baku tidak dibuat sesuai arahan dosen (25 Nov 2026).
