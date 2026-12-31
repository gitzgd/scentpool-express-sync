// Check the public HTML shell only. No auth refresh, order data or upstream calls.
window.StoreUpdate = (() => {
  "use strict";
  const current = document.documentElement.dataset.clientRelease;
  const valid = /^[a-f0-9]{24}$/;
  const pollMs = 60000, quietMs = 10000;
  let initialized = false, timer, checking = false, pending = false, reloading = false;
  let lastAction = Date.now(), composing = false, touchedField = null;

  function watching() {
    return initialized && valid.test(current) && state.user?.role === "staff" && state.user.store_kind === "store"
      && document.visibilityState === "visible" && navigator.onLine !== false && !reloading;
  }

  function hasItems(rows) {
    return rows.length !== 1 || rows.some(row => row.category || row.barcode || Number(row.quantity) !== 1);
  }

  function filled(form) {
    // Includes browser autofill and typed values that haven't emitted "change".
    return [...form.querySelectorAll("input,textarea,select")].some(el => {
      if (el.type === "number") return el.value !== "1";
      if (el.matches(".re-gift-options input")) return el.value !== "0";
      if (el.matches(".re-settlement")) return el.value !== "local";
      if (el.name === "shipment_type") return el.value !== "resend";
      return Boolean(el.value);
    });
  }

  function inUse() {
    if (activeDataLoads || activeWrites || activeConfirmations.size || composing ||
        (touchedField && touchedField === document.activeElement) ||
        document.querySelector('dialog[open], [role="dialog"], [aria-busy="true"], fieldset:disabled, tr[data-dirty="1"]')) return true;
    if (state.editingShipmentId || state.editingShipmentRemarkId || state.editingShipmentShippingId) return true;
    const shipment = document.getElementById("shipmentForm"), receipt = shipment?.receipts;
    if (shipment && state.user.receipt_scan && !receipt && !shipment.dataset.manual) return true;
    if (receipt?.working() || receipt?.busy() || receipt?.hasDraft()) return true;
    if ([shipment, document.getElementById("returnForm"), document.getElementById("specialShipmentForm")]
        .some(form => form && filled(form))) return true;
    // Renders can replace a form. Retained drafts on other store screens also count.
    if (hasItems(state.submitItems) || hasItems(state.returnItems)) return true;
    if (!shipment && Object.values(state.submitDraft).some(Boolean)) return true;
    if (!document.getElementById("returnForm") && Object.values(state.returnDraft).some(Boolean)) return true;
    if (specialDraft && (specialDraft.items.length || specialDraft.shipment_type !== "resend" ||
        Object.entries(specialDraft).some(([key,v]) => !["items","shipment_type","store_id","submission_key"].includes(key) && v))) return true;
    return ["shipment","return"].some(kind => sessionStorage.getItem("scentpool_submission:" + state.user.id + ":" + kind));
  }

  function notice() {
    const prior = document.getElementById("storeUpdateNote");
    if (!pending || !watching()) { prior?.remove(); return; }
    const head = document.querySelector(".page-head > div");
    if (prior || !head) return;
    const tag = document.createElement("small");
    tag.id = "storeUpdateNote";
    tag.setAttribute("role","status");
    tag.textContent = "新版已就绪，完成当前操作后自动更新";
    head.append(tag);
  }

  function schedule(delay) {
    clearTimeout(timer);
    timer = null;
    if (watching() && !checking) timer = setTimeout(check, delay);
  }

  async function check() {
    timer = null;
    if (!watching() || checking) return;
    const epoch = pageEpoch, controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    checking = true;
    try {
      const response = await fetch("/submit", {cache:"no-store", credentials:"omit", redirect:"error", signal:controller.signal});
      if (!response.ok || !response.headers.get("Content-Type")?.startsWith("text/html")) return;
      const html = await response.text();
      const next = html.match(/data-client-release="([a-f0-9]{24})"/)?.[1];
      if (!next || !html.includes("/static/app.js?v=" + next) || !watching() || epoch !== pageEpoch) return;
      pending = next !== current;
      // Re-check synchronously AFTER the network wait. Never schedule an unconditional reload.
      if (!pending || Date.now() - lastAction < quietMs || inUse()) return;
      const key = "scentpool_last_client_reload";
      if (Date.now() - Number(sessionStorage.getItem(key) || 0) < 120000) return;
      sessionStorage.setItem(key, String(Date.now()));
      reloading = true;
      location.reload();
    } catch {
      // A failed check (including denied storage) must not interfere with order entry.
      reloading = false;
    } finally {
      clearTimeout(timeout);
      checking = false;
      notice();
      schedule(pending && Date.now() - lastAction < quietMs ? quietMs : pollMs);
    }
  }

  function interact(e) {
    lastAction = Date.now();
    if (e.type === "compositionstart") composing = true;
    if (e.type === "compositionend" || e.type === "focusout") composing = false;
    if (e.type === "focusout") touchedField = null;
    else if (e.target.matches?.("input,textarea,select,[contenteditable=true]")) touchedField = e.target;
    if (pending) schedule(quietMs + 100);
  }
  for (const event of ["pointerdown","keydown","input","change","submit","compositionstart","compositionend","focusout"]) {
    document.addEventListener(event, interact, true);
  }
  function resume() { schedule(300); }
  document.addEventListener("visibilitychange", resume);
  window.addEventListener("online", resume);
  window.addEventListener("pageshow", e => { if (e.persisted) { reloading=false; resume(); } });
  window.addEventListener("pagehide", () => clearTimeout(timer));
  return {sync() {
    initialized = true;
    if (!watching()) { schedule(pollMs); return; }
    notice();
    if (pending || !timer) schedule(pending ? quietMs : 1000);
  }};
})();
