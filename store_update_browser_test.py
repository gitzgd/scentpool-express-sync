"""Optional Playwright regression, using real HTTP + a temporary store. No carrier calls."""
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import server
from database import Database
from pospal_receipts_test import FIRST, SECOND, sample, setup


class LocalHandler(server.Handler):
    def log_message(self, *args):
        pass


def check(browser, base, users, width):
    errors, writes, probes = [], [], []
    initial = server.client_release()
    server.CLIENT_RELEASE = initial
    new = "a" * 24
    page = browser.new_page(viewport={"width": width, "height": 890},
                            is_mobile=width < 600, has_touch=width < 600)
    page.set_default_timeout(4500)
    page.clock.install()
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error"
            and "Failed to load resource" not in m.text else None)

    def observe(req):
        path = urlparse(req.url).path
        if req.method == "POST" and path == "/api/shipments":
            writes.append(req.post_data_json)
        if path == "/submit" and req.resource_type == "fetch":
            probes.append(req)
    page.on("request", observe)

    def load(path="/submit", user="store"):
        server.CLIENT_RELEASE = initial
        page.context.add_cookies([dict(url=base, name="scentpool_session",
                                      value=server.DB.create_session(users[user]["id"]))])
        page.goto(base + path)
        page.evaluate("sessionStorage.clear()")
        page.wait_for_selector(".page-head")
        if path == "/submit" and user == "store":
            page.wait_for_selector(".re-code")
        assert page.locator("html").get_attribute("data-client-release") == initial

    def pending():
        server.CLIENT_RELEASE = new
        page.clock.fast_forward(65000)
        page.locator("#storeUpdateNote").wait_for()
        assert page.locator("html").get_attribute("data-client-release") == initial
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    def updated():
        page.clock.fast_forward(65000)
        page.wait_for_selector('html[data-client-release="' + new + '"] .re-code')
        assert page.evaluate("location.pathname") == "/submit"
        assert page.evaluate("Array.from(document.scripts).every(s=>s.src.endsWith(document.documentElement.dataset.clientRelease))")
        assert page.evaluate("Array.from(document.styleSheets).filter(s=>s.href).every(s=>s.href.endsWith(document.documentElement.dataset.clientRelease))")

    load()
    server.CLIENT_RELEASE = new
    updated()
    assert len(probes) and not probes[-1].header_value("cookie")
    print(width, "idle release and all assets updated")
    load()
    # Real form with receipts, a gift, long text and two destinations.
    page.select_option(".re-settlement", "delegated")
    page.locator(".re-settlement").blur()
    pending()
    for i, sn in enumerate((FIRST, SECOND), 1):
        page.fill(".re-code input", sn)
        page.click("[data-action=find]")
        page.wait_for_selector(f'[data-ticket="{i-1}"]')
    page.locator(".re-list input").first.fill("2")
    page.fill("#recipient_name", "模拟收件人测试长名称")
    page.fill("#phone", "13800000000")
    page.fill("#address", "合成详细地址" * 12)
    page.fill("#remark", "验收备注" * 25)
    page.click(".re-extras summary")
    page.locator("[data-gift] [data-step='1']").first.click()
    page.click("[data-split]")
    for node, value in zip(page.locator(".re-contact input, .re-destination textarea").all(),
                           ["模拟第二地址", "13900000000", "合成分寄地点" * 10]):
        node.fill(value)
    page.locator(".re-delivery-lines [data-step='1']").first.click()
    page.locator(".re-destination .re-extras summary").click()
    page.locator(".re-destination [data-gift] input").first.fill("3")
    page.locator(".re-destination .re-note textarea").fill("模拟独立备注" * 50)
    page.evaluate("document.activeElement.blur()")
    snapshot = "()=>Array.from(document.querySelectorAll('form input,form select,form textarea'),x=>x.value)"
    before = page.evaluate(snapshot)
    pending()
    assert before == page.evaluate(snapshot) and not writes
    assert page.locator(".re-list [data-ticket]").count() == 2
    assert page.locator(".re-delivery-lines input").first.input_value() == "1"
    assert page.locator("[data-gift] input").first.input_value() == "1"
    assert page.locator(".re-settlement").input_value() == "delegated"
    if os.getenv("STORE_UPDATE_PREVIEWS"):
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=str(Path(os.environ["STORE_UPDATE_PREVIEWS"])/f"pending-{width}.png"))
    print(width, "split addresses, partial quantities, multi-receipt, delegation and gift preserved")

    # A failed request keeps its contents. A confirmed request permits one reload.
    fail = True
    def submit(route):
        if fail:
            route.fulfill(status=503, json={"error": "模拟离线"})
        else:
            route.continue_()
    page.route("**/api/shipments", submit)
    page.click("#shipmentForm [type=submit]")
    page.wait_for_selector(".toast.error")
    pending()
    assert page.evaluate(snapshot) == before and len(writes) == 1
    fail = False
    page.click("#shipmentForm [type=submit]")
    page.wait_for_selector(".toast:not(.error)")
    page.wait_for_selector(".re-code")
    updated()
    assert len(writes) == 2 and writes[0] == writes[1]
    assert len(writes[0]["extra_addresses"]) == 1 and writes[0]["settlement"] == "delegated"
    extra = writes[0]["extra_addresses"][0]
    assert extra["remark"] == "模拟独立备注" * 50 and writes[0]["remark"] == "验收备注" * 25
    assert extra["gifts"][0]["quantity"] == 3 and writes[0]["gifts"][0]["quantity"] == 4
    with server.DB.connect_readonly() as conn:
        assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 2
    print(width, "failed submission, retry with same key, two addresses once and safe reload")

    load()
    page.fill(".re-code input", "0"*20+"7")
    page.evaluate("document.activeElement.blur()")
    pending()
    assert page.input_value(".re-code input") == "0"*20+"7"
    load("/returns/new")
    page.fill("#returnRemark", "模拟退货")
    page.locator("#returnRemark").blur()
    pending()
    load("/special/new")
    page.locator("[name=recipient_name]").fill("模拟售后")
    page.locator("[name=recipient_name]").blur()
    pending()
    print(width, "manual entry, returns, after-sales preserved")
    # Typing while a version request is in flight must prevent navigation.
    load()
    held = []
    page.route("**/submit", lambda route: held.append(route) if route.request.resource_type == "fetch" else route.continue_())
    server.CLIENT_RELEASE = new
    with page.expect_request(lambda r: r.resource_type == "fetch" and r.url == base + "/submit"):
        page.clock.fast_forward(65000)
    page.fill("#address", "合成地址")
    page.locator("#address").blur()
    held.pop().continue_()
    page.wait_for_selector("#storeUpdateNote")
    page.unroute("**/submit")
    pending()
    assert page.input_value("#address") == "合成地址"
    assert "合成地址" not in page.evaluate("JSON.stringify([localStorage,sessionStorage])")

    # Hidden and offline pages suspend checks. A failed probe cannot reload.
    load()
    count = len(probes)
    page.evaluate("""() => {
      Object.defineProperty(document, "visibilityState", {configurable:true, value:"hidden"});
      document.dispatchEvent(new Event("visibilitychange"))
    }""")
    server.CLIENT_RELEASE = new
    page.clock.fast_forward(65000)
    assert len(probes) == count
    page.context.set_offline(True)
    page.evaluate("""() => {
      delete document.visibilityState;
      document.dispatchEvent(new Event("visibilitychange"))
    }""")
    page.clock.fast_forward(65000)
    assert len(probes) == count
    page.route("**/submit", lambda route: route.fulfill(status=503, body="unavailable"), times=1)
    with page.expect_response(lambda resp: resp.status == 503 and resp.url == base + "/submit"):
        page.context.set_offline(False)
        page.clock.fast_forward(1000)
    assert page.locator("html").get_attribute("data-client-release") == initial
    updated()
    print(width, "in-flight edit, hidden tab, offline, unavailable release and reconnection passed")

    # An open camera is not an idle screen.
    load()
    page.evaluate("() => {navigator.mediaDevices.getUserMedia=()=>new Promise(()=>{});}")
    page.click("[data-action=photo]")
    page.wait_for_selector("dialog[open]")
    server.CLIENT_RELEASE = new
    page.clock.fast_forward(12000)
    page.wait_for_selector("#storeUpdateNote")
    assert page.is_visible("dialog[open]")
    page.click("dialog button[aria-label=关闭拍照]")
    updated()
    load(user="admin")
    count = len(probes)
    server.CLIENT_RELEASE = new
    page.clock.fast_forward(130000)
    page.wait_for_timeout(100)
    assert len(probes) == count
    assert page.locator("html").get_attribute("data-client-release") == initial
    print(width, "camera preserved and headquarters excluded")
    assert not errors, errors
    page.close()


