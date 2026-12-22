/* Only for a fresh synthetic fixture. Consumes two local driver handoffs. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require("playwright");

(async () => {
  const manifest = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const origin = new URL(manifest.base_url).origin;
  assert.equal(new URL(origin).hostname, "127.0.0.1");
  assert.equal(manifest.production_ready, false);
  const artifacts = fs.mkdtempSync(path.join(os.tmpdir(), "inventory-driver-synthetic-"));
  const browser = await chromium.launch({headless: true, channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
  try {
    for (const [index, width] of [1440, 390].entries()) {
      const id = manifest.driver_samples[index];
      const context = await browser.newContext({viewport: {width, height: 920}});
      const page = await context.newPage();
      const errors = [], unexpected = [];
      page.on("pageerror", error => errors.push(error.message));
      page.on("request", request => assert.equal(new URL(request.url()).origin, origin));
      page.on("response", response => {
        if (response.status() >= 400 && response.status() !== 401) unexpected.push(response.status());
      });
      page.on("console", message => {
        if (message.type() === "error" && !message.text().includes("401")) errors.push(message.text());
      });
      const capture = async name => {
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
        await page.screenshot({path: path.join(artifacts, width + "-" + name + ".png")});
      };
      await page.goto(origin + "/admin?inventory=1");
      await page.fill('[name="username"]', "admin");
      await page.fill('[type="password"]', "local-demo-only-2026");
      await page.click("#loginForm button");
      await page.waitForSelector(".inventory-plan");
      assert.match(await page.innerText(".inventory-plan"), /DEMO-KM-0/);
      assert.equal(await page.getAttribute('[data-shipment-group="inventory"]', "aria-pressed"), "true");
      await capture("plans");
      await page.click("#previewShippingBatch");
      await page.waitForSelector("#batchProfile");
      assert.equal(await page.inputValue("#batchProfile"), "kunming_sf");
      assert.equal(await page.locator("[data-batch-shipment] [data-driver-delivery]").count(), 2 - index);
      await page.click("#closeBatchPreview");

      await page.goto(origin + "/?inventory_task=" + id);
      await page.waitForSelector("#openTask");
      await capture("detail");
      await page.click("#openTask");
      await page.waitForSelector("[data-inventory-label]");
      assert.equal(await page.locator("[data-inventory-label]").count(), 1);
      await page.click("[data-inventory-label]");
      await page.waitForSelector("#batchProfile");
      assert.equal(await page.inputValue("#batchProfile"), "kunming_sf");
      assert.equal(await page.locator("[data-batch-shipment]").count(), 1);
      await page.locator("[data-batch-shipment]").scrollIntoViewIfNeeded();
      await capture("sf");
      await page.click("[data-batch-shipment] [data-driver-delivery]");
      await page.waitForSelector(".driver-dialog");
      await capture("driver");
      await page.click('.driver-dialog button[type="button"]');
      await page.click(".shipment-actions [data-driver-delivery]");
      await page.fill(".driver-dialog input", "LOCAL-DRIVER-" + id);
      await page.click('.driver-dialog button[type="submit"]');
      await page.waitForSelector(".shipping-cell .tracking-panel");
      assert.match(await page.innerText(".shipping-cell"), /待门店收货/);
      assert.equal(await page.locator("[data-refresh-tracking], [data-inventory-label], [data-cancel-label]").count(), 0);
      await page.locator(".shipping-cell").scrollIntoViewIfNeeded();
      await capture("sent");

      const {task} = await (await context.request.get(origin + "/api/admin/inventory-tasks/" + id)).json();
      const result = await context.request.post(origin + "/api/inventory/v1/dispatches/" + id + "/received", {
        headers: {Authorization: "Bearer " + fs.readFileSync(manifest.token_file, "utf8")},
        data: {reference: task.inventory_source_ref, tracking_no: task.tracking_no}
      });
      assert(result.ok());
      await page.reload();
      await page.waitForSelector(".shipping-cell .tracking-panel");
      assert.match(await page.innerText(".shipping-cell"), /已收货/);
      assert.deepEqual(errors, []);
      assert.deepEqual(unexpected, []);
      await context.close();
      console.log("PASS", width);
    }
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
