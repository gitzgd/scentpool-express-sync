/* Pilot is opt-in per authenticated store. The server re-reads every receipt on save. */
window.ReceiptEntry = (() => {
  "use strict";
  function mount(form,photoEnabled=false,giftCatalog=[]) {
    const orderNo = form.querySelector("#store_order_no");
    const manualItems = form.querySelector("#itemsBox");
    const submit = form.querySelector('[type="submit"]');
    const hint = form.querySelector(".split-actions .mini");
    const sidebar = form.closest(".grid-2").querySelector("aside");
    // Remove free-form product rows once the authorized receipt view is mounted.
    [manualItems, orderNo.closest(".field"), form.querySelector("#addItemBtn").parentNode, hint].forEach(el=>el.remove());
    const root = document.createElement("section");
    root.className = "receipt-entry";
    root.innerHTML = `
      <div class="re-body">
        <div class="re-code">
          <input class="input" aria-label="银豹单据号" placeholder="输入 21 位单据号" type="text" inputmode="numeric" autocomplete="off" enterkeyhint="search" spellcheck="false">
          <button type="button" class="btn primary" data-action="find">查询</button>
        </div>
        <div class="re-photo-tools">
          ${photoEnabled?`<button class="btn primary" type="button" data-action="photo">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true"><path d="M4 6h3l2-3h6l2 3h3a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2Z"/><circle cx="12" cy="13" r="4"/></svg><span>拍小票</span></button>
            <button class="btn secondary" type="button" data-action="album">相册</button>
            <input type="file" hidden accept="image/*" aria-label="选择小票照片">`:""}
          <button class="btn secondary" type="button" data-action="camera"><span>扫条码</span></button>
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
    const summary = sidebar;
    summary.classList.add("re-summary");
    const receiver = document.createElement("div");
    receiver.className="re-recipient";
    receiver.innerHTML="<h2>收件信息</h2>";
    root.after(receiver);
    const fill=form.querySelector("[data-recipient-action]");
    if(fill)receiver.append(fill);
    const gifts = giftCatalog.map(({barcode,name,spec})=>({barcode,name,spec,quantity:0}));
    const selectedGifts = () => gifts.filter(g=>g.quantity).map(({barcode,quantity})=>({barcode,quantity}));
    const extras = document.createElement("details");
    extras.className = "re-extras";
    extras.innerHTML = `<summary><strong>加赠商品</strong><span aria-live="polite"></span></summary>
      <div class="re-gift-options">${gifts.map((g,i)=>{
        const name=escapeHtml(g.name);
        return `<div class="re-line" data-gift="${i}">
          <div><b>${name}</b>${g.spec?`<small>${escapeHtml(g.spec)}</small>`:""}<small class="re-gift-sale"></small></div>
          <div class="re-count">
            <button type="button" data-step="-1" aria-label="少送一件 ${name}" disabled>−</button>
            <input type="text" inputmode="numeric" aria-label="${name} 加赠数量" autocomplete="off" value="0">
            <button type="button" data-step="1" aria-label="多送一件 ${name}">+</button>
          </div>
        </div>`;
      }).join("")}</div>
      <div role="alert" class="re-gift-error"></div>`;
    const remark=form.querySelector("#remark");
    if(gifts.length)remark.closest(".field").before(extras);
    remark.placeholder="寄送要求（选填）";
    function setGift(e) {
      const el=e.target.closest("[data-gift]");
      if(!el || locked || pending)return;
      const g=gifts[el.dataset.gift], box=el.querySelector("input");
      const step=Number(e.target.dataset.step||0);
      const text=step?String(g.quantity+step):box.value.normalize("NFKC").trim();
      const valid=/^[0-9]{0,6}$/.test(text);
      extras.querySelector(".re-gift-error").textContent=valid?"":"加赠数量请填 0 至 999999 的整数。";
      if(!valid){box.value=g.quantity;box.select();return;}
      g.quantity=Number(text);
      if(step || text)box.value=g.quantity;
      el.querySelector('[data-step="-1"]').disabled=!g.quantity;
      el.querySelector('[data-step="1"]').disabled=g.quantity>=999999;
      el.classList.toggle("re-chosen",g.quantity>0);
      totals();
    }
    extras.addEventListener("click",e=>{if(e.target.closest("[data-step]"))setGift(e);});
    extras.addEventListener("input",setGift);
    extras.addEventListener("focusin",e=>{if(e.target.tagName==="INPUT")e.target.select();});
    extras.addEventListener("focusout",e=>{if(e.target.tagName==="INPUT"&&!e.target.value.trim())e.target.value="0";});
    extras.addEventListener("keydown",e=>{if(e.target.tagName==="INPUT"&&e.key==="Enter"){e.preventDefault();e.target.blur();}});
    let scans = [], pending = false, locked = false, closeCamera, serial = 0;
    let unresolved = false, processingPhoto = false, stopPhoto;
    root.classList.toggle("re-has-photo",photoEnabled);
    function validRun(run){return run===serial && form.isConnected;}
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
      if(!file||locked||pending)return;
      stop();
      readPhoto(async()=>{const {photoFile}=await import("./receipt-photo.js?v=2");return photoFile(file);},++serial);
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
      const picked = gifts.filter(g=>g.quantity);
      const added = picked.reduce((n,g)=>n+g.quantity,0);
      const total = count+added;
      extras.querySelector("summary span").textContent = added ? `${picked.length} 款 · ${added} 件` : `选填 · ${gifts.length} 款`;
      extras.querySelectorAll("[data-gift]").forEach(el=>{
        const sales = items.get(gifts[el.dataset.gift].barcode)?.quantity || 0;
        el.querySelector(".re-gift-sale").textContent=sales?`小票已选 ${sales} 件`:"";
      });
      $(".re-tally").hidden = !scans.length;
      $(".re-tally").innerHTML = `<b>${scans.length} 张小票 · 合寄 ${total} 件</b><span>${added?`含加赠 ${added} 件`:""}${added&&left?" · ":""}${left?`本次不寄 ${left} 件`:""}</span>`;
      const kinds = new Set([...items.keys(), ...picked.map(g=>g.barcode)]).size;
      const rows = list => `<ul class="summary-list">${list.map(row=>`<li><strong>${escapeHtml(row.name)}</strong><span class="count-pill">× ${row.quantity}</span></li>`).join("")}</ul>`;
      const detail = (count ? rows(Array.from(items.values())) : '<p class="muted">查询小票后，在这里核对商品和数量。</p>') +
        (added ? `<div class="re-extra-summary"><b>额外赠送 · ${added} 件</b>${rows(picked)}</div>` : "");
      summary.innerHTML = `<div class="section-title"><h2>合寄明细</h2><span class="count-pill">${kinds} 款 · ${total} 件</span></div>${detail}`;
      $(".re-mobile").hidden = !count;
      $(".re-mobile div").innerHTML = detail;
      if (!locked) {
        submit.textContent = count ? `提交总部 · ${total} 件` : "提交总部";
        submit.disabled = pending || unresolved || Boolean(input.value.trim()) || !count || scans.some(t=>!t.lines.some(l=>l.quantity)) || !camera.hidden;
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
      $('[data-action="camera"] span').textContent = camera.hidden ? ("扫条码") : "关闭相机";
      if(photoEnabled)$('[data-action="photo"] span').textContent=scans.length?"再拍一张":"拍小票";
      totals();
    }
    function stop() {
      document.removeEventListener("visibilitychange", stop);
      stopPhoto?.();stopPhoto=null;
      closeCamera?.();
      closeCamera = null;
      camera.hidden = true;
      $('[data-action="camera"] span').textContent = "扫条码";
      totals();
    }
    function statePending(value) {
      pending = value;
      input.readOnly = value;
      $(".re-list").inert = value;
      extras.inert = value || locked;
      root.querySelectorAll(".re-photo-tools button").forEach(b=>b.disabled=value);
      $('[data-action="camera"]').disabled = $('[data-action="find"]').disabled = value;
      totals();
    }
    async function find() {
      if (locked || pending) return;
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
      message("正在查询银豹…");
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
        if (t.sn !== sn || scans.some(r => r.uid === t.uid && r.source === t.source)) throw Error("单据不一致或已添加，请核对。");
        if (!t.lines.some(l => l.available > 0)) throw Error("没有剩余可寄商品。" + t.previous.join("、"));
        t.lines.forEach(l => { l.quantity = l.available; });
        scans.push(t);
        input.value = "";
        unresolved = false;
        message(`已添加小票 ${scans.length}，可调整数量或继续添加。`);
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
      if (pending) return;
      const action = b.dataset.action;
      if (action === "find") return find();
      if (action === "album") {stop();album.click();return;}
      if (action === "photo") {
        stop();const run=++serial;
        try{
          const {camera:open}=await import("./receipt-photo.js?v=2");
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
        input.removeAttribute("aria-invalid");message(""); totals();input.focus();return;
      }
      if (action === "camera") {
        if (!camera.hidden) return stop();
        const run = ++serial;
        try { await import("./receipt-camera.js?v=1"); }
        catch { return message("扫码组件未加载，请使用扫码枪或输入流水号。", true); }
        if (run !== serial || !root.isConnected || locked) return;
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
      if (!unresolved) message(scans.length ? "已更新合寄清单。" : "");
      draw();
    });
    draw();
    if (matchMedia("(pointer:fine)").matches) input.focus({preventScroll:true});
    return {
      selectedGifts,
      hasDraft: () => scans.length || selectedGifts().length || input.value.trim(),
      working: () => locked || processingPhoto || pending || !camera.hidden,
      busy: () => locked || processingPhoto || pending || !camera.hidden || unresolved || Boolean(input.value.trim()),
      lock(value) { locked = value; root.inert = value; extras.inert=value || pending; },
      selection() {
        if (!scans.length || scans.some(t => !t.lines.some(l => l.quantity))) {
          message("每张小票至少寄一件，不寄的请移除。", true);
          root.scrollIntoView({block:"start"});
          return false;
        }
        return scans.map(({sn, uid, source, lines}) => ({
          sn, uid, source, lines:lines.map(({barcode, product_uid, purchased, refunded, allocated, quantity}) =>
            ({barcode, product_uid, purchased, refunded, allocated, quantity}))
        }));
      }
    };
  }
  return {mount};
})();