def main(width):
    from playwright.sync_api import sync_playwright
    previews = os.environ.get("STORE_UPDATE_PREVIEWS", "")
    with tempfile.TemporaryDirectory() as tmp:
        server.DB = db = Database(str(Path(tmp) / "demo.db"))
        users, _ = setup(db)
        db.upsert_product(dict(barcode="TEST-GIFT", name="模拟赠品", category="赠品"))
        a, b = [str(users[k]["store_id"]) for k in ("store", "other")]
        env = dict(STORE_UPDATE_PREVIEWS=previews, SCENTPOOL_POSPAL_ROUTES=json.dumps({
            sid: dict(profile="chain", accounts=["demo"+sid]) for sid in (a,b)}),
            SCENTPOOL_POSPAL_CHAIN_APP_ID="fixture", SCENTPOOL_POSPAL_CHAIN_APP_KEY="fixture",
            SCENTPOOL_SETTLEMENT=json.dumps({a:b}))
        data = sample()
        def fake(account, key, value, deadline):
            return [data[value]] if value in data else []
        with patch.dict(os.environ, env, clear=True), patch.object(server.pospal_receipts, "_query", fake), \
                patch.object(server.receipt_photo, "enabled", return_value=True), \
                server.FixedThreadPoolHTTPServer(("127.0.0.1", 0), LocalHandler, 6) as httpd:
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch()
                    check(browser, f"http://127.0.0.1:{httpd.server_port}", users, width)
                    browser.close()
            finally:
                httpd.shutdown()


if __name__ == "__main__":
    for size in (390, 1440):
        main(size)
