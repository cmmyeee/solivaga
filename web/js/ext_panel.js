// 外部插件（Plugin SDK v2.1）通用配置/状态面板引擎。
// 采用固定顶栏 + 多面板标签页 + 独立滚动主体（禁止 flex 压缩裁剪）+ 底部吸底主操作栏，
// 将原始 JSON 与路由清单收进底部折叠调试区，供插件页、通道总览与主页通道卡片共用。
import { esc } from "../md.js";
import { $, api, closeModal, showModal, toast } from "./api.js";
import { uiBus } from "./ui.js";

function _renderSummaryHtml(res) {
  if (!res || typeof res !== "object") return "";
  const items = Array.isArray(res.status_items) ? res.status_items : null;
  if (items && items.length) {
    const cards = items
      .map((it) => {
        const tone = String((it && it.tone) || "").trim();
        const cls = ["green", "amber", "red", "accent", "gold"].includes(tone) ? tone : "";
        const detail = String((it && it.detail) || "").trim();
        return `<div class="ep-status-card${cls ? ` tone-${cls}` : ""}">
          <div class="row-between" style="gap:8px">
            <span class="ep-status-lbl">${esc(String((it && it.label) || ""))}</span>
            <span class="badge ${cls}">${esc(String((it && it.value) || "-"))}</span>
          </div>
          ${detail ? `<small class="ep-status-detail">${esc(detail)}</small>` : ""}
        </div>`;
      })
      .join("");
    return `<div class="ep-status-grid">${cards}</div>`;
  }
  // 插件未提供 status_items 时，提取简洁标量摘要胶囊，不再把大段原始 JSON 堵在表单上方
  const pills = [];
  for (const [k, v] of Object.entries(res)) {
    if (["ok", "config", "groups", "status_items"].includes(k)) continue;
    if (typeof v === "boolean") {
      pills.push(`<span class="badge ${v ? "green" : ""}">${esc(k)}: ${v ? "是" : "否"}</span>`);
    } else if (typeof v === "number" || (typeof v === "string" && v.trim() && v.length <= 42)) {
      pills.push(`<span class="chip">${esc(k)}: <b>${esc(String(v))}</b></span>`);
    }
    if (pills.length >= 6) break;
  }
  return pills.length ? `<div class="ep-pill-strip">${pills.join("")}</div>` : "";
}

