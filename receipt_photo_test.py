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
            saved = self.db.create_shipment(self.user, good)
            provider.reset_mock()
            self.assertEqual(
                saved["id"], self.db.create_shipment(self.user, good)["id"]
            )
            provider.assert_not_called()
            self.db.create_shipment(
                self.user,
                dict(payload, submission_key="y" * 18, store_order_no="TEST-7"),
            )
            provider.assert_not_called()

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
