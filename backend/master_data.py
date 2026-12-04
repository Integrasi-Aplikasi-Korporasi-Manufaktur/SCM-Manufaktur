"""Master data SCM: supplier, bahan baku + harga, produk (katalog yang dibaca CRM).

Stok tidak bisa diubah di sini: stok hanya berubah lewat goods receipt, produksi, dan pengiriman.
shortcut: BOM hanya bisa dilihat; mengubah BOM saat ada pesanan yang sudah dialokasikan akan membuat
alokasi tidak cocok, jadi BOM diubah lewat database/seed.sql sampai ada aturan versi BOM.
"""
import re
from datetime import date

import pymysql

from backend.db import transaction
from backend.procurement import FlowError

CODE = re.compile(r"[A-Z]{2,5}-\d{3}")
CATEGORIES = ("AIR", "OIL", "FUEL", "HYDRAULIC")


def _code(value, example):
    value = (value or "").strip().upper()
    if not CODE.fullmatch(value):
        raise FlowError(f"Kode harus seperti {example}")
    return value


def _text(value, label, max_len, required=True):
    value = (value or "").strip()
    if (required and not value) or len(value) > max_len:
        raise FlowError(f"{label} wajib diisi (maks {max_len} karakter)" if required else f"{label} maks {max_len} karakter")
    return value or None


def _number(value, label, integer=False):
    try:
        n = int(value) if integer else float(value)
    except (TypeError, ValueError):
        n = -1
    if n < 0:
        raise FlowError(f"{label} harus angka ≥ 0")
    return n


def _insert(sql, args, what):
    try:
        with transaction() as cur:
            cur.execute(sql, args)
    except pymysql.err.IntegrityError:
        raise FlowError(f"{what} sudah ada atau rujukannya tidak valid") from None
    return True


def add_supplier(f):
    return _insert("INSERT INTO suppliers (id, name, phone, address) VALUES (%s, %s, %s, %s)",
                   (_code(f.get("id"), "SUP-004"), _text(f.get("name"), "Nama", 100),
                    _text(f.get("phone"), "Telepon", 30, False), _text(f.get("address"), "Alamat", 255, False)),
                   "Supplier")


def add_material(f):
    return _insert("INSERT INTO raw_materials (id, name, unit, min_stock) VALUES (%s, %s, %s, %s)",
                   (_code(f.get("id"), "MAT-010"), _text(f.get("name"), "Nama", 100),
                    _text(f.get("unit"), "Satuan", 20), _number(f.get("min_stock"), "Stok minimum")), "Bahan")


def add_product(f):
    if f.get("category") not in CATEGORIES:
        raise FlowError("Kategori tidak dikenal")
    return _insert("INSERT INTO products (id, name, category, price) VALUES (%s, %s, %s, %s)",
                   (_code(f.get("id"), "OIL-002"), _text(f.get("name"), "Nama", 100), f["category"],
                    _number(f.get("price"), "Harga jual")), "Produk")


def add_price(f):
    """Harga baru tidak menimpa yang lama; PO dan biaya produksi memakai harga terbaru."""
    return _insert("INSERT INTO material_prices (material_id, supplier_id, price_minor, effective_date)"
                   " VALUES (%s, %s, %s, %s)",
                   (f.get("material_id"), f.get("supplier_id"),
                    _number(f.get("price_minor"), "Harga", integer=True), date.today()), "Harga")


def update(table, row_id, column, value):
    """Ubah satu kolom yang memang boleh diubah dari halaman master data."""
    editable = {("raw_materials", "min_stock"): lambda v: _number(v, "Stok minimum"),
                ("products", "price"): lambda v: _number(v, "Harga jual"),
                ("products", "is_active"): lambda v: v == "1",
                ("suppliers", "is_active"): lambda v: v == "1"}
    parse = editable.get((table, column))
    if not parse:
        raise FlowError("Kolom ini tidak bisa diubah")
    with transaction() as cur:
        cur.execute(f"UPDATE {table} SET {column} = %s WHERE id = %s", (parse(value), row_id))
        if cur.rowcount == 0 and not _exists(cur, table, row_id):
            raise LookupError(row_id)
    return True


def _exists(cur, table, row_id):
    cur.execute(f"SELECT 1 FROM {table} WHERE id = %s", (row_id,))
    return cur.fetchone() is not None