export function openExternalPluginPanel(ep) {
  if (!ep || !(ep.panels || []).length) return;
  const pid = ep.id;
  const panels = ep.panels || [];
  const routes = ep.routes || [];
  const checklistState = {};
  const summaryRaw = new Map();
  const dirtyFields = new Set();
  const loadedChecklists = new Set();
  let activeIdx = 0;

  const renderChecklistBody = (panelIdx, f, options, selectedVals) => {
    const key = `${panelIdx}:${f.key}`;
    const selectedSet = new Set((selectedVals || []).map((x) => String(x)));
    const merged = [];
    const seen = new Set();
    for (const o of options || []) {
      const val = String((o && o.value) ?? o ?? "");
      const lbl = String((o && o.label) ?? val);
      if (!val || seen.has(val)) continue;
      seen.add(val);
      merged.push({ value: val, label: lbl });
    }
    for (const v of selectedSet) {
      if (v && !seen.has(v)) {
        seen.add(v);
        merged.push({ value: v, label: `${v}（已配置，当前未在列表返回）` });
      }
    }
    checklistState[key] = { options: merged, selected: selectedSet };
    const box = $(`epf-cl-${panelIdx}-${f.key}`);
    const cntEl = $(`epf-cl-cnt-${panelIdx}-${f.key}`);
    const filterEl = $(`epf-cl-q-${panelIdx}-${f.key}`);
    const kw = String((filterEl && filterEl.value) || "").trim().toLowerCase();
    if (cntEl) cntEl.textContent = `已选 ${selectedSet.size} / 共 ${merged.length}`;
    if (!box) return;
    const visible = kw ? merged.filter((o) => `${o.label} ${o.value}`.toLowerCase().includes(kw)) : merged;
    if (!visible.length) {
      box.innerHTML = `<div class="ep-cl-empty">${
        merged.length ? "无匹配项" : esc(f.placeholder || "暂无可选项（请先启动对应服务并点右上角「刷新状态」）")
      }</div>`;
      return;
    }
    box.innerHTML = visible
      .map(
        (o) => `<label class="ep-cl-item">
          <input type="checkbox" data-cl-item="${esc(key)}" value="${esc(o.value)}" ${selectedSet.has(o.value) ? "checked" : ""} />
          <span>${esc(o.label)}</span>
        </label>`,
      )
      .join("");
    box.querySelectorAll(`input[data-cl-item="${CSS.escape(key)}"]`).forEach((cb) => {
      cb.onchange = () => {
        if (cb.checked) selectedSet.add(cb.value);
        else selectedSet.delete(cb.value);
        dirtyFields.add(key);
        if (cntEl) cntEl.textContent = `已选 ${selectedSet.size} / 共 ${merged.length}`;
      };
    });
  };

  const renderField = (panelIdx, f) => {
    const fid = `epf-${panelIdx}-${f.key}`;
    if (f.type === "checklist") {
      const key = `${panelIdx}:${f.key}`;
      return `<div class="ep-cl-wrap">
        <div class="ep-cl-head">
          <div class="row" style="gap:6px">
            <span class="ep-field-lbl">${esc(f.label)}</span>
            <span class="badge" id="epf-cl-cnt-${panelIdx}-${esc(f.key)}">加载中...</span>
          </div>
          <div class="row" style="gap:4px">
            <input id="epf-cl-q-${panelIdx}-${esc(f.key)}" data-cl-filter="${esc(key)}" placeholder="搜索..." class="ep-cl-search" />
            <button type="button" class="btn xs" data-cl-all="${esc(key)}">全选</button>
            <button type="button" class="btn xs" data-cl-clear="${esc(key)}">清空</button>
          </div>
        </div>
        <div id="epf-cl-${panelIdx}-${esc(f.key)}" class="ep-cl-list">
          <div class="ep-cl-empty">正在加载可选项...</div>
        </div>
      </div>`;
    }
    if (f.type === "textarea") {
      return `<label class="field ep-span-full"><span>${esc(f.label)}</span><textarea id="${esc(fid)}" rows="3" placeholder="${esc(f.placeholder || "")}">${esc(String(f.default ?? ""))}</textarea></label>`;
    }
    if (f.type === "select") {
      return `<label class="field"><span>${esc(f.label)}</span><select id="${esc(fid)}">${(f.options || [])
        .map((o) => `<option value="${esc(o.value)}" ${String(f.default ?? "") === String(o.value) ? "selected" : ""}>${esc(o.label)}</option>`)
        .join("")}</select></label>`;
    }
    const wide = f.type === "text" && (String(f.placeholder || "").length > 22 || /cookie|filter|url|base/i.test(f.key));
    return `<label class="field${wide ? " ep-span-full" : ""}"><span>${esc(f.label)}</span><input id="${esc(fid)}" type="${f.type === "number" ? "number" : "text"}" value="${esc(String(f.default ?? ""))}" placeholder="${esc(f.placeholder || "")}" /></label>`;
  };

  const renderPanelBody = (p, idx) => {
    const fields = p.fields || [];
    const checklists = fields.filter((f) => f.type === "checklist");
    const toggles = fields.filter((f) => f.type === "checkbox");
    const inputs = fields.filter((f) => f.type !== "checklist" && f.type !== "checkbox");
    return `<section class="ep-pane${idx === 0 ? "" : " hidden"}" id="ep-pane-${idx}" data-ep-pane="${idx}">
      ${p.summary_route ? `<div id="ep-sum-${idx}" class="ep-sum-slot"><small class="muted">正在读取状态...</small></div>` : ""}
      ${p.description ? `<p class="ep-desc">${esc(p.description)}</p>` : ""}
      ${checklists.map((f) => renderField(idx, f)).join("")}
      ${inputs.length ? `<div class="ep-form-grid">${inputs.map((f) => renderField(idx, f)).join("")}</div>` : ""}
      ${
        toggles.length
          ? `<div class="ep-toggle-group">${toggles
              .map(
                (f) => `<label class="switch ep-toggle-item">
                  <input id="epf-${idx}-${esc(f.key)}" type="checkbox" ${f.default ? "checked" : ""} />
                  <span class="switch-track"></span>
                  <span>${esc(f.label)}</span>
                </label>`,
              )
              .join("")}</div>`
          : ""
      }
      <div id="ep-alert-${idx}" class="alert-box warn hidden"></div>
    </section>`;
  };

  const hasAnySummary = panels.some((p) => Boolean(p.summary_route));

  showModal(`
    <div class="ep-shell">
      <div class="modal-head ep-head">
        <div style="min-width:0;flex:1">
          <div class="row" style="gap:8px;flex-wrap:wrap">
            <h3 style="margin:0">${esc(ep.name || pid)}</h3>
            <span class="badge">v${esc(ep.version || "0.1.0")}</span>
          </div>
          ${ep.description ? `<small class="muted ep-head-desc">${esc(ep.description)}</small>` : ""}
        </div>
        <div class="row" style="gap:6px;flex-shrink:0">
          ${hasAnySummary ? `<button type="button" class="btn xs" id="ep-refresh-all">↻ 刷新状态</button>` : ""}
          <button type="button" class="icon-btn" id="ep-panel-close" aria-label="关闭">✕</button>
        </div>
      </div>

      ${
        panels.length > 1
          ? `<div class="ep-tabs" role="tablist">
              ${panels
                .map(
                  (p, idx) => `<button type="button" role="tab" aria-selected="${idx === 0}" class="ep-tab${idx === 0 ? " active" : ""}" data-ep-tab="${idx}">${esc(p.title)}</button>`,
                )
                .join("")}
            </div>`
          : ""
      }

      <div class="ep-scroll" id="ep-scroll">
        ${panels.map((p, idx) => renderPanelBody(p, idx)).join("")}

        <details class="ep-dev" id="ep-dev-box">
          <summary>开发者调试信息（原始状态 JSON${routes.length ? ` · ${routes.length} 条接口路由` : ""}）</summary>
          <div class="ep-dev-body">
            <div class="ep-dev-label">最近状态返回</div>
            <pre id="ep-dev-summary" class="code-block" style="max-height:180px">（加载中）</pre>
            <div id="ep-dev-action-wrap" class="hidden">
              <div class="ep-dev-label" style="margin-top:8px">最近一次提交返回</div>
              <pre id="ep-dev-action" class="code-block" style="max-height:180px"></pre>
            </div>
            ${
              routes.length
                ? `<div class="ep-dev-label" style="margin-top:8px">作用域 API（受控制台令牌保护）</div>
                   <div class="row" style="flex-wrap:wrap;gap:6px">${routes.map((r) => `<code>${esc(r.method)} ${esc(r.url)}</code>`).join("")}</div>`
                : ""
            }
          </div>
        </details>
      </div>

      <div class="ep-foot">
        <small class="muted" id="ep-foot-hint">修改后点击右侧按钮保存生效</small>
        <div class="row" style="gap:8px">
          <button type="button" class="btn small" id="ep-cancel-btn">关闭</button>
          <button type="button" class="btn small primary${panels[0] && panels[0].action_route ? "" : " hidden"}" id="ep-submit-active">${esc((panels[0] && panels[0].action_label) || "保存")}</button>
        </div>
      </div>
    </div>
  `);

  const dlg = $("modal-dialog");
  if (dlg) {
    dlg.onclick = (e) => {
      if (e.target === dlg) closeModal();
    };
  }
  if ($("ep-panel-close")) $("ep-panel-close").onclick = closeModal;
  if ($("ep-cancel-btn")) $("ep-cancel-btn").onclick = closeModal;

  // 记录用户已编辑字段，避免状态刷新覆盖未提交输入
  document.querySelectorAll(".ep-pane input, .ep-pane select, .ep-pane textarea").forEach((el) => {
    const m = /^epf-(\d+)-(.+)$/.exec(String(el.id || ""));
    if (!m) return;
    const mark = () => dirtyFields.add(`${m[1]}:${m[2]}`);
    el.addEventListener("input", mark);
    el.addEventListener("change", mark);
  });

  const fmtResp = (data) => (typeof data === "string" ? data : JSON.stringify(data, null, 2));

  const syncDevSummary = () => {
    const pre = $("ep-dev-summary");
    if (!pre) return;
    const raw = summaryRaw.get(activeIdx);
    pre.textContent = raw !== undefined ? fmtResp(raw) : "（当前标签页无状态接口）";
  };

  const syncActiveTab = (idx) => {
    activeIdx = Math.max(0, Math.min(panels.length - 1, Number(idx) || 0));
    document.querySelectorAll("[data-ep-tab]").forEach((btn) => {
      const isAct = Number(btn.dataset.epTab) === activeIdx;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-selected", String(isAct));
    });
    document.querySelectorAll("[data-ep-pane]").forEach((pane) => {
      pane.classList.toggle("hidden", Number(pane.dataset.epPane) !== activeIdx);
    });
    const submitBtn = $("ep-submit-active");
    const cur = panels[activeIdx];
    if (submitBtn) {
      if (cur && cur.action_route) {
        submitBtn.classList.remove("hidden");
        submitBtn.textContent = cur.action_label || "保存";
      } else {
        submitBtn.classList.add("hidden");
      }
    }
    const sc = $("ep-scroll");
    if (sc) sc.scrollTop = 0;
    syncDevSummary();
  };

  document.querySelectorAll("[data-ep-tab]").forEach((btn) => {
    btn.onclick = () => syncActiveTab(Number(btn.dataset.epTab));
  });

  const hydratePanelFields = (idx, res) => {
    const p = panels[idx];
    if (!p || !res || typeof res !== "object") return;
    const cfg = res.config && typeof res.config === "object" ? res.config : {};
    for (const f of p.fields || []) {
      const hasCfgVal = Object.prototype.hasOwnProperty.call(cfg, f.key);
      const val = hasCfgVal ? cfg[f.key] : f.default;
      const fieldKey = `${idx}:${f.key}`;
      if (f.type === "checklist") {
        if (dirtyFields.has(fieldKey)) continue;
        const dynOpts = f.options_from && Array.isArray(res[f.options_from]) ? res[f.options_from] : f.options || [];
        loadedChecklists.add(fieldKey);
        const sel = Array.isArray(val) ? val : [];
        renderChecklistBody(idx, f, dynOpts, sel);
        continue;
      }
      const el = $(`epf-${idx}-${f.key}`);
      if (!el) continue;
      if (dirtyFields.has(fieldKey) || document.activeElement === el) continue;
      if (f.type === "select" && f.options_from && Array.isArray(res[f.options_from])) {
        const dynOpts = res[f.options_from];
        const curVal = String(val ?? "");
        const opts = [{ value: "", label: f.placeholder || "（未选择 / 自动）" }];
        const seen = new Set([""]);
        for (const o of dynOpts) {
          const ov = String((o && o.value) ?? o ?? "");
          const ol = String((o && o.label) ?? ov);
          if (!ov || seen.has(ov)) continue;
          seen.add(ov);
          opts.push({ value: ov, label: ol });
        }
        if (curVal && !seen.has(curVal)) {
          opts.push({ value: curVal, label: `${curVal}（当前已配）` });
        }
        el.innerHTML = opts
          .map((o) => `<option value="${esc(o.value)}" ${o.value === curVal ? "selected" : ""}>${esc(o.label)}</option>`)
          .join("");
        continue;
      }
      if (!hasCfgVal) continue;
      if (f.type === "checkbox") {
        el.checked = Boolean(val);
      } else if (Array.isArray(val)) {
        el.value = val.join(", ");
      } else {
        el.value = String(val ?? "");
      }
    }
  };

  panels.forEach((p, idx) => {
    for (const f of p.fields || []) {
      if (f.type !== "checklist") continue;
      const key = `${idx}:${f.key}`;
      renderChecklistBody(idx, f, f.options || [], Array.isArray(f.default) ? f.default : []);
      const filterEl = $(`epf-cl-q-${idx}-${f.key}`);
      if (filterEl) {
        filterEl.oninput = () => {
          const st = checklistState[key] || { options: [], selected: new Set() };
          renderChecklistBody(idx, f, st.options, Array.from(st.selected));
        };
      }
    }
  });
  document.querySelectorAll("[data-cl-all]").forEach((btn) => {
    btn.onclick = () => {
      const key = btn.dataset.clAll;
      const [idxStr, fkey] = key.split(":");
      const idx = Number(idxStr);
      const f = ((panels[idx] && panels[idx].fields) || []).find((x) => x.key === fkey);
      const st = checklistState[key];
      if (!f || !st) return;
      renderChecklistBody(idx, f, st.options, st.options.map((o) => o.value));
    };
  });
  document.querySelectorAll("[data-cl-clear]").forEach((btn) => {
    btn.onclick = () => {
      const key = btn.dataset.clClear;
      const [idxStr, fkey] = key.split(":");
      const idx = Number(idxStr);
      const f = ((panels[idx] && panels[idx].fields) || []).find((x) => x.key === fkey);
      const st = checklistState[key];
      if (!f || !st) return;
      renderChecklistBody(idx, f, st.options, []);
    };
  });

  const summaryCache = new Map();
  const loadSummary = async (idx, { force = true } = {}) => {
    const p = panels[idx];
    const box = $(`ep-sum-${idx}`);
    if (!p || !p.summary_route || !box) return;
    box.innerHTML = `<small class="muted">正在读取状态...</small>`;
    try {
      let res;
      if (!force && summaryCache.has(p.summary_route)) {
        res = summaryCache.get(p.summary_route);
      } else {
        res = await api(`/api/plugins/external/${encodeURIComponent(pid)}/ext/${p.summary_route}`);
        summaryCache.set(p.summary_route, res);
      }
      summaryRaw.set(idx, res);
      box.innerHTML = _renderSummaryHtml(res);
      hydratePanelFields(idx, res);
    } catch (e) {
      summaryRaw.set(idx, { error: String(e.message || e) });
      box.innerHTML = `<div class="alert-box danger">读取状态失败：${esc(e.message || e)}</div>`;
    }
    if (idx === activeIdx) syncDevSummary();
  };

  const refreshAllSummaries = async () => {
    summaryCache.clear();
    for (let idx = 0; idx < panels.length; idx += 1) {
      if (panels[idx].summary_route) {
        await loadSummary(idx, { force: !summaryCache.has(panels[idx].summary_route) });
      }
    }
  };

  refreshAllSummaries();
  if ($("ep-refresh-all")) {
    $("ep-refresh-all").onclick = async () => {
      const btn = $("ep-refresh-all");
      btn.disabled = true;
      try {
        await refreshAllSummaries();
        toast("状态已刷新");
      } finally {
        btn.disabled = false;
      }
    };
  }

  const submitActive = async () => {
    const idx = activeIdx;
    const p = panels[idx];
    if (!p || !p.action_route) return;
    const submitBtn = $("ep-submit-active");
    const alertBox = $(`ep-alert-${idx}`);
    const hintEl = $("ep-foot-hint");
    const payload = {};
    if (p.panel_id) payload.panel_id = p.panel_id;
    for (const f of p.fields || []) {
      if (f.type === "checklist") {
        const fkey = `${idx}:${f.key}`;
        const st = checklistState[fkey];
        if (f.options_from && !loadedChecklists.has(fkey) && !dirtyFields.has(fkey)) continue;
        payload[f.key] = st ? Array.from(st.selected) : [];
        continue;
      }
      const el = $(`epf-${idx}-${f.key}`);
      if (!el) continue;
      if (f.type === "checkbox") payload[f.key] = Boolean(el.checked);
      else if (f.type === "number") {
        if (el.value === "") payload[f.key] = null;
        else {
          const num = Number(el.value);
          if (!Number.isFinite(num)) {
            if (alertBox) {
              alertBox.className = "alert-box danger";
              alertBox.textContent = `字段「${f.label || f.key}」必须是有限数字`;
              alertBox.classList.remove("hidden");
            }
            toast(`字段「${f.label || f.key}」必须是有限数字`, true);
            return;
          }
          payload[f.key] = num;
        }
      } else payload[f.key] = el.value;
    }
    const method = String(p.action_method || "POST").toUpperCase();
    let url = `/api/plugins/external/${encodeURIComponent(pid)}/ext/${p.action_route}`;
    const opts = { method };
    if (method === "GET") {
      const qs = new URLSearchParams();
      Object.entries(payload).forEach(([k, v]) => {
        if (v !== null && v !== undefined && v !== "") qs.set(k, String(v));
      });
      const qStr = qs.toString();
      if (qStr) url += `?${qStr}`;
    } else {
      opts.body = JSON.stringify(payload);
    }
    if (submitBtn) submitBtn.disabled = true;
    if (hintEl) hintEl.textContent = "正在提交...";
    if (alertBox) alertBox.classList.add("hidden");
    try {
      const res = await api(url, opts);
      if ($("ep-dev-action") && $("ep-dev-action-wrap")) {
        $("ep-dev-action-wrap").classList.remove("hidden");
        $("ep-dev-action").textContent = fmtResp(res);
      }
      await refreshAllSummaries();
      uiBus.emit("channels:changed");
      if (res && res.ok === false) {
        if (alertBox) {
          alertBox.className = "alert-box warn";
          alertBox.textContent = res.error || "部分配置未生效，请展开底部开发者信息查看详情";
        }
        if (hintEl) hintEl.textContent = "保存未完全成功，请查看提示或调试信息";
        toast(`提示: ${res.error || "未全部生效"}`, true);
      } else {
        if (hintEl) hintEl.textContent = "已保存并刷新状态";
        toast("已保存并刷新");
      }
    } catch (e) {
      if (alertBox) {
        alertBox.className = "alert-box danger";
        alertBox.textContent = `执行失败：${e.message || e}`;
      }
      if (hintEl) hintEl.textContent = "执行失败";
      toast(`执行失败: ${e.message || e}`, true);
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  };

  if ($("ep-submit-active")) $("ep-submit-active").onclick = submitActive;
}

export async function openExternalPluginPanelForChannel(platformId) {
  try {
    const plgRes = await api("/api/plugins");
    const list = (plgRes && plgRes.external_plugins) || [];
    const ep = list.find((x) => Array.isArray(x.channels) && x.channels.includes(platformId));
    if (!ep) {
      toast(`未找到提供 ${platformId} 通道的外部插件`, true);
      return false;
    }
    if (!ep.loaded || !(ep.panels || []).length) {
      toast(`插件 ${ep.name || ep.id} 尚未加载配置面板，请在插件页启用或重载`, true);
      return false;
    }
    openExternalPluginPanel(ep);
    return true;
  } catch (e) {
    toast(`打开通道面板失败: ${e.message || e}`, true);
    return false;
  }
}
