from backend.bom import material_needs


def row(material_id, stock, min_stock, allocated=0, per_unit=1):
    return {"material_id": material_id, "name": material_id, "unit": "pcs", "qty_per_unit": per_unit,
            "stock": stock, "allocated_stock": allocated, "min_stock": min_stock}


def test_tabel_2_1_proposal_100_filter_oli():
    needs = {n["material_id"]: n for n in material_needs(
        [row("media", 60, 20), row("gasket", 150, 30), row("rumah", 120, 20)], 100)}
    assert needs["media"]["shortage"] == 40 and needs["media"]["suggested_purchase"] == 60
    assert needs["gasket"]["shortage"] == 0 and needs["gasket"]["suggested_purchase"] == 0
    assert needs["rumah"]["shortage"] == 0 and needs["rumah"]["suggested_purchase"] == 0


def test_stok_yang_sudah_dialokasikan_tidak_dipakai_lagi():
    (n,) = material_needs([row("gasket", 150, 30, allocated=100)], 100)
    assert n["available"] == 50 and n["shortage"] == 50 and n["suggested_purchase"] == 80


def test_qty_per_unit_lebih_dari_satu():
    (n,) = material_needs([row("seal", 100, 0, per_unit=2)], 60)
    assert n["need"] == 120 and n["shortage"] == 20
