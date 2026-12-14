-- Data SIMULASI, bukan data resmi PT Panata Jaya Mandiri.
-- Angka OIL-001 mengikuti Tabel 2.1 proposal (media filter stok 60, min 20).
USE scm_panata;

INSERT INTO suppliers (id, name, phone, address) VALUES
  ('SUP-001', 'CV Media Filtrasi Nusantara', '031-5550001', 'Surabaya'),
  ('SUP-002', 'PT Karet Seal Indonesia',     '021-5550002', 'Bekasi'),
  ('SUP-003', 'PT Logam Presisi Jaya',       '021-5550003', 'Cikarang');

INSERT INTO raw_materials (id, name, unit, stock, min_stock) VALUES
  ('MAT-001', 'Media filter selulosa',      'lembar', 60,  20),
  ('MAT-002', 'Gasket karet',               'pcs',    150, 30),
  ('MAT-003', 'Rumah filter logam',         'pcs',    120, 20),
  ('MAT-004', 'Media filter udara',         'lembar', 200, 40),
  ('MAT-005', 'Rangka plastik',             'pcs',    150, 30),
  ('MAT-006', 'Seal poliuretan',            'pcs',    180, 30),
  ('MAT-007', 'Media filter sintetis',      'lembar', 100, 20),
  ('MAT-008', 'Media filter fiberglass',    'lembar', 80,  20),
  ('MAT-009', 'Katup by-pass',              'pcs',    90,  20);

INSERT INTO products (id, name, category, price, finished_stock) VALUES
  ('OIL-001',  'Filter Oli Standar',          'OIL',       85000,  0),
  ('AIR-001',  'Filter Udara Standar',        'AIR',       150000, 20),
  ('FUEL-001', 'Filter Bahan Bakar Standar',  'FUEL',      95000,  10),
  ('HYD-001',  'Filter Hidraulik Standar',    'HYDRAULIC', 250000, 5);

INSERT INTO bill_of_materials (product_id, material_id, qty_per_unit) VALUES
  ('OIL-001',  'MAT-001', 1), ('OIL-001',  'MAT-002', 1), ('OIL-001',  'MAT-003', 1),
  ('AIR-001',  'MAT-004', 1), ('AIR-001',  'MAT-005', 1), ('AIR-001',  'MAT-006', 1),
  ('FUEL-001', 'MAT-007', 1), ('FUEL-001', 'MAT-002', 1), ('FUEL-001', 'MAT-003', 1),
  ('HYD-001',  'MAT-008', 1), ('HYD-001',  'MAT-002', 1), ('HYD-001',  'MAT-003', 1), ('HYD-001', 'MAT-009', 1);

INSERT INTO material_prices (material_id, supplier_id, price_minor, effective_date) VALUES
  ('MAT-001', 'SUP-001', 12000, '2026-11-01'),
  ('MAT-002', 'SUP-002', 3500,  '2026-11-01'),
  ('MAT-003', 'SUP-003', 18000, '2026-11-01'),
  ('MAT-004', 'SUP-001', 15000, '2026-11-01'),
  ('MAT-005', 'SUP-003', 9000,  '2026-11-01'),
  ('MAT-006', 'SUP-002', 4000,  '2026-11-01'),
  ('MAT-007', 'SUP-001', 14000, '2026-11-01'),
  ('MAT-008', 'SUP-001', 30000, '2026-11-01'),
  ('MAT-009', 'SUP-003', 22000, '2026-11-01');

-- Akun demo, password semuanya: panata123 (ganti sebelum dipakai di luar demo)
-- admin = semua akses; pengadaan = PR/PO/tagihan; gudang = terima barang, produksi, kirim, lembur, SDM;
-- manajer = memantau semua halaman, mengoperasikan Lembur & SDM dan Komplain
INSERT INTO users (username, password_hash, role, employee_id) VALUES
  ('admin',     'scrypt:32768:8:1$rY04WNX3gEf0b1ok$cc6989a870a30805e24838db998388113bb440cbcbdf3736cfe8cf0fad1eb018444574ad2e9d57c2b28b83df1b8584e717f7c3735d032d5247bb2fafea528edc', 'ADMIN',       NULL),
  ('manajer',   'scrypt:32768:8:1$rY04WNX3gEf0b1ok$cc6989a870a30805e24838db998388113bb440cbcbdf3736cfe8cf0fad1eb018444574ad2e9d57c2b28b83df1b8584e717f7c3735d032d5247bb2fafea528edc', 'MANAGER',     NULL),
  ('pengadaan', 'scrypt:32768:8:1$rY04WNX3gEf0b1ok$cc6989a870a30805e24838db998388113bb440cbcbdf3736cfe8cf0fad1eb018444574ad2e9d57c2b28b83df1b8584e717f7c3735d032d5247bb2fafea528edc', 'PROCUREMENT', 'EMP-003'),
  ('gudang',    'scrypt:32768:8:1$rY04WNX3gEf0b1ok$cc6989a870a30805e24838db998388113bb440cbcbdf3736cfe8cf0fad1eb018444574ad2e9d57c2b28b83df1b8584e717f7c3735d032d5247bb2fafea528edc', 'WAREHOUSE',   'EMP-004');
