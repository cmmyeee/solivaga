import { esc } from "../md.js";

export const $ = (id) => document.getElementById(id);
export const SF_TOKEN = typeof window.__SF_TOKEN__ === "string" ? window.__SF_TOKEN__ : "";

export function toast(msg, isError = false) {
  const el = $("toast");
  if (!el) return;
  el.textContent = String(msg || "");
  el.classList.toggle("err", Boolean(isError));
  el.classList.remove("hidden");
  clearTimeout(window.__toastTimer);
  window.__toastTimer = setTimeout(() => el.classList.add("hidden"), isError ? 4200 : 2800);
}

export async function api(url, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (SF_TOKEN) headers["X-SF-Token"] = SF_TOKEN;
  const res = await fetch(url, { headers, ...opts });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

export function showModal(html) {
  const body = $("modal-body");
  const dlg = $("modal-dialog");
  if (!body || !dlg) return;
  dlg.onclick = null;
  dlg.oncancel = null;
  body.innerHTML = html;
  if (!dlg.open) dlg.showModal();
}

export function closeModal() {
  const dlg = $("modal-dialog");
  if (dlg && dlg.open) dlg.close();
}

export function toggleSwitchHtml(id, checked, label = "") {
  return `<label class="switch">
    <input type="checkbox" id="${id}" ${checked ? "checked" : ""} />
    <span class="switch-track"></span>
    ${label ? `<span>${esc(label)}</span>` : ""}
  </label>`;
}

export function cfgGet(obj, path) {
  let cur = obj;
  for (const seg of String(path).split(".")) {
    if (!cur || typeof cur !== "object" || !(seg in cur)) return undefined;
    cur = cur[seg];
  }
  return cur;
}

export function cfgSet(obj, path, value) {
  const segs = String(path).split(".");
  let cur = obj;
  for (let i = 0; i < segs.length - 1; i += 1) {
    if (!cur[segs[i]] || typeof cur[segs[i]] !== "object") cur[segs[i]] = {};
    cur = cur[segs[i]];
  }
  cur[segs[segs.length - 1]] = value;
}

export function cacheHitStats(usageItems) {
  const items = usageItems || [];
  const agg = (arr) => {
    let pt = 0;
    let ct = 0;
    let latSum = 0;
    let calls = 0;
    for (const u of arr) {
      pt += Number(u.prompt_tokens || 0);
      ct += Number(u.cached_tokens || 0);
      calls += Number(u.calls || 0);
      latSum += Number(u.avg_latency_ms || 0) * Number(u.calls || 0);
    }
    return {
      pt,
      ct,
      hitPct: pt > 0 ? Math.round((ct / pt) * 100) : 0,
      avgMs: calls > 0 ? Math.round(latSum / calls) : 0,
      calls,
    };
  };
  const plannerItems = items.filter((u) => u.role === "planner");
  return agg(plannerItems.length ? plannerItems : items.filter((u) => u.role !== "sensor"));
}

export function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const rd = new FileReader();
    rd.onload = () => resolve(String(rd.result || ""));
    rd.onerror = () => reject(new Error("读取图片失败"));
    rd.readAsDataURL(file);
  });
}

export function computeOnlineDays(bornDate) {
  const raw = String(bornDate || "").trim();
  if (!raw) return 0;
  const t = Date.parse(`${raw}T00:00:00`);
  if (!Number.isFinite(t)) return 0;
  return Math.max(1, Math.floor((Date.now() - t) / 86400000) + 1);
}

export function fmtTime(ts) {
  if (!ts) return "-";
  try {
    return new Date(ts).toLocaleTimeString("zh-CN", { hour12: false });
  } catch {
    return "-";
  }
}

export function fmtDateTime(ts) {
  if (!ts) return "-";
  try {
    return new Date(ts).toLocaleString("zh-CN", { hour12: false });
  } catch {
    return "-";
  }
}

export function openImageLightbox(url, caption = "", title = "图像预览") {
  showModal(`<div class="panel-header">
      <div><h2>${esc(title)}</h2><small>${esc(caption)}</small></div>
      <button class="btn small" id="modal-zoom-close">关闭</button>
    </div>
    <div class="panel-body" style="text-align:center">
      <img src="${esc(url)}" style="max-width:100%;max-height:72vh;border-radius:12px" alt="${esc(caption)}" />
    </div>`);
  const btn = $("modal-zoom-close");
  if (btn) btn.onclick = closeModal;
}
