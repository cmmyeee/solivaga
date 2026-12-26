import { esc, renderInlineMarkdown } from "../../md.js";
import { $, api, fmtTime, toast } from "../api.js";
import { state, triggerLabel } from "../state.js";

export async function renderLogs(root) {
  const res = await api("/api/logs?limit=250");
  const traces = ((state.brain || {}).recent_thoughts || []).slice(0, 14);
  const allLogs = res.items || [];

  const traceHtml = traces.length
    ? traces
        .map((t) => {
          const refs = Array.isArray(t.recalled_refs) ? t.recalled_refs.filter(Boolean) : [];
          const usedRefs = Array.isArray(t.used_refs) ? t.used_refs.filter(Boolean) : [];
          return `<div class="trace-card">
            <div class="row-between">
              <h4><span class="badge ${t.decision === "spoke" ? "green" : t.decision === "reflected" ? "gold" : "accent"}">${esc(t.decision || "-")}</span> ${esc(triggerLabel(t.trigger_type))} · <code>${esc(t.stream_id || "")}</code></h4>
              <small>${fmtTime(t.created_at)}</small>
            </div>
            ${t.trigger_reason || t.trigger_msg_id ? `<div class="t-line"><b>触发依据</b>：<code>${esc(t.trigger_reason || "-")}</code>${t.trigger_msg_id ? ` · <code>${esc(t.trigger_msg_id)}</code>` : ""}</div>` : ""}
            ${t.thought ? `<div class="t-line"><b>心理</b>：${renderInlineMarkdown(t.thought)}</div>` : ""}
            ${(t.bubbles || []).length ? `<div class="t-line"><b>气泡</b>：${t.bubbles.map((x) => `<span class="t-bubble">${renderInlineMarkdown(x)}</span>`).join("")}</div>` : ""}
            ${(t.tools || []).length ? `<div class="t-line"><b>工具</b>：${t.tools.map((x) => `<code>${esc(x)}</code>`).join(" ")}</div>` : ""}
            ${refs.length ? `<div class="t-line"><b>注入记忆</b>：${refs.map((x) => `<span class="rc-chip">${esc(x)}</span>`).join(" ")} ${usedRefs.length ? `　<b>真被引用</b>：${usedRefs.map((x) => `<span class="rc-chip accent">${esc(x)}</span>`).join(" ")}` : `　<b>真被引用</b>：无`}</div>` : ""}
          </div>`;
        })
        .join("")
    : `<div class="empty-state">暂无思考轨迹</div>`;

  const liveHtml = state.liveEvents.length
    ? state.liveEvents.slice().reverse().map((x) => `<div>${esc(x)}</div>`).join("")
    : `<div>等待实时 WebSocket 事件...</div>`;

  root.innerHTML = `
    <div class="row-between" style="margin-bottom:10px">
      <div class="row">
        <div class="filter-pills" id="log-lvl-pills">
          ${[
            ["all", "全部"],
            ["info", "INFO"],
            ["warn", "WARN"],
            ["error", "ERROR"],
          ]
            .map(([k, lbl]) => `<button type="button" class="filter-pill ${state.logLevelFilter === k ? "active" : ""}" data-log-lvl="${k}">${lbl}</button>`)
            .join("")}
        </div>
        <input id="log-query-inp" placeholder="实时过滤日志关键词..." style="width:210px;padding:5px 9px;font-size:12px" value="${esc(state.logQuery)}" />
      </div>
      <div class="row">
        <button class="btn small" id="logs-copy" type="button">复制日志</button>
        <button class="btn small" id="logs-refresh" type="button">刷新</button>
        <button class="btn small danger" id="logs-clear" type="button">清空缓冲</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="panel">
        <div class="panel-header"><h3>最近思考轨迹</h3><small>${traces.length} 条</small></div>
        <div class="panel-body" style="max-height:580px;overflow:auto">${traceHtml}</div>
      </div>
      <div class="panel">
        <div class="panel-header"><h3>系统运行日志</h3><small id="logs-count-meta">0 / ${allLogs.length} 条</small></div>
        <div class="panel-body"><div class="log-box" id="logs-rendered-box"></div></div>
      </div>
    </div>

    <div class="panel">
      <div class="panel-header">
        <div><h3>Live WebSocket 推送流</h3><small>已缓存最近 ${state.liveEvents.length} 条实时事件</small></div>
        <button class="btn small" id="logs-live-pause" type="button">${state.livePaused ? "恢复推送显示" : "暂停刷新"}</button>
      </div>
      <div class="panel-body"><div class="log-box" id="logs-live-box" style="max-height:240px">${liveHtml}</div></div>
    </div>
  `;

  let currentLines = [];

  function drawFilteredLogs() {
    const kw = (state.logQuery || "").trim().toLowerCase();
    const shown = allLogs.filter((l) => {
      const lvl = String(l.level || "info").toLowerCase();
      if (state.logLevelFilter !== "all" && lvl !== state.logLevelFilter) return false;
      if (kw && !`${l.category || ""} ${l.message || l.text || ""}`.toLowerCase().includes(kw)) return false;
      return true;
    });
    currentLines = shown.map((l) => `[${fmtTime(l.ts)}] [${String(l.level || "info").toUpperCase()}] [${l.category || ""}] ${l.message || l.text || ""}`);
    const meta = $("logs-count-meta");
    if (meta) meta.textContent = `${shown.length} / ${allLogs.length} 条`;
    const box = $("logs-rendered-box");
    if (box) {
      box.innerHTML =
        shown
          .map((l) => {
            const lvl = String(l.level || "info").toLowerCase();
            const cls = lvl === "error" ? "log-line-error" : lvl === "warn" || lvl === "warning" ? "log-line-warn" : "";
            return `<div class="${cls}">[${fmtTime(l.ts)}] [${esc(lvl.toUpperCase())}] [${esc(l.category || "")}] ${esc(l.message || l.text || "")}</div>`;
          })
          .join("") || `<div class="muted">无匹配日志</div>`;
    }
  }

  drawFilteredLogs();

  root.querySelectorAll("[data-log-lvl]").forEach((btn) => {
    btn.onclick = () => {
      state.logLevelFilter = btn.dataset.logLvl;
      root.querySelectorAll("[data-log-lvl]").forEach((b) => b.classList.toggle("active", b === btn));
      drawFilteredLogs();
    };
  });
  // 原地过滤日志，不整页重绘，打字搜索绝不丢焦点或中文输入法组合态
  $("log-query-inp").oninput = (e) => {
    state.logQuery = e.target.value;
    drawFilteredLogs();
  };
  $("logs-copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(currentLines.join("\n"));
      toast(`已复制 ${currentLines.length} 条日志`);
    } catch {
      toast("浏览器拒绝写入剪贴板", true);
    }
  };
  $("logs-refresh").onclick = () => renderLogs(root);
  $("logs-clear").onclick = async () => {
    await api("/api/logs/clear", { method: "POST" });
    state.liveEvents = [];
    toast("已清空日志缓冲");
    renderLogs(root);
  };
  $("logs-live-pause").onclick = () => {
    state.livePaused = !state.livePaused;
    $("logs-live-pause").textContent = state.livePaused ? "恢复推送显示" : "暂停刷新";
  };
}
