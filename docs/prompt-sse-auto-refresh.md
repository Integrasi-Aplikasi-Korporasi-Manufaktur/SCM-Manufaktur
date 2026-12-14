# Prompt: halaman web auto-refresh saat modul lain menembak API kita (SSE)

Salin blok di bawah ke Claude (atau AI lain) di repo modul kamu. Contoh implementasi Flask ada di repo SCM:
`backend/events.py`, `log_inbound` di `backend/routes/scm_api.py`, route `/events` di `backend/routes/web.py`,
dan script di `frontend/templates/base.html`.

---

```text
Tambahkan auto-refresh ke halaman web aplikasi ini: begitu modul lain (CRM / HRM / SCM / Keuangan) berhasil
mengubah data lewat API kita, setiap halaman yang sedang terbuka di browser langsung memuat ulang.
Pakai push Server-Sent Events (SSE), JANGAN polling.

Baca dulu kodenya: cari framework web-nya, tempat request API dari modul lain masuk (route/blueprint/router,
middleware atau hook after-request/logging yang sudah ada), template/layout dasar halaman, dan setelan
server produksi (Procfile, Dockerfile, gunicorn/uvicorn). Ikuti struktur dan gaya kode yang sudah ada;
jangan tambah dependency baru kalau standard library cukup.

Yang harus dibuat:

1. Broadcaster di memori: satu queue per tab browser yang tersambung, publish(event) memasukkan event
   ke semua queue. Thread-safe (lock), atau asyncio.Queue kalau framework-nya async.

2. Publish hanya saat data benar-benar berubah: request dari API modul lain dengan method selain GET
   dan status 2xx. Pasang di satu tempat yang dilewati semua request API masuk (hook after-request /
   middleware / fungsi logging inbound yang sudah ada), SETELAH transaksi database di-commit.
   Isi event: {partner, method, path}. GET, request gagal, dan aksi dari halaman web kita sendiri
   tidak memicu event.

3. Endpoint GET /events (wajib login, sama seperti halaman lain) dengan Content-Type text/event-stream,
   header Cache-Control: no-cache dan X-Accel-Buffering: no. Isi stream:
   - kirim "retry: 3000" di awal supaya browser menyambung ulang sendiri kalau server restart;
   - tiap event: "data: <json>\n\n";
   - heartbeat komentar ": ping\n\n" tiap 15 detik, supaya ngrok/proxy tidak memutus koneksi
     dan tab yang sudah ditutup terdeteksi;
   - lepas queue dari broadcaster di blok finally saat koneksi putus (tidak boleh bocor).

4. Script di layout dasar (hanya untuk user yang login):
   new EventSource('/events').onmessage = ... -> location.reload().
   Pengecualian: kalau user sedang mengisi form (ada event 'input' sejak halaman dimuat), JANGAN reload,
   tampilkan sekali saja notice dengan gaya notifikasi yang sudah ada:
   "Data baru dari <partner>. Simpan isian Anda, lalu muat ulang halaman."
   Isi teks notice lewat textContent, bukan innerHTML.

5. Server produksi: broadcaster di memori hanya bekerja dalam SATU proses. Atur jadi 1 worker yang bisa
   menahan banyak koneksi terbuka (gunicorn: --workers 1 --worker-class gthread --threads 32;
   uvicorn/FastAPI: 1 worker, endpoint async). Worker sync akan macet karena tiap tab menahan satu worker.
   Beri komentar: "shortcut: antrean di memori satu proses, pakai Redis pub/sub kalau perlu banyak worker".

6. Tes: subscribe ke broadcaster, panggil API sebagai modul lain dengan GET (harus tidak ada event, hanya
   heartbeat) lalu POST yang sukses (harus ada event dengan path-nya), tutup stream dan pastikan
   subscriber terlepas, dan GET /events mengembalikan mimetype text/event-stream. Jalankan semua tes.

7. Cek langsung: buka dashboard di browser, tembak API kita dari terminal sebagai modul lain (minta token
   dulu kalau pakai OAuth), pastikan halaman memuat ulang sendiri dan data baru tampil. Ulangi sambil
   mengetik di sebuah form: halaman tidak reload dan notice muncul.

Terakhir, laporkan file yang diubah dan batasannya (1 worker; pesan flash bisa hilang kalau reload terjadi
tepat setelah aksi sendiri).
```
