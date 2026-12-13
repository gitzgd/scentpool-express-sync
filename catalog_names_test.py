"""Only reviewed, shared checkout codes get live display names."""
import tempfile
import zipfile
from pathlib import Path

import server
from bounded_exports import prepare_export
from database import Database
from fulfillment_profiles_test import book, configure, order
from fulfillment_reports import export_report, read_report
from fulfillment_reports_test import RANGE, shipment
from inventory_integration import shipment_state
from special_shipments_test import seed


def main():
    with tempfile.TemporaryDirectory() as directory:
        db = Database(str(Path(directory) / "synthetic.db"))
        users = seed(db)
        configure(db, users)
        admin, store = users["admin"], users["store"]
        row, _ = shipment(db, users, "ORIGINAL", special=True)
        pending = order(db, users, "WAIT")
        returned = db.create_return_order(store, {"tracking_no": "LOCAL-RETURN", "items": [
            {"barcode": "DEMO-PRODUCT", "quantity": 1}]})
        original = "演示香包"
        current = "新名称 · 合成测试"
        report = lambda q="": read_report(db, store, {**RANGE, "q": q})
        before = report()["summary"]
        with db.connect() as c:
            # Simulate an existing database with history but no reviewed scope.
            c.execute("DROP TABLE catalog_display_codes")
            c.execute("UPDATE products SET name=? WHERE barcode='DEMO-PRODUCT'", (current,))
        db.initialize(production=True, product_file="/nonexistent/synthetic.xlsx", admin_password="local-demo-only-2026")
        assert report()["rows"] and not report(current)["rows"]
        assert original in db.get_shipment(row["id"], store)["item_summary"]
        with db.connect() as c:
            c.execute("INSERT INTO catalog_display_codes VALUES ('DEMO-PRODUCT')")
            c.execute("UPDATE products SET status='停用' WHERE barcode='DEMO-PRODUCT'")
            # A colliding material code must not pick up a product name.
            c.execute("UPDATE shipment_items SET product_barcode='DEMO-PRODUCT' WHERE item_kind='material'")
            cursor = c.execute("SELECT MAX(cursor) FROM inventory_events").fetchone()[0]
        assert report()["summary"] == before
        for name in (original, current):
            result = report(name)
            assert len(result["rows"]) == 1 and result["rows"][0]["product_name"] == current
            assert result["rows"][0]["name_changed"] and result["summary"]["product_quantity"] == 3
            query = {"q": "商品：" + name}
            assert len(db.list_shipments(store, query)) == 2
            assert not db.list_shipments(users["other"], query)
            assert db.list_return_orders(store, query)[0]["items"][0]["product_name"] == current
            assert not db.list_return_orders(users["other"], query)
        assert not db.list_shipments(admin, {"q": "商品:%"})
        assert not db.list_shipments(admin, {"q": "DEMO-PRODUCT"})
        assert "合成包装物料" in db.get_shipment(row["id"], store)["item_summary"]
        with db.connect_readonly() as c:
            assert c.execute("SELECT MAX(cursor) FROM inventory_events").fetchone()[0] == cursor
            assert c.execute("SELECT product_name FROM return_items WHERE return_order_id=?", (returned["id"],)).fetchone()[0] == original
            raw = c.execute("SELECT * FROM shipments WHERE id=?", (row["id"],)).fetchone()
            assert shipment_state(c, raw)["items"][0]["name"] == original
        for ext in ("csv", "xlsx"):
            with tempfile.TemporaryDirectory() as tmp:
                output, _, count = prepare_export(db, admin, {"q": "商品:" + current}, tmp, ext,
                    headers=server.EXPORT_HEADERS, widths=server.EXPORT_COLUMN_WIDTHS,
                    row_builder=server.export_rows, template_builder=server.build_table_xlsx, cell_builder=server.xlsx_cell)
                assert count == 2
                if ext == "csv":
                    data = output.read_text(encoding="utf-8-sig")
                else:
                    with zipfile.ZipFile(output) as z:
                        data = z.read("xl/worksheets/sheet1.xml").decode()
                assert current in data and original not in data
        output, _ = export_report(db, store, {**RANGE, "q": current}, directory)
        with zipfile.ZipFile(output) as z:
            for n in (2, 3):
                assert current in z.read(f"xl/worksheets/sheet{n}.xml").decode()
        book(db, users, pending)
        assert db.claim_next_shipping_job()["items"][0]["product_name"] == original
        with db.connect() as c:
            c.execute("UPDATE products SET name='  ' WHERE barcode='DEMO-PRODUCT'")
        assert report(original)["rows"][0]["product_name"] == original
        db.delete_product("DEMO-PRODUCT")
        db.upsert_product({"barcode": "DEMO-PRODUCT", "name": "未核对的复用码", "category": "合成"})
        assert original in db.get_shipment(row["id"], admin)["item_summary"]
        assert not report("未核对")["rows"]
    print("catalog display tests passed")


if __name__ == "__main__":
    main()
