"""No network, camera, model or real sales data needed."""

from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import Mock, patch

import pospal_receipts as sales
import receipt_photo
from database import AppError, Database
from pospal_receipts_test import FIRST, sample, setup


class ReceiptChecks(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Database(str(Path(folder.name) / "example.db"))
        self.users, env = setup(self.db)
        self.user = self.users["store"]
        settings = patch.dict(os.environ, {**env, "RECEIPT_READER_HOST": "reader"})
        settings.start()
        self.addCleanup(settings.stop)

    def test_manual(self):
        payload = dict(
            recipient_name="演练",
            address="仅测试",
            phone="13800000000",
            submission_key="x" * 18,
            items=[dict(barcode="DEMO-PRODUCT", quantity=1)],
        )

        def lookup(_, key, v, deadline):
            return [sample()[v]] if v in sample() else []

        with patch.object(sales, "_query", side_effect=lookup) as provider:
            for sn in ("9" * 20, "9" * 21):
                with self.assertRaises(AppError):
                    self.db.create_shipment(self.user, dict(payload, store_order_no=sn))
            good = dict(payload, store_order_no=FIRST)
            for number in (FIRST, "TEST-7", "123"):
                with self.assertRaises(AppError) as error:
                    self.db.create_shipment(self.user, dict(payload, store_order_no=number))
                self.assertEqual(error.exception.status, 409)
            with self.assertRaises(AppError):
                self.db.create_shipment({"role":"admin"}, dict(good, store_id=self.user["store_id"]))
            provider.assert_not_called()
            # A pre-release success with a lost response must still replay.
            with patch.object(sales, "requires_receipt", return_value=False):
                saved = self.db.create_shipment(self.user, good)
            self.assertEqual(saved["id"], self.db.create_shipment(self.user, good)["id"])
            provider.assert_not_called()

    def test_receipt_evidence(self):
        from inventory_integration import manual_evidence
        a = "20250101"+"0"*13
        self.assertNotEqual(manual_evidence(1, a), manual_evidence(2, a))
        self.assertEqual([v["length"] for v in manual_evidence(1, a+"/"+a[:-1])], [21, 20])
        self.assertNotIn(a, str(manual_evidence(1, a)))
        self.assertEqual(manual_evidence(1, a)[0]["without_year"],
                         manual_evidence(1, "2024"+a[4:])[0]["without_year"])
        self.assertNotIn("without_year", manual_evidence(1, a[:-1])[0])
        for invalid in ("备注", "1"*11, a+" "+a, a+"/123", "x"+a):
            self.assertFalse(manual_evidence(1, invalid))

    def test_manual_audit(self):
        import hashlib
        from inventory_integration import receipt_audit, manual_evidence
        number = "20250101" + "0"*13
        with patch.object(sales, "requires_receipt", return_value=False):
            self.db.create_shipment(self.user, dict(recipient_name="演练", address="示例地址",
                phone="13800000000", store_order_no=number,
                items=[dict(barcode="DEMO-PRODUCT", quantity=1)]))
        token = "m"*64
        with patch.dict(os.environ, SCENTPOOL_AUDIT_DIGEST=hashlib.sha256(token.encode()).hexdigest()):
            row, = receipt_audit(self.db, ["Bearer "+token])["shipments"]
        self.assertTrue(row["created_at"])
        self.assertEqual(row["manual_refs"], manual_evidence(self.user["store_id"], number))
        self.assertFalse(row["items"][0]["gift"])
        for text in ("示例地址", number, "13800000000", "store_order_no"):
            self.assertNotIn(text,str(row))

    def test_logistics_projection(self):
        from inventory_integration import first_trace, receipt_audit
        from datetime import datetime
        import json, hashlib
        now = datetime.fromisoformat("2026-01-04T21:00:00+08:00")
        row=dict(tracking_no="A",booking_status="已出单",created_at="2026-01-02T19:00:00+08:00")
        raw=dict(status="200",nu="A",data=[dict(status="派件",time="2026-01-04 10:00:00"),
            dict(status="揽收",ftime="2026-01-03 08:00:00"),dict(status="已下单",time="2026-01-02 20:00:00")])
        row["tracking_raw"]=json.dumps(raw)
        self.assertEqual(first_trace(row,now),"2026-01-03T08:00:00+08:00")
        for update in [dict(booking_status="排队中"),dict(tracking_no="B"),
                       dict(tracking_raw="{"),dict(created_at="2026-01-04T20:10:00+08:00"),
                       dict(tracking_raw=json.dumps(dict(raw,data=[raw['data'][-1]])))]:
            self.assertFalse(first_trace(dict(row,**update),now))
        self.db.create_return_order(self.user,dict(tracking_no="YT123456789101",remark="演练私密内容",
            items=[dict(barcode="DEMO-PRODUCT",quantity=2)]))
        token="z"*64
        with patch.dict(os.environ,SCENTPOOL_AUDIT_DIGEST=hashlib.sha256(token.encode()).hexdigest()):
            r,=receipt_audit(self.db,["Bearer "+token])["returns"]
        self.assertEqual(set(r),{"id","store_id","created_at","updated_at","signed","items"})
        self.assertEqual(r["items"][0]["quantity"],2)
        self.assertFalse(r["signed"])
        self.assertNotIn("私密",str(r))
        self.assertNotIn("YT123456789101",str(r))

    def test_relay(self):
        req = Mock(headers=Message())
        req.headers["Content-Type"] = "image/jpeg"
        req.read_request_body.return_value = b"\xff\xd8test"
        with patch.dict(os.environ, {"SCENTPOOL_OCR_HTTPS_HOST": "reader.example",
                                    "SCENTPOOL_OCR_TOKEN": "test-only"}), patch.object(
                receipt_photo.http.client, "HTTPSConnection") as client:
            with self.assertRaises(AppError):
                receipt_photo.detect(self.users["other"], req)
            client.assert_not_called()
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"sn":"' + FIRST.encode() + b'"}'
            self.assertEqual(receipt_photo.detect(self.user, req), {"sn": FIRST})
            client.assert_called_once_with("reader.example", timeout=18)
            client.return_value.request.assert_called_once_with(
                "POST", "/express-lab/receipt-read", body=b"\xff\xd8test",
                headers={"Content-Type":"image/jpeg", "Authorization":"Bearer test-only"})
            response.status = 302
            with self.assertRaises(AppError):
                receipt_photo.detect(self.user, req)

    def test_release(self):
        import json
        settings = {"SCENTPOOL_POSPAL_ROUTES": json.dumps({
            str(self.user["store_id"]): {"profile": "chain", "accounts": ["example"]}}),
            "SCENTPOOL_OCR_TOKEN": "c"*64, "SCENTPOOL_OCR_HTTPS_HOST": "reader.example",
            "SCENTPOOL_POSPAL_CHAIN_APP_ID": "test", "SCENTPOOL_POSPAL_CHAIN_APP_KEY": "test"}
        with patch.dict(os.environ, {"SCENTPOOL_RECEIPT_CONFIG": json.dumps(settings)}, clear=True):
            sales.load_release_config()
            self.assertTrue(sales.enabled(self.user))
            self.assertFalse(sales.enabled(self.users["other"]))
            os.environ["SCENTPOOL_RECEIPT_CONFIG"] = "broken"
            sales.load_release_config()
            self.assertFalse(sales.enabled(self.user))

    def test_backup(self):
        from inventory_backup import before_receipts, verify_counts
        self.assertIsNone(before_receipts(self.db))
        with self.db.connect() as conn:
            conn.execute("DROP TABLE receipt_dispatch")
        baseline = before_receipts(self.db)
        self.assertIsNotNone(baseline)
        self.db.initialize()
        verify_counts(self.db, baseline)
        self.assertIsNone(before_receipts(self.db))

    def test_reader(self):
        req = Mock(headers=Message())
        req.headers["Content-Type"] = "image/jpeg"
        req.read_request_body.return_value = b"\xff\xd8test"
        with patch.object(receipt_photo.http.client, "HTTPConnection") as client:
            with self.assertRaises(AppError):
                receipt_photo.detect(self.users["other"], req)
            client.assert_not_called()
            response = client.return_value.getresponse.return_value
            response.status = 200
            for bad in [b"{}", b'{"sn":"111"}', b"null"]:
                response.read.return_value = bad
                with self.assertRaises(AppError):
                    receipt_photo.detect(self.user, req)
            response.read.return_value = (
                b'{"sn":"' + FIRST.encode() + b'","extra":"private"}'
            )
            self.assertEqual(receipt_photo.detect(self.user, req), {"sn": FIRST})
            req.read_request_body.assert_called_with(270 * 1024)
            req.read_request_body.return_value = b"bad"
            with self.assertRaises(AppError):
                receipt_photo.detect(self.user, req)
            self.assertEqual(client.call_count, client.return_value.close.call_count)


if __name__ == "__main__":
    unittest.main()
