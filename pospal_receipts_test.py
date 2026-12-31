"""Generated receipts only. No access to a real store, carrier or printer."""

import copy
import json
import os
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pospal_receipts as pilot
from database import AppError, Database
from special_shipments_test import expect_error, seed

FIRST, SECOND, THIRD = [str(i).zfill(21) for i in range(1, 4)]


def line(i, quantity, code="DEMO-PRODUCT"):
    return {
        "id": i,
        "productUid": 11 if code == "DEMO-PRODUCT" else 12,
        "productBarcode": code,
        "name": "模拟商品",
        "quantity": quantity,
    }


def sample():
    first = {
        "sn": FIRST,
        "uid": 9007199254740993,
        "reversed": 0,
        "refund": 0,
        "ticketItems": [line(1, 3), line(2, 2), line(3, 2, "DEMO-2"), dict(line(4, 1), name="运费")],
        "customerInfo": {"private": "forbidden"},
    }
    second = dict(first, sn=SECOND, uid=102, ticketItems=[line(5, 3)], refundTicketUids=[201])
    refund = dict(first, sn="0" * 21, uid=201, refund=1, originalTicketUid=102, ticketItems=[line(7, -1)])
    return {FIRST: first, SECOND: second, THIRD: dict(first, sn=THIRD, uid=103), 201: refund}


def setup(db):
    users = seed(db)
    db.upsert_product(
        {"barcode": "DEMO-2", "name": "长名称测试商品 · 草木香氛礼盒春季限定版", "category": "测试"}
    )
    user = users["store"]
    env = {
        "SCENTPOOL_POSPAL_" + k: v
        for k, v in {
            "STORE_ID": str(user["store_id"]),
            "ACCOUNT": "example-pilot",
            "APP_ID": "test-only",
            "APP_KEY": "test-only",
        }.items()
    }
    return users, env


def draft(*tickets):
    return {
        "recipient_name": "合成收件人",
        "address": "测试地址不寄送",
        "phone": "13800000000",
        "submission_key": secrets.token_hex(16),
        "receipts": copy.deepcopy(list(tickets)),
    }


