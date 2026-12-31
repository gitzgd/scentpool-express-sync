"""Synthetic, network-free checks of shared and independent shop credentials."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pospal_receipts as p
from database import AppError, Database
from pospal_receipts_test import setup, FIRST, SECOND, THIRD, sample, draft


class ReceiptRoutes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(str(Path(tmp.name) / "demo.db"))
        users, _ = setup(self.db)
        self.user = users["store"]
        self.other = users["other"]
        self.routes = {
            str(self.user["store_id"]): {
                "profile": "chain",
                "accounts": ["demo-1", "demo-2"],
            },
            str(self.other["store_id"]): {"profile": "separate", "accounts": ["solo"]},
        }
        auth = patch.dict(
            os.environ,
            {
                "SCENTPOOL_POSPAL_ROUTES": json.dumps(self.routes),
                **{
                    f"SCENTPOOL_POSPAL_{profile}_APP_{key}": f"demo-{profile}-{key}"
                    for profile in ("CHAIN", "SEPARATE")
                    for key in ("ID", "KEY")
                },
            },
        )
        auth.start()
        self.addCleanup(auth.stop)

    def test_split_delegated(self):
        import hashlib
        from inventory_integration import receipt_audit
        source,dest=self.other["store_id"],self.user["store_id"]
        os.environ["SCENTPOOL_SETTLEMENT"]=json.dumps({str(source):str(dest)})
        os.environ["SCENTPOOL_AUDIT_DIGEST"]=hashlib.sha256(("a"*64).encode()).hexdigest()
        self.db.upsert_product({"barcode":"GIFT","name":"赠品测试","category":"赠品"})
        data=sample()
        def query(account,key,value,deadline):
            return [data[value]] if account=="demo-1" and value in data else []
        with patch.object(p,"_query",side_effect=query):
            with self.assertRaises(AppError):
                p.lookup(self.db,self.other,{"sn":FIRST})
            with self.assertRaises(AppError):
                p.lookup(self.db,self.user,{"sn":FIRST,"settlement":"delegated"})
            ticket=p.lookup(self.db,self.other,{"sn":FIRST,"settlement":"delegated"})
            for row in ticket["lines"]:row["quantity"]=row["available"]
            def portion(qty):
                return dict(recipient_name="演练",phone="13800000000",address="演练地址",
                    gifts=[dict(barcode="GIFT",quantity=1)],
                    items=[dict(barcode="DEMO-PRODUCT",quantity=qty)])
            payload=dict(draft(ticket),settlement="delegated",remark="首件礼袋",
                         extra_addresses=[dict(portion(2),remark="第二包独立包装"),dict(portion(1),remark="")],
                         gifts=[dict(barcode="GIFT",quantity=2)])
            create=lambda x:self.db.create_shipment(self.other,x)
            for invalid in ([portion(6)],[portion(2),dict(portion(1),phone="x")],
                    [portion(1),portion(1),portion(1)], [dict(portion(1),items=[])],
                    [portion(1),dict(portion(1),remark=None)],
                    [dict(portion(1),remark="长"*501)],[dict(portion(1),other="x")]):
                with self.assertRaises(AppError):
                    create(dict(payload,extra_addresses=invalid))
                self.assertFalse(self.db.list_shipments(self.other,{}))
            first=create(payload)
            self.assertEqual(create(payload)["id"],first["id"])
            with self.assertRaises(AppError):
                create(dict(payload,submission_key="B"*22))
            with self.assertRaises(AppError):
                p.lookup(self.db,self.user,{"sn":FIRST})
            batch=self.db.list_shipments_page(self.other,{},page=1,page_size=20)["shipments"]
            self.assertEqual(len(batch),3)
            self.assertEqual({r["distribution"]["index"]:r["remark"] for r in batch},
                             {1:"首件礼袋",2:"第二包独立包装",3:""})
            with self.assertRaises(AppError):
                create(dict(payload,extra_addresses=[dict(portion(2),remark="变更"),portion(1)]))
            self.assertTrue(all(r["distribution"]["delegated"] for r in batch))
            self.assertEqual(len({r["distribution"]["group"] for r in batch}),1)
            self.assertFalse(self.db.list_shipments(self.user,{}))
            with self.assertRaises(AppError):receipt_audit(self.db,["Bearer "+"b"*64])
            rows=receipt_audit(self.db,["Bearer "+"a"*64])["shipments"]
            self.assertEqual(len(rows),3)
            self.assertTrue(all(r["settlement_store_id"]==dest and r["store_id"]==source for r in rows))
            self.assertEqual(sum(x["quantity"] for r in rows for x in r["receipt_allocations"]),7)
            self.assertTrue(all(x["prior_qty"]==0 for r in rows for x in r["receipt_allocations"]))
            self.assertEqual(sum(x["quantity"] for r in rows for x in r["items"]),9)
            self.assertNotIn("138000",str(rows))
            self.assertNotIn(FIRST,str(rows))
            self.assertNotIn("独立包装",str(rows))

    def test_split_legacy_note(self):
        data=sample()
        def query(account,key,value,deadline):
            return [data[value]] if account=="demo-1" and value in data else []
        with patch.object(p,"_query",side_effect=query):
            ticket=p.lookup(self.db,self.user,{"sn":FIRST})
            for line in ticket["lines"]:
                line["quantity"]=line["available"]
            extra=dict(recipient_name="模拟",phone="13800000000",address="模拟地址",
                       items=[dict(barcode="DEMO-PRODUCT",quantity=1)],gifts=[])
            payload=dict(draft(ticket),remark="旧版共用",extra_addresses=[extra])
            self.db.create_shipment(self.user,payload)
            batch=self.db.list_shipments(self.user,{})
            self.assertEqual([r["remark"] for r in batch],["旧版共用","旧版共用"])

    def test_identity_map(self):
        os.environ["SCENTPOOL_ITEM_LINKS"]=json.dumps({"solo":{"LOCAL":["11","DEMO-PRODUCT"]}})
        sale=sample()[FIRST]
        sale["ticketItems"]=sale["ticketItems"][:1]
        line=sale["ticketItems"][0]
        line["productBarcode"]="LOCAL"
        with patch.object(p,"_query",return_value=[sale]):
            result=p.lookup(self.db,self.other,{"sn":FIRST})
            self.assertEqual(result["lines"][0]["barcode"],"DEMO-PRODUCT")
            for k,v in [("productUid",91),("productBarcode","DEMO-PRODUCT")]:
                with patch.dict(line,{k:v}), self.assertRaises(AppError):
                    p.lookup(self.db,self.other,{"sn":FIRST})

    def test_routing(self):
        with patch.object(p.http.client, "HTTPSConnection") as http:
            client = http.return_value
            reply = client.getresponse.return_value
            reply.status = 200
            reply.read.return_value = json.dumps(
                {"status": "success", "result": {"list": [], "hasMore": False}}
            ).encode()
            for user, profile, expected in [
                (self.user, "CHAIN", ["demo-1", "demo-2"]),
                (self.other, "SEPARATE", ["solo"]),
            ]:
                client.request.reset_mock()
                with self.assertRaises(AppError) as err:
                    p.lookup(self.db, user, {"sn": FIRST})
                self.assertEqual(err.exception.status, 404)
                self.assertEqual(
                    [
                        json.loads(c.args[2])["account"]
                        for c in client.request.call_args_list
                    ],
                    expected,
                )
                for c in client.request.call_args_list:
                    self.assertEqual(c.args[3]["X-App-Id"], f"demo-{profile}-ID")
                    self.assertNotIn("KEY", c.args[2].decode())
            with self.assertRaises(AppError):
                p.lookup(self.db, self.other, {"sn": FIRST, "account": "demo-1"})

    def test_merge_and_recheck(self):
        data = sample()
        data[THIRD]["uid"] = data[FIRST]["uid"]
        for item in data[THIRD]["ticketItems"]:
            item["productUid"] += 500
        source = {"demo-1": {FIRST}, "demo-2": {SECOND, THIRD, 201}}

        def query(a, k, v, deadline):
            return [data[v]] if v in source[a] else []

        with patch.object(p, "_query", side_effect=query):

            def ticket(sn):
                r = p.lookup(self.db, self.user, {"sn": sn})
                for item in r["lines"]:
                    item["quantity"] = item["available"]
                return r

            self.assertEqual(ticket(SECOND)["lines"][0]["available"], 2)
            first, second = ticket(FIRST), ticket(THIRD)
            self.assertNotEqual(first["source"], second["source"])
            bad = draft(first, second)
            bad["receipts"][1]["source"] = first["source"]
            with self.assertRaises(AppError):
                self.db.create_shipment(self.user, bad)
            with self.assertRaises(AppError):
                self.db.create_shipment(self.user, dict(draft(first), extras=["wrong"]))
            ok = self.db.create_shipment(
                self.user,
                dict(draft(first, second), remark="demo"),
            )
            self.assertEqual(ok["remark"], "demo")
            self.assertEqual(sorted(i["quantity"] for i in ok["items"]), [4, 10])
            self.assertEqual(ok["receipt_count"], 2)
            with self.db.connect_readonly() as con:
                self.assertEqual(
                    {
                        r[0]
                        for r in con.execute("SELECT account FROM receipt_allocations")
                    },
                    {"demo-1", "demo-2"},
                )
                from inventory_integration import shipment_state
                row = con.execute("SELECT * FROM shipments WHERE id=?", (ok["id"],)).fetchone()
                out = shipment_state(con, row)["receipt_allocations"]
                self.assertEqual({r["account_ref"] for r in out}, {first["source"],second["source"]})
                self.assertEqual(len({r["ticket_uid"] for r in out}), 1)
                self.assertNotIn("demo-", json.dumps(out))
                self.assertTrue(all("sn" not in r and "account" not in r for r in out))
            source["demo-2"].add(FIRST)
            with self.assertRaises(AppError) as duplicate:
                ticket(FIRST)
            self.assertEqual(duplicate.exception.status, 409)

    def test_gifts_with_same_sku_retries_and_guardrails(self):
        data = sample()
        for code in ["DEMO-2", "GIFT", "OLD"]:
            self.db.upsert_product({
                "barcode": code, "name": "赠品 " + code, "category": "赠品",
                "status": "停用" if code == "OLD" else "启用",
            })

        def query(a, k, v, deadline):
            return [data[v]] if a == "demo-1" and v in data else []

        with patch.object(p, "_query", side_effect=query):
            ticket = p.lookup(self.db, self.user, {"sn": FIRST})
            for line in ticket["lines"]:
                line["quantity"] = 1
            gift = {"barcode": "GIFT", "quantity": 3}
            for invalid in (None, {}, [None], [gift, gift], [dict(gift, name="fake")],
                            *[[dict(gift, barcode=c)] for c in ("", "OLD", "MISSING", "DEMO-PRODUCT")],
                            *[[dict(gift, quantity=q)] for q in (0, -1, True, 1.2, "1", 1000000)]):
                with self.assertRaises(AppError):
                    self.db.create_shipment(self.user, dict(draft(ticket), gifts=invalid))
            with self.assertRaises(AppError):
                self.db.create_shipment(self.user, dict(draft(ticket), extras=["spray"]))
            payload = dict(draft(ticket), gifts=[gift, {"barcode": "DEMO-2", "quantity": 2}])
            saved = self.db.create_shipment(self.user, payload)
            self.assertEqual({r["product_barcode"]:r["quantity"] for r in saved["items"]},
                             {"DEMO-PRODUCT": 1, "DEMO-2": 3, "GIFT": 3})
            self.assertEqual(saved["remark"], "")
            payload["gifts"].reverse()
            self.assertEqual(self.db.create_shipment(self.user, payload)["id"], saved["id"])
            gift["quantity"] += 1
            with self.assertRaises(AppError):
                self.db.create_shipment(self.user, payload)
            with self.db.connect_readonly() as conn:
                self.assertEqual(dict(conn.execute("SELECT barcode,quantity FROM receipt_allocations")),
                                 {"DEMO-PRODUCT": 1, "DEMO-2": 1})
            remaining = p.lookup(self.db, self.user, {"sn": FIRST})
            self.assertEqual(next(r["available"] for r in remaining["lines"] if r["barcode"]=="DEMO-2"), 1)

    def test_incomplete_configuration(self):
        os.environ.pop("SCENTPOOL_POSPAL_SEPARATE_APP_KEY")
        with self.assertRaises(AppError):
            p.read_tickets(self.other, [FIRST])
        self.assertTrue(p.enabled(self.user))
        self.routes[str(self.other["store_id"])]["accounts"] = ["demo-1"]
        os.environ["SCENTPOOL_POSPAL_ROUTES"] = json.dumps(self.routes)
        with self.assertRaises(AppError):
            p.read_tickets(self.user, [FIRST])


if __name__ == "__main__":
    unittest.main()
