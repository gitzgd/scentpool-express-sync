"""Synthetic integration regression; never starts provider workers or uses real data."""
import copy
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import inventory_integration as api
from database import AppError, Database
from fulfillment_profiles_test import configure, order
from inventory_integration_demo import sample_payload, synthetic_pdf
from special_shipments_test import seed


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="inventory-test-")
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(str(Path(self.tmp.name) / "synthetic.db"))
        self.users = seed(self.db)
        configure(self.db, self.users)

    def create(self):
        payload = sample_payload(str(uuid.uuid4()))
        return api.create_dispatch(self.db, payload), payload

    def booking(self, sid, profile="kunming"):
        p = next(p for p in api.catalog(self.db)["profiles"] if p["id"] == profile)
        body = dict(profile_id=profile, profile_revision=p["revision"], request_key=str(uuid.uuid4()))
        return api.book_dispatch(self.db, sid, body), body

    def fail_job(self, job):
        return self.db.complete_shipping_job(job["batch_item_id"], {"success": False, "error": "SYNTHETIC"}, expected_attempt=job["booking_attempt"])

    def succeed(self, job):
        return self.db.complete_shipping_job(job["batch_item_id"], {"success": True,
            "tracking_no": "SYNTHETIC-"+str(job["batch_item_id"]), "task_id": "TASK-"+str(job["batch_item_id"]),
            "print_status": "待打印", "print_type": "PDF",
            "label_url": "https://api.kuaidi100.com/synthetic.pdf"}, expected_attempt=job["booking_attempt"])

    def error(self, status, call):
        with self.assertRaises(AppError) as context:
            call()
        self.assertEqual(context.exception.status, status)

    def next_page(self, page, db=None):
        return api.read_events(db or self.db, str(page["next_cursor"]), "100", page["stream_id"], page["next_checkpoint"])

    def test_plan_upgrade_backup(self):
        import gzip
        from inventory_backup import before_plans, verify_counts
        self.create()
        with self.db.connect() as conn:
            conn.execute("DROP TABLE inventory_plans")
        baseline = before_plans(self.db)
        self.assertEqual(baseline['inventory_dispatches'], 1)
        archive, = Path(self.tmp.name).glob('before-plans-*/*.gz')
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        restored = Path(self.tmp.name) / 'restored.db'
        restored.write_bytes(gzip.decompress(archive.read_bytes()))
        self.assertEqual(sqlite3.connect(restored).execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.db.initialize("/nonexistent", production=True, admin_password="local-demo-only-2026")
        verify_counts(self.db, baseline)
        self.assertIsNone(before_plans(self.db))
        with self.assertRaises(RuntimeError):
            verify_counts(self.db, dict(baseline, shipments=baseline['shipments']+1))

    def test_auth_separation(self):
        token = "x"*64
        headers = Message()
        with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_TOKEN": token, "SCENTPOOL_AUDIT_TOKEN": "y"*64}):
            self.error(401, lambda: api.authorize(headers))
            headers["Authorization"] = "Bearer "+"y"*64
            self.error(401, lambda: api.authorize(headers))
            del headers["Authorization"]
            headers["Authorization"] = "Bearer "+token
            api.authorize(headers)
            headers["Authorization"] = "Bearer "+token
            self.error(401, lambda: api.authorize(headers))
        with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_TOKEN": "y"*64, "SCENTPOOL_AUDIT_TOKEN": "y"*64}):
            self.error(503, lambda: api.authorize(headers))

    def test_parallel_create_conflicts_and_no_cross_owner(self):
        payload = sample_payload(str(uuid.uuid4()))
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: api.create_dispatch(self.db, payload), range(8)))
        sid = rows[0]["id"]
        self.assertEqual({r["id"] for r in rows}, {sid})
        changed = copy.deepcopy(payload); changed["owner"]["external_id"] = "different"
        self.error(409, lambda: api.create_dispatch(self.db, changed))
        for user in (self.users["store"], self.users["other"], self.users["team"]):
            self.assertEqual(self.db.list_shipments(user, {"id": sid}), [])
        for user in (self.users["store"], self.users["other"], self.users["team"]):
            self.error(404, lambda: self.db.get_shipment(sid, user))
        self.assertEqual(self.db.get_shipment(sid, self.users["admin"])["id"], sid)
        with self.db.connect_readonly() as conn:
            service = conn.execute("SELECT id,active FROM stores WHERE name LIKE '库存系统专用-%'").fetchone()
            self.assertEqual(service["active"], 0)
            principal = conn.execute("SELECT active,role FROM users WHERE store_id=?", (service["id"],)).fetchone()
            self.assertEqual(tuple(principal), (0, "staff"))
        self.assertNotIn(service["id"], [s["id"] for s in self.db.list_stores(include_inactive=True)])

    def test_hq_mixed_batch_and_physical_handoff(self):
        admin = self.users["admin"]
        restock, payload = self.create()
        sid = restock["id"]
        payload.update(reference=str(uuid.uuid4()), purpose="channel")
        payload["owner"]["kind"] = "channel"
        channel = api.create_dispatch(self.db, payload)
        ordinary = order(self.db, self.users, "DEMO")
        self.assertIsNone(self.db.claim_next_shipping_job())
        self.assertEqual(len(self.db.list_shipments(admin, {"shipment_group":"inventory"})), 2)
        self.assertFalse(self.db.list_shipments(admin, {"shipment_type":"legacy"}))
        self.assertFalse(self.db.list_shipments(self.users["store"], {"shipment_group":"inventory"}))
        self.error(404, lambda: self.db.delete_shipment(sid, admin))
        self.error(409, lambda: self.db.update_shipment(sid, {"status":"已发货"}))
        self.error(409, lambda: self.db.update_shipment_items(sid, admin, payload))
        self.error(409, lambda: api.confirm_physical(self.db, sid, admin, self.db.get_shipment(sid,admin)["label_version"]))
        selected = [{"id":x["id"]} for x in (restock,channel,ordinary)]
        self.error(409, lambda: self.db.preview_shipping_batch(admin, {}, profile_id="banna"))
        preview = self.db.preview_shipping_batch(admin, {}, profile_id="kunming")
        self.error(409, lambda: self.db.create_shipping_batch(admin, selected, {}, profile_id="banna",
            preview_fingerprint=preview["preview_fingerprint"]))
        self.assertEqual(preview["eligible_count"], 3)
        self.assertEqual(preview["type_counts"]["inventory_channel"], 1)
        self.db.create_shipping_batch(admin, selected, {}, profile_id="kunming", preview_fingerprint=preview["preview_fingerprint"])
        for _ in selected:
            self.succeed(self.db.claim_next_shipping_job())
        self.assertEqual(len(self.db.batch_print_shipments([x["id"] for x in selected])), 3)
        self.db.mark_labels_printed([x["id"] for x in selected])
        self.assertEqual(api.get_dispatch(self.db,sid)["physical_shipped_at"], "")
        self.assertEqual(len(self.db.list_shipments(admin, {"handoff":"pending"})), 2)
        version = self.db.get_shipment(sid, admin)["label_version"]
        self.error(403, lambda: api.confirm_physical(self.db,sid,self.users["store"],version))
        self.error(409, lambda: api.confirm_physical(self.db,sid,admin,"stale"))
        api.begin_cancel(self.db,sid,version)
        self.error(409, lambda: api.confirm_physical(self.db,sid,admin,version))
        api.cancel_rejected(self.db,sid,version)
        before = api.read_events(self.db,"0","100")
        with ThreadPoolExecutor(max_workers=4) as pool:
            confirmations = list(pool.map(lambda _: api.confirm_physical(self.db,sid,admin,version),range(5)))
        events = self.next_page(before)["events"]
        self.assertEqual(len(events), 1)
        stamp = api.get_dispatch(self.db,sid)["physical_shipped_at"]
        self.assertTrue(stamp.endswith("+08:00"))
        self.assertEqual({x["physical_shipped_at"] for x in confirmations}, {stamp})
        self.assertEqual(events[0]["shipment"]["physical_shipped_at"], stamp)
        self.assertEqual(len(self.db.list_shipments(admin, {"handoff":"pending"})), 1)
        self.error(409, lambda: self.db.booking_for_cancel(sid))
        self.error(409, lambda: self.db.mark_booking_cancelled(sid))
        self.error(409, lambda: api.begin_cancel(self.db,sid,version))
        with self.assertRaises(sqlite3.IntegrityError), self.db.connect() as conn:
            conn.execute("DELETE FROM inventory_handoffs")

    def local_plan(self, code="kunming", owner="翠湖店"):
        shipping = sample_payload(str(uuid.uuid4()))
        shipping["owner"].update(name=owner, external_id=str(self.users["store"]["store_id"]))
        shipping["note"] = "WW-SYNTHETIC"
        plan = dict(shipping, store_code=code, recipient=dict(name="", phone="", address=""))
        return shipping, plan

    def test_plan_release_rollback_and_tombstone(self):
        admin = self.users["admin"]
        dispatch, plan = self.local_plan()
        ref = plan["reference"]
        first = api.create_plan(self.db, plan)
        self.assertEqual(first, {"reference": ref, "status": "备货中"})
        self.assertEqual(api.create_plan(self.db, plan), first)
        self.error(409, lambda: api.create_plan(self.db, dict(plan, note="changed")))
        page = lambda u, **f: self.db.list_shipments_page(u, f, page=1, page_size=5)
        self.assertEqual(page(self.users["store"])["inventory_plans"], {})
        self.assertEqual(page(admin, shipment_type="inventory_channel")["inventory_plans"], {})
        self.assertEqual(page(admin, status="已发货")["inventory_plans"], {})
        data = page(admin, shipment_group="inventory", q="WW-SYNTHETIC")
        self.assertFalse(data["shipments"])
        self.assertEqual(data["inventory_plans"]["rows"][0]["quantity"], 2)
        self.assertNotIn("recipient", json.dumps(data["inventory_plans"]))
        self.assertFalse(api.read_events(self.db, "0", "100")["events"])
        self.assertEqual(self.db.preview_shipping_batch(admin, {}, profile_id="kunming_sf")["eligible_count"], 0)
        for changed in [dict(owner=dict(dispatch["owner"], name="changed")), dict(note="changed"),
                        dict(items=[dict(barcode="DEMO-PRODUCT", quantity=3)]),
                        dict(items=[dict(barcode="other", quantity=1)])]:
            self.error(409, lambda: api.create_dispatch(self.db, {**dispatch, **changed}))
        with patch.object(self.db, "_resolve_items", side_effect=AppError("expected")):
            self.error(400, lambda: api.create_dispatch(self.db, dispatch))
        self.assertEqual(api.create_plan(self.db, plan), first)
        dispatch["items"] = [dict(barcode="DEMO-PRODUCT", quantity=1)]
        actual = api.create_dispatch(self.db, dispatch)
        self.assertEqual(api.create_dispatch(self.db, dispatch), actual)
        self.assertEqual(api.create_plan(self.db, plan)["status"], "已转单")
        self.error(409, lambda: api.cancel_plan(self.db, ref, {}))
        self.assertFalse(page(admin)["inventory_plans"])
        self.assertEqual(len(page(admin, q="WW-SYNTHETIC")["shipments"]), 1)
        for late in (True, False):
            dispatch, plan = self.local_plan()
            if not late:
                api.create_plan(self.db, plan)
            for _ in range(2):
                self.assertEqual(api.cancel_plan(self.db, plan["reference"], {})["status"], "已取消")
            self.assertEqual(api.create_plan(self.db, plan)["status"], "已取消")
            self.error(409, lambda: api.create_dispatch(self.db, dispatch))
        self.assertFalse(page(admin)["inventory_plans"])

    def test_driver_delivery_receipt_and_tracking_exclusion(self):
        from tracking_queue import TrackingQueue
        admin = self.users["admin"]
        dispatch, plan = self.local_plan()
        api.create_plan(self.db, plan)
        sid = api.create_dispatch(self.db, dispatch)["id"]
        body = dict(reference=dispatch["reference"], tracking_no="LOCAL-123")
        self.assertTrue(api.admin_task(self.db, sid, admin)["can_huolala"])
        preview = self.db.preview_shipping_batch(admin, {}, profile_id="kunming_sf")
        self.assertTrue(preview["eligible"][0]["can_huolala"])
        self.error(403, lambda: api.confirm_huolala(self.db, sid, self.users["store"], body))
        self.error(403, lambda: api.confirm_huolala(self.db, sid, dict(admin, inventory_service=True), body))
        self.error(409, lambda: api.receive_huolala(self.db, sid, body))
        self.error(409, lambda: api.confirm_huolala(self.db, sid, admin, dict(body, reference=str(uuid.uuid4()))))
        self.error(400, lambda: api.confirm_huolala(self.db, sid, admin, dict(body, tracking_no=" ")))
        before = api.read_events(self.db, "0", "100")
        with ThreadPoolExecutor(max_workers=4) as pool:
            sent = list(pool.map(lambda _: api.confirm_huolala(self.db, sid, admin, body), range(5)))
        self.assertEqual(len({r["physical_shipped_at"] for r in sent}), 1)
        state = self.next_page(before)["events"][0]["shipment"]
        for k, v in dict(profile_id="huolala", channel="kunming", status="已发货", booking_status="已出单",
                         tracking_no=body["tracking_no"], tracking_status="待门店收货", express_company="货拉拉",
                         physical_shipped_at=sent[0]["physical_shipped_at"]).items():
            self.assertEqual(state[k], v)
        self.assertFalse(api.get_dispatch(self.db, sid)["label_available"])
        self.assertFalse(api.admin_task(self.db, sid, admin)["can_huolala"])
        self.error(409, lambda: self.db.create_shipping_batch(admin,[dict(id=sid)],{},profile_id="kunming_sf",
                                                            preview_fingerprint=preview["preview_fingerprint"]))
        self.error(409, lambda: self.booking(sid))
        self.error(409, lambda: self.db.booking_for_cancel(sid))
        self.error(409, lambda: self.db.mark_booking_cancelled(sid))
        self.error(409, lambda: api.confirm_huolala(self.db, sid, admin, dict(body, tracking_no="other")))
        self.error(409, lambda: api.receive_huolala(self.db, sid, dict(body, tracking_no="other")))
        self.assertEqual(self.db.tracking_candidate_count(), 0)
        self.assertFalse(self.db.tracking_candidates())
        q = TrackingQueue(self.db)
        self.assertEqual(q.request(admin, "shipment")["total"], 0)
        self.error(409, lambda: q.request(admin, "shipment", sid))
        self.error(409, lambda: self.db.apply_tracking_result(sid, {"is_signed":True}))
        with self.db.connect() as conn:
            q.schedule(conn, {"shipment":1})
            self.assertFalse(conn.execute("SELECT 1 FROM tracking_jobs").fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM inventory_handoffs").fetchone()[0], 1)
        self.db.initialize("/nonexistent", production=True, admin_password="local-demo-only-2026")
        for _ in range(2):
            self.assertEqual(api.receive_huolala(self.db, sid, body), {"id":sid,"reference":body["reference"],"status":"已签收"})
        after = api.get_dispatch(self.db, sid)
        self.assertEqual(after["status"], "已签收")
        self.assertEqual(after["tracking_status"], "已收货")
        self.assertEqual(after["physical_shipped_at"], sent[0]["physical_shipped_at"])
        self.assertEqual(self.next_page(before)["events"][0]["shipment"]["tracking_status"], "已收货")

    def test_driver_old_store_name(self):
        dispatch, plan = self.local_plan("kunming", "昆明店")
        api.create_plan(self.db, plan)
        sid = api.create_dispatch(self.db, dispatch)["id"]
        self.assertTrue(api.admin_task(self.db, sid, self.users["admin"])["can_huolala"])

    def test_driver_only_kunming_and_never_after_booking(self):
        admin = self.users["admin"]
        for code, name, booked in (("other", "昆明店", False), ("kunming", "其他店", False),
                                   ("kunming", "昆明店", True), ("", "昆明店", False)):
            dispatch, plan = self.local_plan(code, name)
            if code:
                api.create_plan(self.db, plan)
            sid = api.create_dispatch(self.db, dispatch)["id"]
            body = dict(reference=dispatch["reference"], tracking_no="LOCAL-123")
            if booked:
                self.booking(sid)
            self.assertFalse(api.admin_task(self.db, sid, admin)["can_huolala"])
            self.error(409, lambda: api.confirm_huolala(self.db, sid, admin, body))
            if booked:
                self.succeed(self.db.claim_next_shipping_job())
                self.error(409, lambda: api.receive_huolala(self.db, sid, dict(body, tracking_no=api.get_dispatch(self.db, sid)["tracking_no"])))
                self.db.mark_booking_cancelled(sid)
                self.error(409, lambda: api.confirm_huolala(self.db, sid, admin, body))

    def test_invalid_create_rolls_back(self):
        initial = api.read_events(self.db, "0", "100")
        for value in (True, 1.5, 0, -1, 100001, "2"):
            payload = sample_payload(str(uuid.uuid4())); payload["items"][0]["quantity"] = value
            self.error(400, lambda: api.create_dispatch(self.db, payload))
        payload = sample_payload(str(uuid.uuid4())); payload["items"][0]["barcode"] = "missing"
        self.error(400, lambda: api.create_dispatch(self.db, payload))
        self.assertEqual(self.next_page(initial)["events"], [])
        with self.db.connect_readonly() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM inventory_dispatches").fetchone()[0], 0)

    def test_global_booking_key_scope_and_immutable_source(self):
        first, _ = self.create(); other, _ = self.create()
        _, body = self.booking(first["id"])
        self.error(409, lambda: api.book_dispatch(self.db, other["id"], body))
        self.error(409, lambda: api.book_dispatch(self.db, first["id"], {**body, "profile_id": "kunming_sf"}))
        with self.assertRaises(sqlite3.IntegrityError), self.db.connect() as conn:
            conn.execute("UPDATE shipments SET inventory_source_kind='express' WHERE id=?", (first["id"],))
        with self.db.connect_readonly() as conn:
            store_id = int(conn.execute("SELECT value FROM inventory_meta WHERE key='store_id'").fetchone()[0])
        self.error(403, lambda: self.db.update_store(store_id, True))

    def test_migration_failure_rolls_back_schema_and_baseline(self):
        legacy = Database(str(Path(self.tmp.name) / "migration-failure.db"))
        with patch.object(api, "migrate", lambda _conn: None):
            seed(legacy)
        with legacy.connect() as conn:
            class FailConnection:
                def execute(self, sql, *args):
                    if "INSERT INTO inventory_meta VALUES('initialized'" in sql:
                        raise RuntimeError("synthetic migration failure")
                    return conn.execute(sql, *args)
            with self.assertRaises(RuntimeError):
                api.migrate(FailConnection())
            self.assertNotIn("inventory_source_kind", {r["name"] for r in conn.execute("PRAGMA table_info(shipments)")})
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_events'").fetchone())
            api.migrate(conn)
        self.assertEqual(api.read_events(legacy, "0", "100")["next_checkpoint"], "")

    def test_bounded_page_load(self):
        for index in range(250):
            order(self.db, self.users, "LOAD-"+str(index))
        started = time.monotonic()
        page = api.read_events(self.db, "0", "100")
        self.assertEqual(len(page["events"]), 100)
        seen = list(page["events"])
        while page["has_more"]:
            page = self.next_page(page); seen.extend(page["events"])
        self.assertEqual(len({e["shipment"]["id"] for e in seen}), 250)
        self.assertLess(time.monotonic()-started, 10)
        with self.db.connect_readonly() as conn:
            plan = " ".join(str(tuple(r)) for r in conn.execute("EXPLAIN QUERY PLAN SELECT * FROM inventory_latest WHERE cursor>100 ORDER BY cursor LIMIT 101"))
        self.assertIn("INDEX", plan.upper())

    def test_parallel_retry_same_identity_and_snapshot(self):
        row, _ = self.create(); sid = row["id"]
        _, body = self.booking(sid)
        first = self.db.claim_next_shipping_job(); self.fail_job(first)
        # Live configuration changes do not overwrite the original authorization snapshot.
        with self.db.connect() as conn:
            conn.execute("UPDATE fulfillment_profiles SET revision=revision+1 WHERE id='kunming'")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: api.book_dispatch(self.db, sid, body), range(8)))
        self.assertEqual({r["batch_id"] for r in results}, {first["batch_id"]})
        retry = self.db.claim_next_shipping_job()
        self.assertEqual(retry["booking_request_id"], first["booking_request_id"])
        self.assertEqual(retry["shipping_settings_snapshot"], first["shipping_settings_snapshot"])
        self.assertIsNone(self.db.claim_next_shipping_job())
        self.assertTrue(self.succeed(first)["ignored"])
        self.succeed(retry)
        self.assertTrue(self.fail_job(retry)["ignored"])
        self.assertEqual(api.get_dispatch(self.db, sid)["booking_status"], "已出单")
        self.error(409, lambda: api.book_dispatch(self.db, sid, {**body, "request_key": str(uuid.uuid4())}))

    def test_cancel_rebook_and_late_results(self):
        row, _ = self.create(); sid = row["id"]
        _, body = self.booking(sid)
        first = self.db.claim_next_shipping_job(); self.succeed(first)
        old_version = self.db.get_shipment(sid, self.users["admin"])["label_version"]
        before = api.read_events(self.db, "0", "100")
        # Failed/unknown external cancellation never calls the local clear method.
        self.assertEqual(api.get_dispatch(self.db, sid)["booking_status"], "已出单")
        self.db.mark_booking_cancelled(sid, expected_request_id=first["booking_request_id"])
        cancelled = self.next_page(before)["events"][-1]["shipment"]
        self.assertEqual((cancelled["status"], cancelled["channel"], cancelled["tracking_no"]), ("待处理", "unknown", ""))
        api.book_dispatch(self.db, sid, body)  # old key is a replay, not a new booking
        self.assertIsNone(self.db.claim_next_shipping_job())
        self.assertTrue(self.succeed(first)["ignored"])
        self.booking(sid, "kunming_sf")
        second = self.db.claim_next_shipping_job()
        self.assertNotEqual(first["booking_request_id"], second["booking_request_id"])
        self.succeed(second)
        self.error(409, lambda: api.confirm_physical(self.db, sid, self.users["admin"], old_version))
        self.error(409, lambda: self.db.mark_booking_cancelled(sid, expected_request_id=first["booking_request_id"]))
        self.assertTrue(self.fail_job(first)["ignored"])
        current = api.get_dispatch(self.db, sid)
        self.assertEqual((current["profile_id"], current["booking_status"]), ("kunming_sf", "已出单"))
        self.assertEqual(current["tracking_status"], "等待揽收")
        with self.db.connect() as conn:
            conn.execute("UPDATE shipments SET tracking_status='运输中' WHERE id=?", (sid,))
        self.assertEqual(api.get_dispatch(self.db, sid)["tracking_status"], "运输中")
        self.assertTrue(self.db.apply_label_print_callback("TASK-"+str(first["batch_item_id"]), "synthetic late callback", {"status":"200"})["ignored"])

    def test_events_transaction_rollback_items_and_delete(self):
        row, payload = self.create(); sid = row["id"]
        page = api.read_events(self.db, "0", "1")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE shipment_items SET quantity=5 WHERE shipment_id=?", (sid,))
            self.assertEqual(self.next_page(page)["events"], [])
            conn.rollback()
        self.assertEqual(self.next_page(page)["events"], [])
        with self.db.connect() as conn:
            conn.execute("UPDATE shipment_items SET quantity=7 WHERE shipment_id=?", (sid,))
        changed = self.next_page(page)
        self.assertEqual(len(changed["events"]), 1)
        self.assertEqual(changed["events"][0]["shipment"]["items"][0]["quantity"], 7)
        with self.db.connect() as conn:
            conn.execute("DELETE FROM shipments WHERE id=?", (sid,))
        event = self.next_page(changed)["events"][0]
        self.assertEqual(event["kind"], "shipment.deleted")
        self.assertEqual(set(event["shipment"]), {"id", "source_ref", "source_kind"})
        self.error(409, lambda: api.create_dispatch(self.db, payload))

    def test_checkpoint_restart_restore_regrowth(self):
        row, _ = self.create()
        initial = api.read_events(self.db, "0", "100")
        backup = str(Path(self.tmp.name) / "backup.db")
        with self.db.connect_readonly() as src, sqlite3.connect(backup) as dst:
            src.backup(dst)
        with self.db.connect() as conn:
            conn.execute("UPDATE shipments SET internal_note='branch one' WHERE id=?", (row["id"],))
        latest = self.next_page(initial)
        self.db.initialize("/nonexistent", production=True, admin_password="local-demo-only-2026")
        self.next_page(latest)  # normal restart retains identity
        restored = Database(backup)
        self.error(409, lambda: self.next_page(latest, restored))
        with restored.connect() as conn:
            for _ in range(10):
                conn.execute("UPDATE shipments SET internal_note='branch two' WHERE id=?", (row["id"],))
        self.error(409, lambda: self.next_page(latest, restored))
        self.next_page(initial, restored)  # common prefix remains valid
        self.error(409, lambda: api.read_events(self.db, str(latest["next_cursor"]), "100"))
        self.error(409, lambda: api.read_events(self.db, "0", "100", str(uuid.uuid4())))

    def test_legacy_migration_reference_only_and_idempotent(self):
        legacy = Database(str(Path(self.tmp.name) / "legacy.db"))
        with patch.object(api, "migrate", lambda _conn: None):
            users = seed(legacy)
            with patch.object(legacy, "get_shipment", return_value={}):
                order(legacy, users, "LEGACY-NOT-EXPORTED")
        legacy.initialize("/nonexistent", production=True, admin_password="local-demo-only-2026")
        page = api.read_events(legacy, "0", "100")
        self.assertEqual(len(page["events"]), 1)
        state = page["events"][0]["shipment"]
        self.assertTrue(state["historical_reference"])
        self.assertTrue(page["events"][0]["historical_snapshot"])
        self.assertEqual(state["business_id"], "EXP-1")
        legacy.initialize("/nonexistent", production=True, admin_password="local-demo-only-2026")
        with legacy.connect_readonly() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM inventory_historical").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.assertRaises(sqlite3.IntegrityError), legacy.connect() as conn:
            conn.execute("DELETE FROM inventory_events")

    def test_product_snapshot_and_disabled_replay(self):
        row, payload = self.create()
        product = dict(name="新合成名称", category="新分类", spec="新规格", status="停用")
        api.put_product(self.db, "DEMO-PRODUCT", product)
        self.assertEqual(api.create_dispatch(self.db, payload)["id"], row["id"])
        self.error(400, lambda: self.create())
        state = api.read_events(self.db, "0", "100")["events"][0]["shipment"]
        self.assertEqual(state["items"][0]["name"], "演示香包")
        with self.db.connect_readonly() as conn:
            self.assertEqual(float(conn.execute("SELECT price FROM products WHERE barcode='DEMO-PRODUCT'").fetchone()[0]), 1.0)

    def test_conflicting_source_is_unknown_and_privacy(self):
        row, _ = self.create(); self.booking(row["id"])
        job = self.db.claim_next_shipping_job(); self.succeed(job)
        with self.db.connect() as conn:
            conn.execute("UPDATE shipping_batch_items SET settings_snapshot_json='{}' WHERE id=?", (job["batch_item_id"],))
        state = api.read_events(self.db, "0", "100")["events"][0]["shipment"]
        self.assertEqual(state["channel"], "unknown")
        forbidden = {"recipient_name", "phone", "address", "label_url", "internal_note", "settings_snapshot_json", "booking_raw", "partner_key"}
        def check(value):
            if isinstance(value, dict):
                self.assertFalse(forbidden.intersection(value))
                for item in value.values(): check(item)
            elif isinstance(value, list):
                for item in value: check(item)
        check(state)

    def test_http_permission_size_semaphore_pdf(self):
        import server
        row, _ = self.create(); sid = row["id"]
        self.booking(sid); job = self.db.claim_next_shipping_job(); self.succeed(job)
        token = "z"*64
        class Handler(server.Handler):
            def log_message(self, *_args): pass
        with patch.object(server, "DB", self.db, create=True), patch.dict(os.environ, {"SCENTPOOL_INVENTORY_TOKEN": token, "SCENTPOOL_AUDIT_TOKEN": "a"*64, "SCENTPOOL_INVENTORY_READ_ONLY": "0"}):
            httpd = server.FixedThreadPoolHTTPServer(("127.0.0.1", 0), Handler, 4)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True); thread.start()
            def request(path, method="GET", body=None, auth=token, extra=None):
                connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
                try:
                    headers = {"Authorization": "Bearer "+auth, "Content-Type": "application/json", **(extra or {})}
                    connection.request(method, path, body=body, headers=headers)
                    response = connection.getresponse()
                    return response.status, response.read()
                finally: connection.close()
            try:
                prefix = api.PREFIX
                with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_READ_ONLY": "1"}):
                    status, content = request(prefix+"/catalog")
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(content)["integration_mode"], "read_only")
                    self.assertEqual(request(prefix+"/dispatches", "POST", b"{}")[0], 503)
                    self.assertEqual(request(prefix+"/products/0001", "PUT", b"{}")[0], 503)
                with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_READ_ONLY": "dispatch_only"}):
                    self.assertEqual(json.loads(request(prefix+"/catalog")[1])["integration_mode"],"dispatch_only")
                    self.assertEqual(request(prefix+"/dispatches","POST",json.dumps(sample_payload()).encode())[0],200)
                    self.assertEqual(request(prefix+"/products/0001","PUT",b"{}")[0],403)
                    self.assertEqual(request(prefix+f"/dispatches/{sid}/book","POST",b"{}")[0],403)
                self.assertEqual(request("/api/admin/shipping-settings")[0], 401)
                cookie = self.db.create_session(self.users["admin"]["id"])
                admin_cookie = {"Cookie": "scentpool_session="+cookie}
                self.assertEqual(request("/api/me", auth="", extra=admin_cookie)[0], 200)
                task_path = f"/api/admin/inventory-tasks/{sid}"
                self.assertEqual(request(task_path)[0], 401)
                self.assertEqual(request(task_path, auth="a"*64)[0], 401)
                staff_cookie = {"Cookie": "scentpool_session="+self.db.create_session(self.users["store"]["id"])}
                self.assertEqual(request(task_path, auth="", extra=staff_cookie)[0], 403)
                dispatch, plan = self.local_plan()
                with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_READ_ONLY": "1"}):
                    self.assertEqual(request(prefix+"/plans", "POST", json.dumps(plan))[0], 503)
                with patch.dict(os.environ, {"SCENTPOOL_INVENTORY_READ_ONLY": "dispatch_only"}):
                    self.assertEqual(request(prefix+"/plans", "POST", json.dumps(plan))[0], 200)
                    cancel_path = prefix+"/plans/"+plan["reference"]+"/cancel"
                    self.assertEqual(request(cancel_path, "POST", "{}")[0], 200)
                    self.assertEqual(request(prefix+"/dispatches", "POST", json.dumps(dispatch))[0], 409)
                    dispatch, plan = self.local_plan()
                    self.assertEqual(request(prefix+"/plans", "POST", json.dumps(plan))[0], 200)
                    driver_id = json.loads(request(prefix+"/dispatches", "POST", json.dumps(dispatch))[1])["id"]
                    endpoint = f"/api/admin/inventory-tasks/{driver_id}/huolala"
                    body = json.dumps(dict(reference=plan["reference"], tracking_no="LOCAL-123"))
                    self.assertEqual(request(endpoint, "POST", body)[0], 401)
                    self.assertEqual(request(endpoint, "POST", body, auth="", extra=staff_cookie)[0], 403)
                    self.assertEqual(request(endpoint, "POST", body, auth="", extra=admin_cookie)[0], 200)
                    self.assertEqual(request(prefix+f"/dispatches/{driver_id}/received", "POST", body)[0], 200)
                for auth, headers, expected in [(token, {}, 401), ("", staff_cookie, 403), ("", admin_cookie, 409)]:
                    self.assertEqual(request(task_path + "/confirm-shipped","POST",b"{}",auth=auth,extra=headers)[0],expected)
                self.assertEqual(request(f"/?inventory_task={sid}", auth="", extra=staff_cookie)[0], 403)
                self.assertEqual(request(f"/?inventory_task={sid}", auth="", extra=admin_cookie)[0], 200)
                self.assertEqual(request(f"/?inventory_task={sid}&inventory_task={sid}")[0], 400)
                ordinary = order(self.db, self.users, "NOT-INVENTORY")
                self.assertEqual(request(f"/api/admin/inventory-tasks/{ordinary['id']}", auth="", extra=admin_cookie)[0], 404)
                status, content = request(task_path, auth="", extra=admin_cookie)
                self.assertEqual(status, 200)
                task = json.loads(content)["task"]
                self.assertTrue(task["can_cancel"])
                self.assertFalse({"settings_snapshot_json", "booking_raw", "label_url"}.intersection(task))
                cancel_body = json.dumps({"expected_cancel_version": task["cancel_version"]}).encode()
                self.assertEqual(request(prefix+"/catalog", auth="", extra=admin_cookie)[0], 401)
                self.assertEqual(request(prefix+"/catalog", auth="a"*64)[0], 401)
                self.assertEqual(request(prefix+"/dispatches", "POST", b"x"*65537)[0], 413)
                self.assertEqual(request(prefix+"/events?cursor=0&cursor=1")[0], 400)
                api.SLOTS.acquire(); api.SLOTS.acquire()
                try: self.assertEqual(request(prefix+"/catalog")[0], 503)
                finally: api.SLOTS.release(); api.SLOTS.release()
                with patch.object(server, "build_batch_label_pdf_file", synthetic_pdf):
                    status, content = request(prefix+f"/dispatches/{sid}/label")
                    self.assertEqual(status, 200); self.assertTrue(content.startswith(b"%PDF"))
                with patch.object(server.Kuaidi100LabelClient, "from_env") as factory:
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", b"{}", auth="", extra=admin_cookie)[0], 409)
                    factory.assert_not_called()
                    factory.return_value.cancel_label.return_value = {"success":False,"rejected":True,"error":"合成取消拒绝"}
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", cancel_body, auth="", extra=admin_cookie)[0], 502)
                    self.assertEqual(api.get_dispatch(self.db, sid)["booking_status"], "已出单")
                    factory.return_value.cancel_label.side_effect = TimeoutError("synthetic timeout")
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", cancel_body, auth="", extra=admin_cookie)[0], 500)
                    self.assertEqual(api.get_dispatch(self.db, sid)["booking_status"], "已出单")
                def cancelled(rows, directory):
                    path = synthetic_pdf(rows, directory)
                    self.db.mark_booking_cancelled(sid)
                    return path
                with patch.object(server, "build_batch_label_pdf_file", cancelled):
                    self.assertEqual(request(prefix+f"/dispatches/{sid}/label")[0], 409)
                self.assertEqual(request(prefix+f"/dispatches/{sid}/label?url=https://example.com")[0], 400)
                self.booking(sid); self.succeed(self.db.claim_next_shipping_job())
                with patch.object(server.Kuaidi100LabelClient, "from_env") as factory:
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", cancel_body, auth="", extra=admin_cookie)[0], 409)
                    factory.assert_not_called()
                    current = api.admin_task(self.db, sid, self.users["admin"])
                    fresh_body = json.dumps({"expected_cancel_version": current["cancel_version"]}).encode()
                    factory.return_value.cancel_label.return_value = {"success": True}
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", fresh_body, auth="", extra=staff_cookie)[0], 403)
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", fresh_body)[0], 401)
                    factory.assert_not_called()
                    self.assertEqual(request(f"/api/shipments/{sid}/label/cancel", "POST", fresh_body, auth="", extra=admin_cookie)[0], 200)
                    self.assertEqual(api.get_dispatch(self.db, sid)["booking_status"], "已取消")
                    self.assertFalse(api.admin_task(self.db, sid, self.users["admin"])["can_cancel"])
            finally:
                httpd.shutdown(); thread.join(timeout=5); httpd.server_close()


def main():
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(IntegrationTests))
    if not result.wasSuccessful():
        raise AssertionError("inventory integration regression failed")


if __name__ == "__main__":
    main()
