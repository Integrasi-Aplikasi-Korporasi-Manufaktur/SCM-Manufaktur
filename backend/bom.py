def material_needs(bom_rows, quantity):
    """Hitung kebutuhan bahan untuk `quantity` unit produk (Tabel 2.1 proposal).

    bom_rows: baris BOM + stok, berisi material_id, name, unit, qty_per_unit,
    stock, allocated_stock, min_stock.
    usulan beli = maks(0, kebutuhan + stok minimum - stok tersedia),
    stok tersedia = stok - stok yang sudah dialokasikan ke pesanan lain.
    """
    result = []
    for row in bom_rows:
        need = row["qty_per_unit"] * quantity
        available = row["stock"] - row["allocated_stock"]
        result.append({
            "material_id": row["material_id"],
            "name": row["name"],
            "unit": row["unit"],
            "need": need,
            "available": available,
            "shortage": max(0, need - available),
            "suggested_purchase": max(0, need + row["min_stock"] - available),
        })
    return result
