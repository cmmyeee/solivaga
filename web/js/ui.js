// 共享 UI 原语与轻量事件总线（单实例模块，禁止在 import 上加 ?v=）。
// 所有页面都从这里取同一份格式化/徽章/卡片 HTML，避免样式与口径各写一套。
import { esc } from "../md.js";

// ---------------------------------------------------------------------------
// 事件总线：替代 window.__sfRefresh* 全局变量（on 返回取消订阅函数）
// ---------------------------------------------------------------------------
const _busListeners = new Map();

export const uiBus = {
  on(event, fn) {
    if (typeof fn !== "function") return () => {};
    const key = String(event || "");
    if (!_busListeners.has(key)) _busListeners.set(key, new Set());
    _busListeners.get(key).add(fn);
    return () => uiBus.off(key, fn);
  },
  off(event, fn) {
    const set = _busListeners.get(String(event || ""));
    if (set) set.delete(fn);
  },
  emit(event, payload) {
    const set = _busListeners.get(String(event || ""));
    if (!set) return;
    for (const fn of Array.from(set)) {
      try {
        fn(payload);
      } catch (e) {
        console.warn("[uiBus]", event, e);
      }
    }
  },
};

// ---------------------------------------------------------------------------
// 数字与进度条
// ---------------------------------------------------------------------------
export function fmtTokens(n) {
  const v = Number(n || 0);
  if (!Number.isFinite(v)) return "0";
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(Math.round(v));
}

export function fmtInt(n) {
  const v = Number(n || 0);
  if (!Number.isFinite(v)) return "0";
  return v.toLocaleString("en-US");
}

export function fmtMs(ms) {
  const v = Number(ms || 0);
  if (!Number.isFinite(v) || v <= 0) return "-";
  if (v >= 1000) return `${(v / 1000).toFixed(2)}s`;
  return `${Math.round(v)}ms`;
}

export function clampPct(pct) {
  const v = Number(pct || 0);
  if (!Number.isFinite(v)) return 0;
  return Math.max(0, Math.min(100, Math.round(v)));
}

/** 细长进度条（命中率 / 缓存占用）。pct 0~100。 */
export function kvBar(pct, tone = "") {
  const p = clampPct(pct);
  const cls = tone ? ` ${esc(tone)}` : p >= 70 ? " ok" : p >= 35 ? " warn" : " bad";
  return `<div class="kv-bar${cls}" role="img" aria-label="${p}%"><i style="width:${p}%"></i></div>`;
}

// ---------------------------------------------------------------------------
// 状态徽章与通道能力胶囊
// ---------------------------------------------------------------------------
export function statusBadge(health) {
  const st = String((health && health.status) || "disabled");
  if (st === "running") return `<span class="badge green">运行中</span>`;
  if (st === "degraded") {
    const detail = String((health && health.detail) || "");
    if (detail.includes("重连")) return `<span class="badge amber">重连中</span>`;
    return `<span class="badge amber">待处理 / 退避</span>`;
  }
  if (st === "error") return `<span class="badge red">异常</span>`;
  if (st === "stopped") return `<span class="badge">已停止</span>`;
  return `<span class="badge">未启用</span>`;
}

/** 通道健康 → 顶栏/卡片圆点色（ok / warn / idle）。 */
export function healthTone(health) {
  const st = String((health && health.status) || "disabled");
  if (!health || health.enabled === false) return "idle";
  if (st === "running") return "ok";
  if (st === "disabled") return "idle";
  return "warn";
}

export function capPills(cap) {
  if (!cap) return "";
  const tags = [];
  if (cap.supports_dm) tags.push("私聊");
  if (cap.supports_group) tags.push("群聊");
  if (cap.supports_public_thread) tags.push("公开评论");
  if (cap.supports_meme) tags.push("表情包");
  if (cap.supports_image_in) tags.push("看图");
  if (!cap.default_hot_session) tags.push("无状态防串味");
  return tags.map((t) => `<span class="chip">${esc(t)}</span>`).join("");
}

// ---------------------------------------------------------------------------
// 通用卡片原语
// ---------------------------------------------------------------------------
/** KPI 卡片：label 小标题 / value 主数值 / sub 说明 / barPct 进度条（可选）/ foot 底部补充。 */
export function statCard({ label, value, sub = "", unit = "", barPct = null, foot = "", tone = "", id = "" }) {
  const idAttr = id ? ` id="${esc(id)}"` : "";
  return `<article class="stat-card${tone ? ` ${esc(tone)}` : ""}"${idAttr}>
    <div class="stat-label">${esc(label)}</div>
    <div class="stat-value">${esc(String(value))}${unit ? `<span class="stat-unit">${esc(unit)}</span>` : ""}</div>
    ${barPct === null || barPct === undefined ? "" : kvBar(barPct)}
    ${sub ? `<div class="stat-sub">${esc(sub)}</div>` : ""}
    ${foot ? `<div class="stat-foot">${foot}</div>` : ""}
  </article>`;
}

export function emptyState(msg, actionHtml = "") {
  return `<div class="empty-state">${msg}${actionHtml ? `<div style="margin-top:10px">${actionHtml}</div>` : ""}</div>`;
}

/**
 * 统一通道卡片（主页状态矩阵与「聊天通道」总览共用）。
 * opts.toggleAttr 指定开关 input 的 data 属性名，便于各页面绑定自己的保存逻辑。
 * opts.actionsHtml 为卡片底部按钮区（由调用方生成）。
 */
export function channelCard(ch, opts = {}) {
  const h = ch.health || {};
  const pid = String(ch.platform_id || "");
  const canToggle = opts.canToggle ?? pid !== "web";
  const toggleAttr = opts.toggleAttr || "data-ch-toggle";
  const tone = healthTone(h);
  const account = h.account_masked ? `<code>${esc(h.account_masked)}</code>` : "";
  const accountName = h.account_name ? `<small>${esc(h.account_name)}</small>` : "";
  const toggle = canToggle
    ? `<label class="switch" title="启用 / 停用"><input type="checkbox" ${toggleAttr}="${esc(pid)}" ${h.enabled ? "checked" : ""} /><span class="switch-track"></span></label>`
    : `<span class="badge green">核心常驻</span>`;
  return `<article class="ch-card${h.enabled ? "" : " off"}" data-channel="${esc(pid)}">
    <div class="ch-card-top">
      <div class="ch-card-name"><span class="status-dot ${tone}"></span><strong>${esc(ch.display_name || pid)}</strong></div>
      ${toggle}
    </div>
    <div class="ch-card-meta">${statusBadge(h)}${account}${accountName}</div>
    ${h.detail || ch.description ? `<small class="ch-card-desc">${esc(h.detail || ch.description || "")}</small>` : ""}
    ${h.last_error ? `<small class="ch-card-error">${esc(h.last_error)}</small>` : ""}
    <div class="ch-card-caps">${capPills(ch.capabilities)}</div>
    ${opts.actionsHtml ? `<div class="ch-card-actions">${opts.actionsHtml}</div>` : ""}
  </article>`;
}

/** 迷你键值行（卡片内左右对齐的小指标）。 */
export function kvRow(label, valueHtml) {
  return `<div class="kv-row"><span>${esc(label)}</span><b>${valueHtml}</b></div>`;
}

/** 安全 JSON 展示块（等宽、可滚动）。 */
export function codeBlock(text, id = "") {
  return `<pre class="code-block"${id ? ` id="${esc(id)}"` : ""}>${esc(String(text ?? ""))}</pre>`;
}
