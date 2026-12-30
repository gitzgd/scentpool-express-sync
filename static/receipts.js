/* Pilot is opt-in per authenticated store. The server re-reads every receipt on save. */
window.ReceiptEntry = (() => {
  "use strict";
  function mount(form) {
    const orderNo = form.querySelector("#store_order_no");
    const manualItems = form.querySelector("#itemsBox");
    const submit = form.querySelector('[type="submit"]');
    const hint = form.querySelector(".split-actions .mini");
    const sidebar = form.closest(".grid-2").querySelector("aside");
    const manual = [manualItems, orderNo.closest(".field"), form.querySelector("#addItemBtn").parentNode, hint, sidebar];
    const root = document.createElement("section");
    root.className = "receipt-entry";
    root.innerHTML = `
      <div class="re-tabs" aria-label="录单方式">
        <button type="button" data-mode="manual">人工录单</button>
        <button type="button" data-mode="scan">扫码录单</button>
      </div>
      <div class="re-body" hidden>
        <div class="re-bar">
          <button class="btn primary" type="button" data-action="camera">
            <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" stroke="currentColor" stroke-width="1.8" fill="none">
              <path d="M3 8V3h5m8 0h5v5m0 8v5h-5M8 21H3v-5M7 7v10m4-10v10m3-10v10m3-10v10"/>
            </svg><span>扫小票</span>
          </button>
          <div class="re-code">
            <input class="input" aria-label="银豹小票流水号" placeholder="扫码枪或输入 21 位流水号" inputmode="numeric" autocomplete="off" enterkeyhint="search">
            <button type="button" data-action="find">查单</button>
          </div>
        </div>
        <div class="re-camera" hidden>
          <div class="re-video"></div><div class="re-finder"></div>
          <p>将小票底部条码横向放入框内</p>
        </div>
        <div class="re-feedback">
          <span role="status" aria-live="polite"></span>
          <button type="button" data-action="dismiss" hidden>清除</button>
        </div>
        <div class="re-list"></div>
        <div class="re-tally" hidden></div>
        <details class="re-mobile" hidden><summary>查看合寄明细</summary><div></div></details>
      </div>`;
    form.prepend(root);
    const $ = sel => root.querySelector(sel);
    const input = $(".re-code input"), camera = $(".re-camera");
    const summary = document.createElement("aside");
    summary.className = "panel panel-pad re-summary";
    sidebar.after(summary);
    let scans = [], scanning = false, pending = false, locked = false, closeCamera, serial = 0;
    let unresolved = false;
    function message(text, bad = false) {
      $(".re-feedback span").textContent = text;
      $(".re-feedback").classList.toggle("re-error", bad);
    }
    function totals() {
      const items = new Map();
      let count = 0, left = 0;
      for (const t of scans) for (const l of t.lines) {
        left += l.available - l.quantity;
        if (!l.quantity) continue;
        count += l.quantity;
        const prior = items.get(l.barcode);
        items.set(l.barcode, { name:l.name, quantity:l.quantity + (prior?.quantity || 0) });
      }
      $(".re-tally").hidden = !scans.length;
      $(".re-tally").innerHTML = `<b>${scans.length} 张小票 · 合寄 ${count} 件</b><span>本次不寄 ${left} 件</span>`;
      summary.innerHTML = `<div class="section-title"><h2>合寄明细</h2><span class="count-pill">${items.size} 款 · ${count} 件</span></div>
        ${count ? `<ul class="summary-list">${Array.from(items.values(), row =>
          `<li><strong>${escapeHtml(row.name)}</strong><span class="count-pill">× ${row.quantity}</span></li>`).join("")}</ul>` :
          '<p class="muted">扫入小票后，同款商品自动合并。</p>'}`;
      $(".re-mobile").hidden = !count;
      $(".re-mobile div").innerHTML = summary.querySelector("ul")?.outerHTML || "";
      if (scanning && !locked) {
        submit.textContent = count ? `提交总部 · ${count} 件` : "提交总部";
        submit.disabled = pending || unresolved || Boolean(input.value.trim()) || !count || !camera.hidden;
      }
      $('[data-action="dismiss"]').hidden = !unresolved && !input.value;
    }
    function line(l, ti, li) {
      const detail = [`购买 ${l.purchased}`, l.refunded && `已退 ${l.refunded}`, l.allocated && `已分配 ${l.allocated}`].filter(Boolean);
      const name = escapeHtml(l.name);
      return `<div class="re-line" data-line="${li}">
        <div><b>${name}</b><small>${detail.join(" · ")} · 可寄 ${l.available}</small></div>
        <div class="re-count">
          <button type="button" data-action="minus" aria-label="少寄一件 ${name}">−</button>
          <input type="text" inputmode="numeric" autocomplete="off" aria-label="小票 ${ti+1} ${name} 邮寄数量" value="${l.quantity}">
          <button type="button" data-action="plus" aria-label="多寄一件 ${name}">+</button>
        </div></div>`;
    }
    function limits(el, item) {
      el.querySelector('[data-action="minus"]').disabled = item.quantity === 0;
      el.querySelector('[data-action="plus"]').disabled = item.quantity >= item.available;
      el.querySelector("input").disabled = !item.available;
      el.classList.toggle("re-less", item.quantity < item.available);
    }
    function draw() {
      $(".re-list").innerHTML = scans.map((t, i) => `<section class="re-ticket" data-ticket="${i}">
        <div class="re-head"><strong>小票 ${i+1}</strong><code>${escapeHtml(t.sn)}</code>
          <button type="button" data-action="remove" aria-label="移除小票 ${i+1}">移除</button></div>
        ${t.previous.length ? `<details><summary>已关联 ${t.previous.length} 单，仅可寄剩余商品</summary>${t.previous.map(escapeHtml).join("、")}</details>` : ""}
        <div class="re-tools"><span>本次邮寄</span><button type="button" data-action="all">全部邮寄</button>
          <button type="button" data-action="zero">清零</button></div>
        ${t.lines.map((l, j) => line(l, i, j)).join("")}
      </section>`).join("");
      root.querySelectorAll("[data-line]").forEach(el => limits(el, scans[el.closest("[data-ticket]").dataset.ticket].lines[el.dataset.line]));
      $('[data-action="camera"] span').textContent = camera.hidden ? (scans.length ? "再扫一张" : "扫小票") : "关闭相机";
      totals();
    }
    function stop() {
      document.removeEventListener("visibilitychange", stop);
      closeCamera?.();
      closeCamera = null;
      camera.hidden = true;
      $('[data-action="camera"] span').textContent = scans.length ? "再扫一张" : "扫小票";
      totals();
    }
    function statePending(value) {
      pending = value;
      input.readOnly = value;
      $(".re-list").inert = value;
      $('[data-action="camera"]').disabled = $('[data-action="find"]').disabled = value;
      totals();
    }
    function switchTo(scan) {
      if (locked) return;
      serial++;
      scanning = scan;
      statePending(false);
      stop();
      manual.forEach(el => { el.hidden = scan; el.classList.toggle("re-off", scan); });
      orderNo.disabled = scan;
      manualItems.querySelectorAll("input,select").forEach(control => { control.disabled = scan; });
      root.querySelectorAll("[data-mode]").forEach(b => b.setAttribute("aria-pressed", String((b.dataset.mode === "scan") === scan)));
      $(".re-body").hidden = summary.hidden = !scan;
      submit.disabled = false;
      submit.textContent = "提交总部";
      input.disabled = !scan;
      if (scan) {
        if (!unresolved) message("可连续添加多张小票，寄往同一地址。");
        draw();
        if (matchMedia("(pointer:fine)").matches) input.focus({preventScroll:true});
      }
    }
    async function find() {
      if (!scanning || locked || pending) return;
      stop();
      const sn = input.value.trim();
      if (!/^[0-9]{21}$/.test(sn)) {
        totals();
        message("请扫完整的 21 位小票流水号。", true);
        input.select();
        return;
      }
      if (scans.some(t => t.sn === sn)) {
        input.value = "";
        unresolved = false;
        message("这张小票已添加，邮寄数量保持不变。");
        totals();
        return;
      }
      if (scans.length >= 8) { message("一次最多合寄 8 张小票。", true); return; }
      const run = ++serial;
      const current = () => root.isConnected && serial === run;
      statePending(true);
      message("正在向银豹查单…");
      try {
        let t;
        for (let n = 0; n < 3; n++) {
          t = await api("/api/receipts/lookup", {method:"POST", body:JSON.stringify({sn})});
          if (!current()) return;
          if (!t.pending) break;
          if (n === 2) throw Error("暂未查到这张小票，请核对门店或稍后再查。");
          message(`小票可能还在上传，正在重试（${n+1}/2）…`);
          await new Promise(r => setTimeout(r, n ? 2300 : 1100));
          if (!current()) return;
        }
        if (!current()) return;
        if (t.sn !== sn || scans.some(r => r.uid === t.uid)) throw Error("单据不一致或已添加，请核对。");
        if (!t.lines.some(l => l.available > 0)) throw Error("没有剩余可寄商品。" + t.previous.join("、"));
        t.lines.forEach(l => { l.quantity = l.available; });
        scans.push(t);
        input.value = "";
        unresolved = false;
        message(`已添加小票 ${scans.length}，可调整数量或继续扫码。`);
        draw();
        if (matchMedia("(pointer:fine)").matches) input.focus({preventScroll:true});
      } catch (error) {
        if (!current()) return;
        unresolved = true;
        message(error.status === 0 ? "网络异常，请重新查单。" : error.message, true);
        input.select();
      } finally {
        if (current()) statePending(false);
      }
    }
    input.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); find(); } });
    input.addEventListener("input", totals);
    function edit(event, action) {
      const el = event.target.closest("[data-line]");
      if (!el || pending || locked) return;
      const l = scans[el.closest("[data-ticket]").dataset.ticket].lines[el.dataset.line];
      const box = el.querySelector("input");
      const value = action === "minus" ? l.quantity-1 : action === "plus" ? l.quantity+1 : Number(box.value);
      if (!Number.isInteger(value) || value < 0 || value > l.available || (!action && !/^\d*$/.test(box.value))) {
        box.value = l.quantity;
        message(`这款最多可寄 ${l.available} 件。`, true);
        return;
      }
      l.quantity = value;
      if (action || box.value !== "") box.value = value;
      limits(el, l);
      totals();
    }
    $(".re-list").addEventListener("input", e => edit(e));
    $(".re-list").addEventListener("focusout", e => { if (e.target.tagName === "INPUT" && !e.target.value) e.target.value = "0"; });
    $(".re-list").addEventListener("keydown", e => { if (e.target.tagName === "INPUT" && e.key === "Enter") { e.preventDefault(); e.target.blur(); } });
    root.addEventListener("click", async e => {
      const b = e.target.closest("button");
      if (!b || locked) return;
      if (b.dataset.mode) {
        if (b.getAttribute("aria-pressed") !== "true") switchTo(b.dataset.mode === "scan");
        return;
      }
      if (pending) return;
      const action = b.dataset.action;
      if (action === "find") return find();
      if (action === "dismiss") {
        serial++; input.value = ""; unresolved = false;
        message("可继续扫码。"); totals(); return;
      }
      if (action === "camera") {
        if (!camera.hidden) return stop();
        const run = ++serial;
        try { await import("./receipt-camera.js?v=1"); }
        catch { return message("扫码组件未加载，请使用扫码枪或输入流水号。", true); }
        if (run !== serial || !root.isConnected || !scanning || locked) return;
        camera.hidden = false;
        document.addEventListener("visibilitychange", stop, {once:true});
        b.querySelector("span").textContent = "关闭相机";
        totals();
        closeCamera = window.ReceiptCamera.open($(".re-video"), code => {
          stop(); input.value = code; find();
        }, text => { stop(); message(text, true); });
        return;
      }
      if (action === "minus" || action === "plus") return edit(e, action);
      const i = Number(b.closest("[data-ticket]")?.dataset.ticket);
      if (!scans[i]) return;
      if (action === "remove") scans.splice(i,1);
      if (action === "all" || action === "zero") scans[i].lines.forEach(l => { l.quantity = action === "all" ? l.available : 0; });
      if (!unresolved) message(scans.length ? "已更新合寄清单。" : "可扫码添加小票。");
      draw();
    });
    switchTo(false);
    return {
      busy: () => locked || (scanning && (pending || !camera.hidden || unresolved || Boolean(input.value.trim()))),
      lock(value) { locked = value; root.inert = value; },
      selection() {
        if (!scanning) return null;
        if (!scans.length || scans.some(t => !t.lines.some(l => l.quantity))) {
          message("每张小票至少寄一件，不寄的请移除。", true);
          root.scrollIntoView({block:"start"});
          return false;
        }
        return scans.map(({sn, uid, lines}) => ({
          sn, uid, lines:lines.map(({barcode, product_uid, purchased, refunded, allocated, quantity}) =>
            ({barcode, product_uid, purchased, refunded, allocated, quantity}))
        }));
      }
    };
  }
  return {mount};
})();
