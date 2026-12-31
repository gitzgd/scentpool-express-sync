"""Optional standalone browser check with generated barcode and local HTTP server."""

import base64
import os
import tempfile
import threading
from io import BytesIO
from pathlib import Path

from barcode import Code128
from barcode.writer import ImageWriter
from playwright.sync_api import expect, sync_playwright

import pospal_receipts as p
import server
from database import Database
from pospal_receipts_test import FIRST, SECOND, THIRD, sample, setup


def photo(sn):
    buf = BytesIO()
    Code128(sn, writer=ImageWriter()).write(
        buf,
        options={"module_width": 0.36, "module_height": 21, "quiet_zone": 7, "write_text": False, "dpi": 240},
    )
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def run(tmp):
    qa = Path(os.getenv("RECEIPT_SCREENSHOTS") or tmp)
    qa.mkdir(exist_ok=True, parents=True)
    server.DB = db = Database(tmp + "/db")
    users, environ = setup(db)
    os.environ.update(environ)
    for n in range(5):
        db.upsert_product({"barcode": f"DEMO-GIFT-{n}", "name": f"试用装 {n}", "category": "赠品"})
    data = sample()
    calls = []

    def fake(account, k, v, deadline):
        calls.append(v)
        if v == THIRD and calls.count(v) < 2:
            return []
        return [data[v]] if v in data else []

    p._query = fake
    server.Handler.log_message = lambda *a: None
    httpd = server.FixedThreadPoolHTTPServer(("127.0.0.1", 0), server.Handler, 6)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for width, username in [(390, "demo-store"), (1440, "demo-store"), (390, "demo-other")]:
            mob = width == 390
            page = browser.new_page(
                viewport={"width": width, "height": 844 if mob else 1024}, is_mobile=mob, has_touch=mob
            )
            page.set_default_timeout(10000)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda msg: errors.append(msg.text[:90]) if msg.type == "error" else None)
            page.add_init_script(
                """navigator.mediaDevices.getUserMedia = async () => {
                const image=new Image(); image.src='"""
                + photo(FIRST)
                + """';await image.decode();
                const c=document.createElement('canvas');c.width=1500;c.height=840;
                const ctx=c.getContext('2d');
                function draw(){ctx.fillStyle='white';ctx.fillRect(0,0,c.width,c.height);
                    ctx.drawImage(image,100,260,1300,320)}
                draw(); const s=c.captureStream(10);window.cameraTrack=s.getTracks()[0];setInterval(draw,140);return s;
            }"""
            )
            page.goto(base + "/login")
            page.fill("#username", username)
            page.fill("#password", "local-demo-only-2026")
            page.click("#loginForm button")
            page.wait_for_selector("#shipmentForm")
            page.fill("#recipient_name", "合成收件人长姓名始终可见")
            page.fill("#phone", "13800000000")
            page.fill("#address", "模拟商品验收地址" * 10)
            page.fill("#remark", "模拟备注" * 12)
            if username == "demo-other":
                assert not page.locator(".receipt-entry").count()
                response = page.request.post(base + "/api/receipts/lookup", data={"sn": FIRST})
                assert response.status == 403
                page.fill("#store_order_no", "ORD-" + "8" * 70)
                page.locator("[data-item-category]").select_option(index=1)
                page.locator("[data-item-product]").select_option(index=1)
                with page.expect_response(
                    lambda r: r.url == base + "/api/shipments" and r.request.method == "POST"
                ) as resp:
                    page.click("#shipmentForm button[type=submit]")
                assert resp.value.status == 201, resp.value.status
                print("Other store: manual submit PASS")
                page.close()
                continue
            page.wait_for_selector(".re-code input")
            assert not page.locator("[data-mode]").count()
            assert page.is_hidden("#store_order_no")
            assert not page.get_by_role("button", name="改用手工填写").count()
            assert not page.locator("#itemsBox").count()
            inp = page.locator(".re-code input")

            def scan(sn, inp=inp):
                inp.fill(sn)
                inp.press("Enter")

            def wait_count(n, page=page):
                try:
                    expect(page.locator(".re-ticket")).to_have_count(n, timeout=8000)
                except Exception:
                    print("message", page.locator(".re-feedback").inner_text(), errors)
                    page.screenshot(path=str(qa / "fail.png"))
                    raise

            if mob:
                page.evaluate(
                    """() => {
                      window.getCamera = navigator.mediaDevices.getUserMedia;
                      navigator.mediaDevices.getUserMedia = () => Promise.reject(new DOMException('denied','NotAllowedError'));
                    }"""
                )
                page.click("[data-action=camera]")
                expect(page.locator(".re-feedback")).to_contain_text("未获相机权限")
                assert page.is_hidden(".re-camera")
                page.evaluate("() => { navigator.mediaDevices.getUserMedia = window.getCamera; }")
                page.click("[data-action=camera]")
                wait_count(1)
                assert page.evaluate("window.cameraTrack.readyState==='ended'")
                print("Simulated camera Code128 + teardown PASS")
            else:
                scan(FIRST)
                wait_count(1)
            page.locator("[data-action=minus]").first.click()
            assert page.locator("[data-line] input").first.input_value() == "4"
            count = len(calls)
            scan(FIRST)
            assert len(calls) == count and page.locator("[data-line] input").first.input_value() == "4"
            assert page.input_value("#recipient_name")=="合成收件人长姓名始终可见"
            page.click(".re-extras summary")
            expect(page.locator("[data-gift]")).to_have_count(5)
            page.click('[data-gift="0"] [data-step="1"]')
            page.click('[data-gift="0"] [data-step="1"]')
            page.fill('[data-gift="1"] input', "4")
            page.click('[data-gift="1"] [data-step="-1"]')
            page.fill('[data-gift="2"] input', "1")
            page.click('[data-gift="2"] [data-step="-1"]')
            expect(page.locator(".re-extras summary")).to_contain_text("2 款 · 5 件")
            expect(page.locator(".re-summary .re-extra-summary")).to_contain_text("试用装 0")
            scan(SECOND)
            wait_count(2)
            expect(page.locator(".re-tally")).to_contain_text("合寄 13 件")
            expect(page.locator(".re-tally")).to_contain_text("含加赠 5 件")
            page.locator(".re-extras").screenshot(path=str(qa / f"gifts-{width}.png"))
            if mob:
                page.click(".re-mobile summary")
                expect(page.locator(".re-mobile")).to_contain_text("× 6")
                expect(page.locator(".re-mobile")).to_contain_text("试用装 1")
            page.evaluate("window.scrollTo(0,0)")
            print(
                "layout",
                width,
                page.evaluate("[document.documentElement.scrollWidth,window.innerWidth]"),
                errors,
            )
            page.screenshot(path=str(qa / f"view-{width}.png"), full_page=True)
            assert page.evaluate("document.documentElement.scrollWidth<=window.innerWidth")
            if mob:
                scan(THIRD)
                wait_count(3)
                page.locator("[data-action=remove]").last.click()
                wait_count(2)
                assert calls.count(THIRD) == 2
            with page.expect_response(
                lambda r: r.url == base + "/api/shipments" and r.request.method == "POST"
            ) as resp:
                page.click("#shipmentForm button[type=submit]")
            assert resp.value.status == 201, resp.value.text()[:140]
            parcel = resp.value.json()["shipment"]
            assert parcel["receipt_count"] == 2 and sorted(i["quantity"] for i in parcel["items"]) == [2, 2, 3, 6]
            assert parcel["remark"] == "模拟备注" * 12
            page.wait_for_selector(".re-ticket", state="detached")
            expect(page.locator(".re-code input")).to_have_value("")
            expect(page.locator(".re-extras summary")).to_contain_text("选填 · 5 款")
            expect(page.locator(".re-extras input").first).to_have_value("0")
            page.locator("#submitRecent .re-trace summary").first.click()
            expect(page.locator("#submitRecent .re-trace").first).to_contain_text(FIRST)
            expect(page.locator("#submitRecent .re-trace").first).to_contain_text(SECOND)
            expect(page.locator("#submitRecent .re-trace").first).to_contain_text("试用装 1 × 3")
            print(
                width,
                "PASS merge, quantity, retry, duplicate, catalog gifts, actual HTTP submit and UI reset",
            )
            db.delete_shipment(parcel["id"], users["store"])
            scan(FIRST)
            wait_count(1)
            page.fill("#recipient_name","模拟顾客")
            page.fill("#phone","13800000000")
            page.fill("#address","模拟地址一")
            page.fill("#remark","第一包用礼袋")
            page.click(".re-extras summary")
            page.fill('[data-gift="0"] input',"2")
            page.click(".re-extras summary")
            page.locator("[data-split]").click()
            card=page.locator(".re-destination")
            card.locator(".re-contact input").first.fill("模拟顾客二")
            card.locator(".re-contact input").last.fill("13800000000")
            card.locator("textarea[required]").fill("演练地址二")
            expect(card.locator(".re-note textarea")).to_have_value("")
            expect(card.locator(".re-extras summary")).to_contain_text("选填")
            card.locator(".re-note textarea").fill("第二包独立包装")
            card.locator(".re-extras summary").click()
            card.locator('[data-gift="0"] input').fill("1")
            card.locator('[data-gift="1"] input').fill("3")
            expect(card.locator(".re-extras summary")).to_contain_text("2 款 · 4 件")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            card.locator(".re-extras summary").click()
            expect(card.locator(".re-extras summary")).to_contain_text("试用装 1 × 3")
            expect(page.locator("#remark")).to_have_value("第一包用礼袋")
            expect(page.locator(".re-extras").first.locator("[data-gift='0'] input")).to_have_value("2")
            card.locator(".re-sku button[data-step='1']").first.click()
            expect(page.locator(".re-check")).to_contain_text("已全部分配")
            page.locator("[data-split]").click()
            third=page.locator(".re-destination").nth(1)
            third.locator(".re-note textarea").fill("临时地址")
            third.locator(".re-extras summary").click()
            third.locator('[data-gift="2"] input').fill("4")
            page.once("dialog",lambda d:d.accept())
            third.locator("header button").click()
            expect(card.locator(".re-note textarea")).to_have_value("第二包独立包装")
            expect(page.locator(".re-check")).to_contain_text("加赠 6 件")
            expect(page.locator(".re-tally")).to_contain_text("分寄 13 件")
            expect(page.locator(".re-first")).to_contain_text("× 4")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            page.locator(".re-destinations").screenshot(path=str(qa/f"split-{width}.png"))
            with page.expect_response(lambda r:r.url==base+"/api/shipments" and r.request.method=="POST") as resp:
                page.click("#shipmentForm button[type=submit]")
            assert resp.value.status==201,resp.value.text()[:120]
            page.wait_for_selector(".re-ticket",state="detached")
            batch=db.list_shipments(users["store"],{})
            assert len(batch)==2
            actual={r["address"]:(r["remark"],{i["product_barcode"]:i["quantity"] for i in r["items"] if i["product_category"]=="赠品"}) for r in batch}
            assert actual=={"模拟地址一":("第一包用礼袋",{"DEMO-GIFT-0":2}),
                            "演练地址二":("第二包独立包装",{"DEMO-GIFT-0":1,"DEMO-GIFT-1":3})}
            assert sorted(sum(i["quantity"] for i in r["items"]) for r in batch)==[5,8]
            for r in batch:db.delete_shipment(r["id"],users["store"])
            print(width,"PASS split")
            page.close()
        browser.close()
    httpd.shutdown()
    assert not errors, errors
    print("PASS console")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        run(temp)