def main():
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(str(Path(tmp) / "example.db"))
        users, env = setup(db)
        account, other = users["store"], users["other"]
        manual = {
            "recipient_name": "合成",
            "address": "不寄送",
            "phone": "13800000000",
            "store_order_no": "legacy",
            "items": [{"barcode": "DEMO-PRODUCT", "quantity": 1}],
        }
        original = db.create_shipment(account, manual)
        with db.connect() as conn:
            conn.execute("DROP TABLE receipt_allocations")
        db.initialize("", production=True)
        db.initialize("", production=True)
        assert db.get_shipment(original["id"], account)["receipt_count"] == 0
        data = sample()

        def fake(store, key, value, deadline):
            assert store == "example-pilot"
            assert key == ("sn" if isinstance(value, str) else "uid")
            return [data[value]] if value in data else []

        def scan(number):
            result = pilot.lookup(db, account, {"sn": number})
            assert "forbidden" not in json.dumps(result)
            for item in result["lines"]:
                item["quantity"] = item["available"]
            return result

        def create(body):
            return db.create_shipment(account, body)

        with patch.dict(os.environ, env), patch.object(pilot.http.client, "HTTPSConnection") as http:
            client = http.return_value
            client.getresponse.return_value.status = 200
            client.getresponse.return_value.read.return_value = json.dumps(
                {"status": "success", "result": {"hasMore": False, "list": [data[FIRST]]}}
            ).encode()
            assert scan(FIRST)["uid"] == "9007199254740993"
            call = client.request.call_args.args
            assert call[:2] == ("POST", "/openapi/v3/ticket/increment-page")
            assert set(json.loads(call[2])) == {
                "account",
                "sn",
                "needTicketItems",
                "needProductBarcode",
                "needTicketRelations",
                "limit",
            }
            assert "test-only" not in call[2].decode()
            client.getresponse.return_value.read.return_value = b'{"status":"denied","error":"forbidden"}'
            expect_error(lambda: scan(FIRST), 503)
        with patch.dict(os.environ, env), patch.object(pilot, "_query", fake):
            for denied in (users["admin"], users["team"], other):
                expect_error(lambda denied=denied: pilot.lookup(db, denied, {"sn": FIRST}), 403)
                expect_error(
                    lambda denied=denied: db.create_shipment(
                        denied, dict(draft(), store_id=account["store_id"])
                    ),
                    403,
                )
            with patch.dict(os.environ, {"SCENTPOOL_POSPAL_STORE_ID": ""}):
                expect_error(lambda: scan(FIRST), 403)
            expect_error(lambda: scan(1), 400)
            expect_error(lambda: scan(FIRST[:-1]), 400)
            expect_error(lambda: create(draft(*[{}] * 9)), 400)
            with patch.object(pilot, "_query", return_value=[data[FIRST], data[FIRST]]):
                expect_error(lambda: scan(FIRST), 409)
            with patch.object(pilot, "_query", return_value=[data[SECOND]]):
                expect_error(lambda: scan(FIRST), 409)
            expect_error(lambda: scan("9" * 21), 404)
            expect_error(lambda: pilot.lookup(db, account, {"sn": FIRST, "account": "override"}), 400)
            for bad in (
                {"reversed": 1},
                {"refund": 1},
                {"ticketItems": [line(1, 1, "UNKNOWN")]},
                {"refundTicketUids": [201]},
                {"ticketItems": [line(1, 1), line(1, 1)]},
            ):
                with patch.dict(data, {FIRST: dict(data[FIRST], **bad)}):
                    expect_error(lambda: scan(FIRST), 422)
            a, b = scan(FIRST), scan(SECOND)
            assert len(a["lines"]) == 2 and a["lines"][0]["available"] == 5
            assert b["lines"][0]["available"] == 2 and b["lines"][0]["refunded"] == 1
            expect_error(lambda: create(draft(a, a)), 400)
            forged = draft(a)
            forged["receipts"][0]["lines"][0]["barcode"] = "DEMO-2"
            expect_error(lambda: create(forged), 409)
            with patch.dict(data[FIRST], reversed=1):
                expect_error(lambda: create(draft(a)), 422)
            with patch.object(pilot, "record", side_effect=AppError("rollback", 409)):
                expect_error(lambda: create(draft(a, b)), 409)
            assert len(db.list_shipments(account, {})) == 1
            expect_error(lambda: create(dict(draft(a), items=manual["items"])), 400)
            for invalid in (0, -1, 6, 1.5, True):
                changed = draft(a)
                for item in changed["receipts"][0]["lines"]:
                    item["quantity"] = invalid
                expect_error(lambda changed=changed: create(changed), 400)
            with patch.dict(data[201], ticketItems=[line(7, -2)]):
                expect_error(lambda: create(draft(b)), 409)
            a["lines"][0]["quantity"] = 2
            a["lines"][1]["quantity"] = 0
            combined = draft(a, b)
            parcel = create(combined)
            sid = parcel["id"]
            assert (
                parcel["receipt_count"] == 2
                and len(parcel["items"]) == 1
                and parcel["items"][0]["quantity"] == 4
            )
            with patch.object(pilot, "_query", side_effect=AssertionError("replay called provider")):
                assert create(combined)["id"] == sid
                expect_error(lambda: create(dict(combined, address="changed")), 409)
            expect_error(lambda: create(draft(a)), 409)
            expect_error(lambda: create(dict(manual, store_order_no=SECOND)), 409)
            assert db.list_shipments(account, {"q": SECOND})[0]["id"] == sid
            page = db.list_shipments_page(account, {"q": SECOND}, page=1, page_size=10)
            assert set(page["shipments"][0]["receipt_groups"]) == {FIRST, SECOND}
            assert not db.list_shipments(other, {"q": SECOND})
            expect_error(lambda: db.update_shipment_items(sid, account, manual), 409)
            expect_error(lambda: db.delete_shipment(sid, other), 403)
            with db.connect() as conn:
                from inventory_integration import shipment_state

                row = conn.execute("SELECT * FROM shipments WHERE id=?", (sid,)).fetchone()
                snapshot = shipment_state(conn, row)
                assert [i["quantity"] for i in snapshot["receipt_allocations"]] == [2, 2]
                assert {r['account_ref'] for r in snapshot['receipt_allocations']} == {pilot.account_ref('example-pilot')}
                assert 'example-pilot' not in json.dumps(snapshot)
                assert FIRST not in json.dumps(snapshot) and "address" not in snapshot
            assert scan(SECOND)["lines"][0]["available"] == 0
            partial = scan(FIRST)
            assert partial["lines"][0]["available"] == 3
            split = create(dict(draft(partial), address="另一合成地址"))
            assert split["id"] != sid and scan(FIRST)["lines"][0]["available"] == 0
            db.delete_shipment(split["id"], account)
            assert scan(FIRST)["lines"][0]["available"] == 3
            db.delete_shipment(sid, account)
            expect_error(lambda: create(combined), 409)
            assert scan(FIRST)["lines"][0]["available"] == 5
            barrier = Barrier(2)
            one = scan(THIRD)
            one["lines"][0]["quantity"] = 1
            one["lines"][1]["quantity"] = 0

            def submit(_):
                barrier.wait(3)
                try:
                    create(draft(one))
                    return 201
                except AppError as e:
                    return e.status

            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(submit, [0, 1])) == [201, 409]
            assert scan(THIRD)["lines"][0]["allocated"] == 1
            expect_error(lambda: create(dict(manual, store_order_no=FIRST)), 409)
            # A pre-pilot manual shipment still occupies its receipt.
            with patch.object(pilot, "requires_receipt", return_value=False):
                create(dict(manual, store_order_no=FIRST))
            expect_error(lambda: scan(FIRST), 409)
            with db.connect() as conn:
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        print(
            "PASS receipt pilot: migration, lookup, refunds, combine, split, edit locks, replay, race, read-only projection"
        )


if __name__ == "__main__":
    main()
