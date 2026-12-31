/* Pilot is opt-in per authenticated store. The server re-reads every receipt on save. */
window.ReceiptEntry = (() => {
  "use strict";
  function mount(form,photoEnabled=false,giftCatalog=[],canDelegate=false) {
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
        ${canDelegate?'<label class="re-owner">收银门店<select class="select re-settlement"><option value="local">本店收银</option><option value="delegated">外派 · 告庄店结算</option></select></label>':""}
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
    const remark=form.querySelector("#remark");
    const noteField=remark.closest(".field");
    remark.maxLength=500;
    remark.placeholder="寄送要求（选填）";
    const giftRows = list => list.map(({barcode,quantity})=>({barcode,quantity}));
    function giftPicker() {
      const gifts = giftCatalog.map(({barcode,name,spec})=>({barcode,name,spec,quantity:0}));
      const selected = () => gifts.filter(g=>g.quantity);
      const extras = document.createElement("details");
      extras.className = "re-extras";
      extras.innerHTML = `<summary><strong>加赠商品</strong><span aria-live="polite"></span><small class="re-gift-preview"></small></summary>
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
      function update(label, assigned) {
        const list=selected(), count=list.reduce((n,g)=>n+g.quantity,0);
        extras.querySelector("summary strong").textContent=label;
        extras.querySelector("summary span").textContent=count?`${list.length} 款 · ${count} 件`:`选填 · ${gifts.length} 款`;
        extras.querySelector(".re-gift-preview").textContent=list.map(g=>g.name+" × "+g.quantity).join("、");
        extras.querySelectorAll("[data-gift]").forEach(el=>{
          const sales=assigned(gifts[el.dataset.gift].barcode);
          el.querySelector(".re-gift-sale").textContent=sales?`本地址小票已含 ${sales} 件`:"";
        });
        return count;
      }
      return {extras,selected,update};
    }
    const primary=giftPicker(), extras=primary.extras;
    const first=document.createElement("div");
    first.className="re-first field full";
    noteField.before(first);
    if(giftCatalog.length)noteField.before(extras);
    // The existing API receives the combined gift quantities and the exact allocation
    // for each extra address. Only the unallocated remainder belongs to address 1.
    function giftTotals(){
      const grouped=new Map();
      for(const picker of [primary,...places.map(p=>p.picker)]){
        for(const g of picker.selected()){
          const prev=grouped.get(g.barcode);
          if(prev)prev.quantity+=g.quantity;
          else grouped.set(g.barcode,{...g});
        }
      }
      return [...grouped.values()];
    }
    const selectedGifts=()=>giftRows(giftTotals());
    let scans = [], pending = false, locked = false, closeCamera, serial = 0;
    let unresolved = false, processingPhoto = false, stopPhoto;
    let choosingFile = false, startingCamera = false;
    const moduleUrl = name => `./${name}.js?v=${document.documentElement.dataset.clientRelease || "1"}`;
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
    if(album)album.oncancel=()=>{choosingFile=false;};
    if(album)album.onchange=()=>{
      choosingFile=false;
      const file=album.files[0];album.value="";
      if(!file||locked||pending)return;
      stop();
      readPhoto(async()=>{const {photoFile}=await import(moduleUrl("receipt-photo"));return photoFile(file);},++serial);
    };
    function message(text, bad = false) {
      $(".re-feedback span").textContent = text;
      $(".re-feedback").classList.toggle("re-error", bad);
    }

    const destinations=document.createElement("section");
    destinations.className="re-destinations field full";
    destinations.innerHTML=`<div class="re-cards"></div>
      <button type="button" class="btn secondary" data-split>＋ 拆分快递地址</button>
      <div class="re-check" role="status"></div>`;
    noteField.after(destinations);
    const split=destinations.querySelector("[data-split]"), cards=destinations.querySelector(".re-cards");
    const check=destinations.querySelector(".re-check");
    const settlement=root.querySelector(".re-settlement");
    const places=[];
    let splitOK=true, signature="", choices=[];
    function makeCard() {
      if(locked||pending||places.length>=9)return;
      const card=document.createElement("div");
      card.className="re-destination";
      card.innerHTML=`<header><strong></strong><button type="button" class="btn secondary small">移除</button></header>
        <div class="re-contact"><label>姓名<input class="input" maxlength="100" required autocomplete="off"></label>
        <label>联系电话<input class="input" inputmode="tel" maxlength="80" required autocomplete="off"></label></div>
        <label>快递地址<textarea class="textarea" maxlength="1000" rows="2" required autocomplete="off"></textarea></label>
        <div class="re-delivery-lines"></div>
        <label class="re-note"><span></span><textarea class="textarea" maxlength="500" rows="2" placeholder="寄送要求（选填）" autocomplete="off"></textarea></label>`;
      const picker=giftPicker(), note=card.querySelector(".re-note textarea");
      if(giftCatalog.length)card.querySelector(".re-note").before(picker.extras);
      const place={card,picker,note,qty:new Map(),fields:card.querySelectorAll(".re-contact input,textarea")};
      places.push(place);
      cards.appendChild(card);
      signature="";
      card.querySelector("header button").onclick=()=>{
        if(locked||pending)return;
        if((picker.selected().length||[...place.fields].some(f=>f.value)||[...place.qty.values()].some(Boolean)) &&
          !confirm(`移除地址 ${places.indexOf(place)+2}？小票商品退回地址 1，本地址的赠品和备注将删除。`))return;
        places.splice(places.indexOf(place),1);
        card.remove();totals();
      };
      totals();
      place.fields[0].focus({preventScroll:true});
      place.fields[0].scrollIntoView({block:"center"});
    }
    split.onclick=makeCard;
    function distribute(items,count,left,added) {
      splitOK=true;
      if(settlement)settlement.disabled=locked||pending||processingPhoto||scans.length>0||!camera.hidden;
      destinations.hidden=!scans.length&&!places.length;
      split.disabled=locked||pending||count<=places.length+1||places.length>=9;
      receiver.querySelector("h2").textContent=places.length?"地址 1 · 收件信息":"收件信息";
      noteField.querySelector("label").textContent=places.length?"地址 1 备注":"备注";
      const remaining=barcode=>(items.get(barcode)?.quantity||0)-places.reduce((n,p)=>n+(p.qty.get(barcode)||0),0);
      const firstGifts=primary.update(places.length?"地址 1 加赠":"加赠商品",remaining);
      if(!places.length){first.replaceChildren();check.textContent="";return;}
      choices=Array.from(items,([barcode,x])=>({barcode,...x,key:barcode}));
      const fingerprint=JSON.stringify(choices.map(x=>[x.key,x.name,x.quantity]));
      for(const [i,p] of places.entries()){
        if(fingerprint!==signature) {
          const keep=new Set(choices.map(x=>x.key));
          for(const k of p.qty.keys())if(!keep.has(k))p.qty.delete(k);
          const box=p.card.querySelector(".re-delivery-lines");
          box.innerHTML=choices.map((x,j)=>`<div class="re-sku" data-sku="${j}">
            <span>${escapeHtml(x.name)}</span>
            <div class="re-count"><button type="button" data-step="-1" aria-label="减少分配">−</button>
            <input inputmode="numeric" aria-label="分配 ${escapeHtml(x.name)}" value="${p.qty.get(x.key)||0}">
            <button type="button" data-step="1" aria-label="增加分配">+</button></div></div>`).join("");
          p.inputs=Array.from(box.querySelectorAll("input"));
          p.inputs.forEach((el,j)=>{
            const x=choices[j];
            const change=v=>{
              const others=places.reduce((n,a)=>n+(a===p?0:a.qty.get(x.key)||0),0);
              const q=Math.min(Math.max(x.quantity-others,0), Math.max(0,v));
              p.qty.set(x.key,q);el.value=String(q);totals();
            };
            el.onfocus=()=>el.select();
            el.oninput=()=>{let v=el.value.normalize("NFKC").trim();if(!/^[0-9]{0,6}$/.test(v)){el.value=p.qty.get(x.key)||0;return;}change(Number(v));if(!v)el.select();};
            el.onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();el.blur();}};
            for(const b of el.parentNode.querySelectorAll("button"))b.onclick=()=>change((p.qty.get(x.key)||0)+Number(b.dataset.step));
          });
        }
        const subtotal=choices.reduce((n,x)=>n+(p.qty.get(x.key)||0),0);
        const bonus=p.picker.update(`地址 ${i+2} 加赠`,barcode=>p.qty.get(barcode)||0);
        p.card.querySelector(".re-note span").textContent=`地址 ${i+2} 备注`;
        if(!subtotal)splitOK=false;
        p.card.querySelector("header strong").textContent=`地址 ${i+2} · ${subtotal} 件${bonus?" + 赠 "+bonus+" 件":""}`;
      }
      signature=fingerprint;
      let remain=0,more=false;
      const lines=choices.map((x,j)=>{
        const free=remaining(x.barcode);
        for(const p of places){
          const el=p.inputs[j];
          el.previousElementSibling.disabled=!p.qty.get(x.key);
          el.nextElementSibling.disabled=free<=0;
        }
        if(free<0)more=true;
        remain+=free;
        return `<div class="re-sku"><span>${escapeHtml(x.name)}</span><b>× ${free}</b></div>`;
      }).join("");
      first.innerHTML=`<strong>地址 1 · ${remain} 件${firstGifts?" + 赠 "+firstGifts+" 件":""}</strong><small>剩余商品自动分配</small>`+lines;
      splitOK=splitOK&&!more&&remain>0;
      const prior=scans.flatMap(t=>t.lines).reduce((n,l)=>n+l.allocated,0);
      check.classList.toggle("error",!splitOK);
      check.textContent=(splitOK?`${places.length+1} 个地址 · 本次寄 ${count} 件${added?" + 加赠 "+added+" 件":""}`:
        more?"超出本次邮寄数量，请减少分配。":"每个地址至少分配 1 件小票商品。")+
        `\n小票净购 ${count+left+prior} 件${prior?" · 此前已分配 "+prior+" 件":""} · ${left?"还有 "+left+" 件本次不寄":"已全部分配"}`;
    }
    function options(){
      const data={};
      if(settlement?.value==="delegated")data.settlement="delegated";
      if(places.length)data.extra_addresses=places.map(p=>{
        const rows=choices.filter(x=>p.qty.get(x.key)>0)
          .map(x=>({barcode:x.barcode,quantity:p.qty.get(x.key)}));
        return {recipient_name:p.fields[0].value.trim(),phone:p.fields[1].value.trim(),address:p.fields[2].value.trim(),items:rows,gifts:giftRows(p.picker.selected()),remark:p.note.value.trim()};
      });
      return data;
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
      const picked=giftTotals();
      const added=picked.reduce((n,g)=>n+g.quantity,0);
      const total=count+added;
      distribute(items,count,left,added);
      if(picked.some(g=>g.quantity>999999)){
        splitOK=false;
        check.classList.add("error");
        check.textContent="同款赠品合计不能超过 999999 件。";
      }
      $(".re-tally").hidden = !scans.length;
      $(".re-tally").innerHTML = `<b>${scans.length} 张小票 · ${places.length?"分寄":"合寄"} ${total} 件</b><span>${added?`含加赠 ${added} 件`:""}${added&&left?" · ":""}${left?`本次不寄 ${left} 件`:""}</span>`;
      const kinds = new Set([...items.keys(), ...picked.map(g=>g.barcode)]).size;
      const rows = list => `<ul class="summary-list">${list.map(row=>`<li><strong>${escapeHtml(row.name)}</strong><span class="count-pill">× ${row.quantity}</span></li>`).join("")}</ul>`;
      const detail = (count ? rows(Array.from(items.values())) : '<p class="muted">查询小票后，在这里核对商品和数量。</p>') +
        (added ? `<div class="re-extra-summary"><b>额外赠送 · ${added} 件</b>${rows(picked)}</div>` : "");
      summary.innerHTML = `<div class="section-title"><h2>${places.length?"分寄合计":"合寄明细"}</h2><span class="count-pill">${kinds} 款 · ${total} 件</span></div>${detail}`;
      $(".re-mobile summary").textContent=places.length?"查看分寄合计":"查看合寄明细";
      $(".re-mobile").hidden = !count;
      $(".re-mobile div").innerHTML = detail;
      if (!locked) {
        submit.textContent = places.length ? `提交 ${places.length+1} 个地址 · ${total} 件` : count ? `提交总部 · ${total} 件` : "提交总部";
        submit.disabled = !splitOK || pending || unresolved || Boolean(input.value.trim()) || !count || scans.some(t=>!t.lines.some(l=>l.quantity)) || !camera.hidden;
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
      destinations.inert=value||locked;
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
          t = await api("/api/receipts/lookup", {method:"POST", body:JSON.stringify(settlement?.value==="delegated"?{sn,settlement:"delegated"}:{sn})});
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
      if (action === "album") {stop();choosingFile=true;album.click();return;}
      if (action === "photo") {
        stop();const run=++serial;
        startingCamera=true;
        try{
          const {camera:open}=await import(moduleUrl("receipt-photo"));
          if(!validRun(run)||locked)return;
          stopPhoto=open(form,blob=>{stopPhoto=null;readPhoto(()=>blob,run);},error=>{
            stopPhoto=null;
            if(validRun(run)&&error)message(error,true);
          });
        } catch {message("无法启动相机，请重试或用手输。",true);}
        finally { startingCamera=false; }
        return;
      }
      if (action === "dismiss") {
        serial++; input.value = ""; unresolved = false;
        input.removeAttribute("aria-invalid");message(""); totals();input.focus();return;
      }
      if (action === "camera") {
        if (!camera.hidden) return stop();
        const run = ++serial;
        startingCamera=true;
        try { await import(moduleUrl("receipt-camera")); }
        catch { return message("扫码组件未加载，请使用扫码枪或输入流水号。", true); }
        finally { startingCamera=false; }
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
      selectedGifts,options,
      hasDraft: () => places.length || scans.length || selectedGifts().length || input.value.trim(),
      working: () => locked || processingPhoto || pending || !camera.hidden || Boolean(stopPhoto) || choosingFile || startingCamera,
      busy: () => locked || processingPhoto || pending || !camera.hidden || unresolved || Boolean(input.value.trim()),
      lock(value) { locked = value; root.inert = value; destinations.inert=value; extras.inert=value || pending; },
      selection() {
        if (!splitOK || !scans.length || scans.some(t => !t.lines.some(l => l.quantity))) {
          message(scans.length ? "每张小票至少寄一件，不寄的请移除。" : "请先拍小票或输入单据号查询。", true);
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
