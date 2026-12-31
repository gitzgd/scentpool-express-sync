"""Loopback-only integration fixture. Temporary DB, synthetic labels, no external IO.

This runner is NOT imported by production. It does not implement a production
carrier: its small worker only completes the existing queue with synthetic data.
The token is random, local-only, in a 0600 file inside a 0700 temporary directory.
"""
import argparse
import json
import os
import secrets
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from database import Database
from fulfillment_profiles_test import configure, order, book
from special_shipments_test import seed


def external_io_guard(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system"}:
        raise RuntimeError("Local integration fixture blocks external IO")


def sample_payload(reference="00000000-0000-4000-8000-000000000101"):
    return {"reference": reference, "purpose": "store_restock",
            "owner": {"kind": "store", "external_id": "demo-store", "name": "合成门店甲"},
            "recipient": {"name": "合成收件人", "phone": "13800000000", "address": "本地联调地址，禁止真实寄送"},
            "items": [{"barcode": "DEMO-PRODUCT", "quantity": 2}], "note": "仅本地合成联调"}


def complete_one(db):
    job = db.claim_next_shipping_job()
    if not job:
        return False
    db.complete_shipping_job(job["batch_item_id"], {
        "success": True, "tracking_no": f"LOCAL-DEMO-{job['id']}-{job['batch_item_id']}",
        "task_id": f"DEMO-TASK-{job['batch_item_id']}", "carrier_order_no": f"DEMO-ORDER-{job['batch_item_id']}",
        "label_url": "https://api.kuaidi100.com/synthetic-never-fetch.pdf",
        "print_status": "待打印", "print_type": "PDF", "raw": "{}"}, expected_attempt=job["booking_attempt"])
    return True


def synthetic_pdf(_rows, directory):
    from pypdf import PdfWriter
    target = Path(directory) / "synthetic-label.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=216, height=369)
    writer.add_metadata({"/Title": "SYNTHETIC ONLY - DO NOT SHIP"})
    with target.open("wb") as stream:
        writer.write(stream)
    target.chmod(0o600)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8891)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    # Guard applies before fixture initialization, imports and serving. No real
    # worker, tracking scheduler or production DB option exists.
    sys.addaudithook(external_io_guard)
    os.environ["SCENTPOOL_TRACKING_AUTO"] = "0"
    os.environ["SCENTPOOL_KUAIDI100_LABEL_ENABLED"] = "0"
    os.environ["SCENTPOOL_SESSION_SECURE"] = "0"
    os.environ["SCENTPOOL_INVENTORY_TOKEN"] = secrets.token_hex(32)
    os.environ["SCENTPOOL_INVENTORY_READ_ONLY"] = "0"
    import server
    with tempfile.TemporaryDirectory(prefix="inventory-integration-demo-") as directory:
        root = Path(directory)
        root.chmod(0o700)
        db = Database(str(root / "synthetic.db"))
        users = seed(db)
        configure(db, users)
        examples = []
        for index, profile in enumerate(("banna", "kunming", "kunming_sf"), 1):
            row = order(db, users, f"INVENTORY-E2E-{index}")
            book(db, users, row, "kunming" if profile == "banna" else profile)
            complete_one(db)
            if profile == "banna":
                from fulfillment_profiles_test import historical_banna
                historical_banna(db, row["id"])
            examples.append({"id": row["id"], "profile_id": profile})
        # One explicit reference-only fixture. No historical production import.
        with db.connect() as conn:
            conn.execute("INSERT INTO inventory_historical VALUES(?)", (examples[0]["id"],))
        server.DB = db
        server.build_batch_label_pdf_file = synthetic_pdf
        import inventory_integration as integration
        inventory_examples = []
        for n in range(12):
            db.upsert_product({"barcode": f"UI-DEMO-{n}", "name": "合成多商品及长名称界面验证" * 4 + str(n), "category": "合成商品", "price": "1.00"})
        for index in range(3):
            payload = sample_payload(str(uuid.uuid4()))
            if index == 1:
                payload.update(purpose="channel",owner={"kind":"channel","external_id":"synthetic","name":"合成渠道"})
            payload["recipient"]["address"] = "仅限本地合成地址、禁止真实寄送。" * 20
            payload["items"] = [{"barcode": f"UI-DEMO-{n}", "quantity": n+1} for n in range(12)]
            row = integration.create_dispatch(db, payload)
            profile = next(p for p in integration.catalog(db)["profiles"] if p["id"] == "kunming")
            integration.book_dispatch(db, row["id"], {"profile_id": "kunming", "profile_revision": profile["revision"], "request_key": str(uuid.uuid4())})
            complete_one(db)
            if index == 2:
                db.mark_booking_cancelled(row["id"])
            inventory_examples.append(row["id"])
        order(db, users, "DEMO-MIX")
        extra = sample_payload(str(uuid.uuid4()))
        extra.update(purpose="channel",owner={"kind":"channel","external_id":"synthetic","name":"合成渠道"})
        integration.create_dispatch(db, extra)
        driver_samples = []
        for n in range(3):
            task = sample_payload(str(uuid.uuid4()))
            task["owner"].update(name="翠湖店", external_id=str(users["store"]["store_id"]))
            task["note"] = f"DEMO-KM-{n}-" + "X"*40
            task["recipient"]["address"] = "合成测试地址，禁止寄送。" * 10
            task["items"] = [{"barcode": f"UI-DEMO-{i}", "quantity": 3} for i in range(3)]
            integration.create_plan(db, dict(task, store_code="kunming", recipient=dict(name="", phone="", address="")))
            if n:
                driver_samples.append(integration.create_dispatch(db, task)["id"])
        class SyntheticCancelClient:
            key = secret = endpoint = ""
            def cancel_label(self, booking, _settings, _reason):
                if booking["id"] == inventory_examples[1]:
                    return {"success": False, "rejected": True, "error": "合成平台拒绝取消，原面单仍保留。"}
                return {"success": True, "code": "200"}
        server.Kuaidi100LabelClient.from_env = staticmethod(lambda: SyntheticCancelClient())
        class Handler(server.Handler):
            def log_message(self, *_args):
                pass
            def route_api(self, path, query):
                current = urlsplit(self.path).path
                allowed = current.startswith(("/api/inventory/v1/", "/api/admin/inventory-tasks/")) or current in {"/api/login", "/api/me", "/api/logout"}
                cancel_id = current.split("/")[3] if current.startswith("/api/shipments/") and current.endswith("/label/cancel") else ""
                allowed = allowed or (cancel_id.isdigit() and int(cancel_id) in inventory_examples)
                allowed = allowed or (self.command == "GET" and current in {"/api/shipments", "/api/shipments/summary",
                    "/api/admin/shipping-settings", "/api/admin/task-alerts", "/api/stores", "/api/products"})
                allowed = allowed or current == "/api/admin/shipping-batches/preview"
                if not allowed:
                    self.error_json("Local fixture exposes only inventory and synthetic headquarters task routes", 404)
                    return
                super().route_api(path, query)
        base = f"http://127.0.0.1:{args.port}/api/inventory/v1"
        token_file = root / "token"
        token_file.write_text(os.environ["SCENTPOOL_INVENTORY_TOKEN"])
        token_file.chmod(0o600)
        sample = root / "sample-dispatch.json"
        sample.write_text(json.dumps(sample_payload(), ensure_ascii=False, indent=2))
        sample.chmod(0o600)
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps({"base_url": base, "token_file": str(token_file),
            "sample_payload_file": str(sample), "database": str(root / "synthetic.db"),
            "synthetic_shipped_samples": examples, "production_ready": False,
            "inventory_task_samples": inventory_examples, "driver_samples": driver_samples,
            "behavior": "book queues real local DB job, synthetic worker succeeds; PDF is blank synthetic only"}, indent=2))
        manifest.chmod(0o600)
        stop = threading.Event()
        def worker():
            while not stop.wait(0.25):
                try:
                    complete_one(db)
                except Exception:
                    print("Synthetic worker failed; inspect fixture before continuing", flush=True)
                    stop.set()
        httpd = server.FixedThreadPoolHTTPServer(("127.0.0.1", args.port), Handler, 8)
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        print(json.dumps({"base_url": base, "manifest": str(manifest), "synthetic_only": True}), flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            thread.join(timeout=5)
            httpd.server_close()


if __name__ == "__main__":
    main()
