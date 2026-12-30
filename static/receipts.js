/* Pilot is opt-in per authenticated store. The server re-reads every receipt on save. */
window.ReceiptEntry = (() => {
  "use strict";
  function mount(form,photoEnabled=false) {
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
        <button type="button" data-mode="scan">${photoEnabled?"小票录单":"扫码录单"}</button>
      </div>
      <div class="re-body" hidden>
        ${photoEnabled?`<div class="re-photo-tools">
          <button class="btn primary" type="button" data-action="photo"><svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 6h3l2-3h6l2 3h3a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2Z"/><circle cx="12" cy="13" r="4"/></svg><span>拍小票</span></button>
          <button type="button" data-action="album">从相册选</button>
          <input type="file" hidden accept="image/*" aria-label="选择小票照片">
        </div>`:""}
        <div class="re-bar">
          <button class="btn primary" type="button" data-action="camera">
            <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" stroke="currentColor" stroke-width="1.8" fill="none">
              <path d="M3 8V3h5m8 0h5v5m0 8v5h-5M8 21H3v-5M7 7v10m4-10v10m3-10v10m3-10v10"/>
            </svg><span>${photoEnabled?"扫条码":"扫小票"}</span>
          </button>
          <div class="re-code">
            <input class="input" aria-label="银豹小票流水号" placeholder="输入 21 位单据号" inputmode="numeric" autocomplete="off" enterkeyhint="search">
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
    if (photoEnabled) $(".re-photo-tools").append($('[data-action="camera"]'));
    const summary = document.createElement("aside");
    summary.className = "panel panel-pad re-summary";
    sidebar.after(summary);
    let scans = [], scanning = false, pending = false, locked = false, closeCamera, serial = 0;
    let unresolved = false, processingPhoto = false, stopPhoto;
    root.classList.toggle("re-has-photo",photoEnabled);
    const manualFeedback=document.createElement("small");
    manualFeedback.className="re-verify";
    manualFeedback.setAttribute("aria-live","polite");
    orderNo.after(manualFeedback);
    let verified="", checking=null, checkId=0;
    function needsCheck() { return /^([0-9]{16,}|20[0-9 -]{14,}|20[0-9]{6}[0-9A-Za-z -]{10,})$/.test(orderNo.value.trim()); }
    function verification(text,invalid=false) {
      manualFeedback.textContent=text;
      manualFeedback.classList.toggle("bad",invalid);
      orderNo.setAttribute("aria-invalid",String(invalid));
    }
    async function verifyTyped() {
      if(scanning||!needsCheck()||verified===orderNo.value.trim())return true;
      const sn=orderNo.value.trim(), turn=checkId;
      if(!/^[0-9]{21}$/.test(sn)){
        verification("单据号应为 21 位数字，请修改后重查。",true);
        return false;
      }
      if(checking)return checking;
      verification("正在核对销售单据号…");
      checking=(async()=>{
        try{
          await api("/api/receipts/verify",{method:"POST",body:JSON.stringify({sn})});
          if(turn!==checkId||sn!==orderNo.value.trim()||scanning)return false;
          verified=sn;verification("银豹已确认该销售单据");return true;
        }catch(e){
          if(turn===checkId)verification(e.message,true);
          return false;
        }finally{if(turn===checkId)checking=null;}
      })();
      return checking;
    }
    orderNo.addEventListener("input",()=>{checkId++;checking=null;verified="";verification("");});
    orderNo.addEventListener("blur",verifyTyped);
    function validRun(run){return run===serial && scanning && form.isConnected;}
    async function readPhoto(getShot,run){
      if(!validRun(run))return;
      processingPhoto=true;
      statePending(true);
      message("正在识别单据号…");
      try{
        const blob=await getShot();
        if(!validRun(run))return;
        const {sn}=await api("/api/receipts/photo",{method:"POST",headers:{"Content-Type":"image/jpeg"},body:blob});
        if(!validRun(run))return;
        if(!/^[0-9]{21}$/.test(sn))throw Error("未识别到完整单据号，请重拍。");
        processingPhoto=false;
        statePending(false);
        input.value=sn;
        await find();
      }catch(e){
        if(validRun(run)){unresolved=true;message(e.message,true);}
      }finally{
        if(validRun(run)){processingPhoto=false;statePending(false);}
      }
    }
    const album=$('input[type="file"]');
    if(album)album.onchange=()=>{
      const file=album.files[0];album.value="";
      if(!file||locked||!scanning||pending)return;
      stop();
      readPhoto(async()=>{const {photoFile}=await import("./receipt-photo.js?v=1");return photoFile(file);},++serial);
    };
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
      $('[data-action="camera"] span').textContent = camera.hidden ? (photoEnabled?"扫条码":(scans.length ? "再扫一张" : "扫小票")) : "关闭相机";
      if(photoEnabled)$('[data-action="photo"] span').textContent=scans.length?"再拍一张":"拍小票";
      totals();
    }
    function stop() {
      document.removeEventListener("visibilitychange", stop);
      stopPhoto?.();stopPhoto=null;
      closeCamera?.();
      closeCamera = null;
      camera.hidden = true;
      $('[data-action="camera"] span').textContent = photoEnabled?"扫条码":(scans.length ? "再扫一张" : "扫小票");
      totals();
    }
    function statePending(value) {
      pending = value;
      input.readOnly = value;
      $(".re-list").inert = value;
      root.querySelectorAll(".re-photo-tools button").forEach(b=>b.disabled=value);
      $('[data-action="camera"]').disabled = $('[data-action="find"]').disabled = value;
      totals();
    }
    function switchTo(scan) {
      if (locked) return;
      serial++; checkId++; checking=null; processingPhoto=false;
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
      const sn = input.value.normalize("NFKC").replace(/\s+/g,"");
      input.value=sn;
      if (!/^[0-9]{21}$/.test(sn)) {
        input.setAttribute("aria-invalid","true");
        totals();
        message("单据号应为 21 位数字，请核对并修改。", true);
        input.select();
        return;
      }
      input.removeAttribute("aria-invalid");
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
          if (n === 2) throw Error("本店未查到此单，可能输入或识别有误。请修改单据号后重查，刚收银请稍后重试。");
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
        input.setAttribute("aria-invalid","true");
        message(error.status === 0 ? "网络异常，请重新查单。" : error.message, true);
        input.select();
      } finally {
        if (current()) statePending(false);
      }
    }
    input.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); find(); } });
    input.addEventListener("input", ()=>{input.removeAttribute("aria-invalid");totals();});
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
      if (action === "album") {stop();album.click();return;}
      if (action === "photo") {
        stop();const run=++serial;
        try{
          const {camera:open}=await import("./receipt-photo.js?v=1");
          if(!validRun(run)||locked)return;
          stopPhoto=open(form,blob=>{stopPhoto=null;readPhoto(()=>blob,run);},error=>{
            stopPhoto=null;
            if(validRun(run)&&error)message(error,true);
          });
        } catch {message("无法启动相机，请重试或用手输。",true);}
        return;
      }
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
    if(photoEnabled)switchTo(true);
    return {
      verifyTyped,
      busy: () => locked || processingPhoto || (scanning && (pending || !camera.hidden || unresolved || Boolean(input.value.trim()))),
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
