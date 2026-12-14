-- SCM PT Panata Jaya Mandiri (simulasi akademik) — Kelompok 8
-- MySQL 8 / MariaDB (XAMPP). Jalankan: mysql -u root < database/schema.sql
-- QC sengaja tidak ada (arahan Pak Aziz, 25 Nov 2026).

DROP DATABASE IF EXISTS scm_panata;
CREATE DATABASE scm_panata CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE scm_panata;

-- ---------- Pengguna & master data ----------

CREATE TABLE users (
  id            INT AUTO_INCREMENT PRIMARY KEY,
  username      VARCHAR(50)  NOT NULL UNIQUE,
  password_hash VARCHAR(255) NOT NULL,
  role          ENUM('ADMIN','PROCUREMENT','WAREHOUSE','MANAGER') NOT NULL,
  employee_id   VARCHAR(20)  NULL COMMENT 'ID karyawan dari HRM'
);

CREATE TABLE suppliers (
  id        VARCHAR(20)  PRIMARY KEY,
  name      VARCHAR(100) NOT NULL,
  phone     VARCHAR(30),
  address   VARCHAR(255),
  is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE raw_materials (
  id              VARCHAR(20)  PRIMARY KEY,
  name            VARCHAR(100) NOT NULL,
  unit            VARCHAR(20)  NOT NULL,
  stock           DECIMAL(12,2) NOT NULL DEFAULT 0,
  allocated_stock DECIMAL(12,2) NOT NULL DEFAULT 0 COMMENT 'sudah dialokasikan ke pesanan yang belum diproses',
  min_stock       DECIMAL(12,2) NOT NULL DEFAULT 0,
  CHECK (stock >= 0 AND allocated_stock >= 0)
);

-- Katalog produk jadi milik SCM, dibaca CRM lewat GET /v1/scm/products
CREATE TABLE products (
  id             VARCHAR(20)  PRIMARY KEY,
  name           VARCHAR(100) NOT NULL,
  category       ENUM('AIR','OIL','FUEL','HYDRAULIC') NOT NULL,
  price          DECIMAL(12,2) NOT NULL,
  finished_stock INT NOT NULL DEFAULT 0,
  is_active      BOOLEAN NOT NULL DEFAULT TRUE,
  CHECK (finished_stock >= 0)
);

CREATE TABLE bill_of_materials (
  product_id   VARCHAR(20) NOT NULL,
  material_id  VARCHAR(20) NOT NULL,
  qty_per_unit DECIMAL(10,3) NOT NULL,
  PRIMARY KEY (product_id, material_id),
  FOREIGN KEY (product_id)  REFERENCES products(id),
  FOREIGN KEY (material_id) REFERENCES raw_materials(id)
);

CREATE TABLE material_prices (
  id             INT AUTO_INCREMENT PRIMARY KEY,
  material_id    VARCHAR(20) NOT NULL,
  supplier_id    VARCHAR(20) NOT NULL,
  price_minor    BIGINT NOT NULL COMMENT 'rupiah bulat (kontrak: *_minor, IDR)',
  effective_date DATE NOT NULL,
  FOREIGN KEY (material_id) REFERENCES raw_materials(id),
  FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
);

-- ---------- Pesanan dari CRM ----------

CREATE TABLE production_requests (
  id             INT AUTO_INCREMENT PRIMARY KEY,
  order_id       VARCHAR(30) NOT NULL UNIQUE COMMENT 'ID pesanan CRM; UNIQUE = anti duplikat',
  requested_date DATE NOT NULL,
  status         ENUM('RECEIVED','MATERIAL_SHORTAGE','MATERIAL_READY','PRODUCED','SHIPPED') NOT NULL DEFAULT 'RECEIVED',
  shipped_qty    INT NULL COMMENT 'total unit semua produk',
  shipped_at     DATE NULL,
  shipment_no    VARCHAR(30) NULL UNIQUE,
  crm_notified   BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'callback SHIPPED sudah diterima CRM',
  created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Satu pesanan CRM bisa berisi beberapa produk
CREATE TABLE production_request_items (
  production_request_id INT NOT NULL,
  product_id            VARCHAR(20) NOT NULL,
  quantity              INT NOT NULL,
  PRIMARY KEY (production_request_id, product_id),
  FOREIGN KEY (production_request_id) REFERENCES production_requests(id),
  FOREIGN KEY (product_id) REFERENCES products(id),
  CHECK (quantity > 0)
);

-- ---------- Pengadaan ----------

CREATE TABLE purchase_requests (
  id                    INT AUTO_INCREMENT PRIMARY KEY,
  pr_no                 VARCHAR(30) NOT NULL UNIQUE,
  production_request_id INT NULL,
  reason                VARCHAR(255),
  status                ENUM('DRAFT','PO_CREATED') NOT NULL DEFAULT 'DRAFT' COMMENT 'persetujuan anggaran ada di PO, bukan PR',
  assigned_officer_id   VARCHAR(20) NULL COMMENT 'employee_code petugas pengadaan dari HRM (role SCM_OPS)',
  created_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (production_request_id) REFERENCES production_requests(id)
);

CREATE TABLE purchase_request_details (
  pr_id       INT NOT NULL,
  material_id VARCHAR(20) NOT NULL,
  qty         INT NOT NULL COMMENT 'Keuangan hanya menerima qty bilangan bulat',
  PRIMARY KEY (pr_id, material_id),
  FOREIGN KEY (pr_id)       REFERENCES purchase_requests(id),
  FOREIGN KEY (material_id) REFERENCES raw_materials(id)
);

CREATE TABLE purchase_orders (
  id                  INT AUTO_INCREMENT PRIMARY KEY,
  po_no               VARCHAR(30) NOT NULL UNIQUE,
  pr_id               INT NOT NULL,
  supplier_id         VARCHAR(20) NOT NULL,
  -- PENDING_BUDGET: belum diterima Keuangan; ORDERED: anggaran direservasi (POST /v1/purchase-orders 201);
  -- BUDGET_REJECTED: Keuangan menolak (422 BUDGET_INSUFFICIENT); RECEIVED: barang sudah datang
  status              ENUM('PENDING_BUDGET','ORDERED','BUDGET_REJECTED','RECEIVED','PO_PENDING_APPROVAL') NOT NULL DEFAULT 'PENDING_BUDGET',
  finance_note        VARCHAR(255) NULL COMMENT 'pesan terakhir dari Keuangan',
  approval_id         BIGINT NULL COMMENT 'approval_id Keuangan terakhir (PO / tagihan menunggu keputusan)',
  assigned_officer_id VARCHAR(20) NULL,
  supplier_invoice_no VARCHAR(30) NULL UNIQUE COMMENT 'tagihan supplier = bill_no di Keuangan',
  bill_date           DATE NULL,
  bill_status         ENUM('MATCHED','UNPAID','PAID','VENDOR_BILL_PENDING_APPROVAL','VENDOR_BILL_REJECTED') NULL COMMENT 'dari Keuangan (three-way match + callback)',
  payable_minor       BIGINT NULL,
  created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (pr_id)       REFERENCES purchase_requests(id),
  FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
);

CREATE TABLE purchase_order_details (
  po_id       INT NOT NULL,
  material_id VARCHAR(20) NOT NULL,
  qty              INT NOT NULL,
  unit_price_minor BIGINT NOT NULL,
  PRIMARY KEY (po_id, material_id),
  FOREIGN KEY (po_id)       REFERENCES purchase_orders(id),
  FOREIGN KEY (material_id) REFERENCES raw_materials(id)
);

CREATE TABLE goods_receipts (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  gr_no       VARCHAR(30) NOT NULL UNIQUE,
  po_id       INT NOT NULL,
  received_at DATE NOT NULL,
  employee_id VARCHAR(20) NULL COMMENT 'petugas gudang (HRM)',
  sent_to_finance BOOLEAN NOT NULL DEFAULT FALSE,
  FOREIGN KEY (po_id) REFERENCES purchase_orders(id)
);

CREATE TABLE goods_receipt_details (
  gr_id        INT NOT NULL,
  material_id  VARCHAR(20) NOT NULL,
  qty_received INT NOT NULL,
  PRIMARY KEY (gr_id, material_id),
  FOREIGN KEY (gr_id)       REFERENCES goods_receipts(id),
  FOREIGN KEY (material_id) REFERENCES raw_materials(id)
);

-- Riwayat semua perubahan stok bahan & produk jadi
CREATE TABLE stock_movements (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  item_type   ENUM('MATERIAL','PRODUCT') NOT NULL,
  item_id     VARCHAR(20) NOT NULL,
  direction   ENUM('IN','OUT') NOT NULL,
  qty         DECIMAL(12,2) NOT NULL,
  ref_type    VARCHAR(30) NOT NULL COMMENT 'GOODS_RECEIPT, USAGE, PRODUCTION, SHIPMENT, ...',
  ref_no      VARCHAR(30) NOT NULL,
  employee_id VARCHAR(20) NULL,
  created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- ---------- Data untuk Keuangan & HRM ----------

CREATE TABLE production_costs (
  id                    INT AUTO_INCREMENT PRIMARY KEY,
  production_request_id INT NOT NULL UNIQUE,
  amount_minor          BIGINT NOT NULL COMMENT 'bahan sesuai BOM x harga terbaru',
  recorded_on           DATE NOT NULL COMMENT 'tetap sama saat kirim ulang, supaya payload idempotent',
  sent_to_finance_at    TIMESTAMP NULL,
  approval_id         BIGINT NULL COMMENT 'approval_id Keuangan bila biaya produksi menunggu persetujuan',
  approval_status     VARCHAR(48) NULL COMMENT 'antara lain PRODUCTION_COST_PENDING_APPROVAL / REJECTED dari Keuangan',
  FOREIGN KEY (production_request_id) REFERENCES production_requests(id)
);

-- Permintaan tenaga kerja ke HRM (POST /api/v1/external/manpower-requests)
CREATE TABLE manpower_requests (
  id               INT AUTO_INCREMENT PRIMARY KEY,
  order_id         VARCHAR(30)  NULL COMMENT 'pesanan yang butuh tambahan orang (opsional)',
  department_code  ENUM('PRD','SCM') NOT NULL COMMENT 'departemen di HRM: PRD produksi, SCM gudang',
  position_title   VARCHAR(100) NOT NULL,
  headcount        INT NOT NULL,
  reason           VARCHAR(255) NOT NULL,
  hrm_request_code VARCHAR(30)  NULL COMMENT 'request_code dari HRM; NULL = belum diterima HRM',
  hrm_finance_budget_status VARCHAR(30) NULL COMMENT 'finance_budget_status dari HRM; NULL = belum disinkron',
  hrm_hiring_status         VARCHAR(30) NULL COMMENT 'hiring_status dari HRM; NULL = belum disinkron',
  created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (order_id) REFERENCES production_requests(order_id),
  CHECK (headcount > 0)
);

-- Lembur operasional; HRM menarik rekap per bulan lewat GET /v1/operasional/lembur
CREATE TABLE overtime_logs (
  id               INT AUTO_INCREMENT PRIMARY KEY,
  employee_id      VARCHAR(20)  NOT NULL COMMENT 'employee_code HRM (kode_karyawan)',
  work_date        DATE NOT NULL,
  hours            DECIMAL(4,1) NOT NULL,
  note             VARCHAR(255) NOT NULL,
  order_id         VARCHAR(30)  NULL,
  pulled_by_hrm_at TIMESTAMP NULL COMMENT 'terakhir ditarik HRM',
  FOREIGN KEY (order_id) REFERENCES production_requests(order_id),
  CHECK (hours > 0 AND hours <= 12)
);

-- ---------- Komplain & log integrasi ----------

CREATE TABLE quality_complaints (
  id                 INT AUTO_INCREMENT PRIMARY KEY,
  complaint_id       VARCHAR(30) NOT NULL UNIQUE COMMENT 'ID dari CRM; UNIQUE = anti duplikat',
  order_id           VARCHAR(30) NOT NULL,
  lot_no             VARCHAR(50) NULL COMMENT 'dari CRM, untuk menelusuri bahan & supplier',
  description        TEXT NOT NULL,
  priority           VARCHAR(20) NULL,
  status             ENUM('RECEIVED','INVESTIGATING','RESOLVED') NOT NULL DEFAULT 'RECEIVED',
  decision           ENUM('DITOLAK','PENGGANTIAN','POTONGAN_HARGA') NULL COMMENT 'wajib saat RESOLVED',
  note               VARCHAR(255) NULL COMMENT 'hasil investigasi, dibaca CRM',
  supplier_id        VARCHAR(20) NULL COMMENT 'supplier penyebab (hasil penelusuran lot)',
  resolved_on        DATE NULL COMMENT 'dipakai sebagai issued_on debit note supaya payload idempotent',
  crm_notified       BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'status terakhir sudah diterima CRM',
  debit_note_no      VARCHAR(30) NULL UNIQUE COMMENT 'dari Keuangan (POST /v1/vendor-debit-notes atau callback)',
  debit_amount_minor BIGINT NULL,
  approval_id         BIGINT NULL COMMENT 'approval_id Keuangan bila debit note menunggu persetujuan',
  approval_status     VARCHAR(48) NULL COMMENT 'antara lain VENDOR_DEBIT_NOTE_PENDING_APPROVAL / REJECTED dari Keuangan',
  created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (order_id)    REFERENCES production_requests(order_id),
  FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
);

CREATE TABLE integration_logs (
  id          INT AUTO_INCREMENT PRIMARY KEY,
  request_id  VARCHAR(64) NOT NULL COMMENT 'X-Request-ID; kirim ulang memakai ID yang sama',
  direction   ENUM('IN','OUT') NOT NULL,
  partner     VARCHAR(20) NOT NULL COMMENT 'CRM / HRM / FINANCE',
  method      VARCHAR(10) NOT NULL,
  endpoint    VARCHAR(255) NOT NULL,
  payload     TEXT NULL,
  status_code INT NULL COMMENT 'NULL = partner tidak bisa dihubungi',
  error       VARCHAR(255) NULL COMMENT 'pesan eksplisit bila panggilan tidak jadi dikirim (mis. auth partner kosong)',
  created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  INDEX (request_id)
);

-- OAuth client_credentials: client terdaftar (secret hash scrypt, di-seed migrate.py dari env) + token opaque (hash SHA-256)
CREATE TABLE oauth_clients (
  client_id   VARCHAR(64) NOT NULL PRIMARY KEY,
  secret_hash VARCHAR(255) NOT NULL,
  scopes      VARCHAR(255) NOT NULL COMMENT 'pisah spasi, mis. "read write" / "read lembur:read"'
);

CREATE TABLE oauth_tokens (
  token_hash CHAR(64) NOT NULL PRIMARY KEY COMMENT 'SHA-256 token plaintext',
  client_id  VARCHAR(64) NOT NULL,
  expires_at DATETIME NOT NULL,
  INDEX idx_oauth_tokens_client (client_id),
  FOREIGN KEY (client_id) REFERENCES oauth_clients(client_id)
);

-- Dedupe callback masuk dari Keuangan (vendor-bills, vendor-debit-notes, approvals):
-- Idempotency-Key sama + payload sama -> replay respons sukses; payload beda -> 409 IDEMPOTENCY_CONFLICT.
CREATE TABLE callback_idempotency (
  idempotency_key VARCHAR(255) NOT NULL PRIMARY KEY,
  payload_hash    CHAR(64) NOT NULL COMMENT 'sha256 JSON kanonis payload callback',
  response_status INT NOT NULL,
  response_body   TEXT NOT NULL COMMENT 'JSON respons sukses yang disimpan untuk replay',
  created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
