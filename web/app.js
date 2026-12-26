import { esc } from "./md.js";
import { $, api, toast } from "./js/api.js";
import { applyBrandingToShell, getBotName, loadBranding, openBrandingStudioModal, openWallpaperStudioModal } from "./js/branding.js";
import { initDesktopShell } from "./js/desktop.js";
import { initOnboarding, openOnboardingModal } from "./js/onboarding.js";
import { renderBrain } from "./js/pages/brain.js";
import { renderChannelsHub } from "./js/pages/channels_hub.js";
import { renderChat } from "./js/pages/chat.js";
import { renderDebugDrawer, renderDebugWorkbench } from "./js/pages/debug.js";
import { renderHome } from "./js/pages/home.js";
import { renderMCPHub } from "./js/pages/mcp_hub.js";
import { renderMemory } from "./js/pages/memory.js";
import { renderPlugins } from "./js/pages/plugins.js";
import { renderQQ } from "./js/pages/qq.js";
import { PAGE_ALIASES, PAGE_CODES, PAGE_TITLES, WORKSPACE_SUBTABS, state } from "./js/state.js";

// =========================================================================
// LOADING INDICATOR & BACKGROUND TIMER HYGIENE
// =========================================================================
let _navSeq = 0;
let _debugRefreshTimer = null;

function setLoading(active) {
  const bar = $("top-progress");
  if (!bar) return;
  bar.classList.toggle("active", Boolean(active));
}

function clearPageTimers() {
  if (state._anchorQrTimer) {
    clearInterval(state._anchorQrTimer);
    state._anchorQrTimer = null;
  }
  if (state._biliPollTimer) {
    clearInterval(state._biliPollTimer);
    state._biliPollTimer = null;
  }
  if (window.__sfFlowTimer) {
    clearTimeout(window.__sfFlowTimer);
    window.__sfFlowTimer = null;
  }
  if (state.memResizeHandler) {
    window.removeEventListener("resize", state.memResizeHandler);
    state.memResizeHandler = null;
  }
}

// =========================================================================
// GLOBAL DEBUG DRAWER (Slide-over)
// =========================================================================
function openDebugDrawer() {
  state.debugDrawerOpen = true;
  if ($("debug-drawer")) $("debug-drawer").classList.add("open");
  if ($("debug-drawer-backdrop")) $("debug-drawer-backdrop").classList.add("open");
  renderDebugDrawer($("debug-drawer-body"), pageCtx);
}

function closeDebugDrawer() {
  state.debugDrawerOpen = false;
  if ($("debug-drawer")) $("debug-drawer").classList.remove("open");
  if ($("debug-drawer-backdrop")) $("debug-drawer-backdrop").classList.remove("open");
}

function toggleDebugDrawer() {
  if (state.debugDrawerOpen) closeDebugDrawer();
  else openDebugDrawer();
}

// =========================================================================
// TOP BAR & SHELL TELEMETRY SYNC
// =========================================================================
async function syncTopBar() {
  try {
    const [b, s, m, u, gp, obx, mcp] = await Promise.all([
      api("/api/brain/state"),
      api("/api/streams"),
      api("/api/config/models"),
      api("/api/usage").catch(() => ({ items: [] })),
      api("/api/growth/proposals?status=pending&limit=1").catch(() => ({ pending_count: 0 })),
      api("/api/channels/outbox?status=pending&limit=1").catch(() => ({ items: [] })),
      api("/api/mcp/servers").catch(() => ({ connected_count: 0 })),
    ]);
    state.brain = b;
    state.streams = s.items || [];
    state.modelsCfg = m;
    state.usage = u;
    state.pendingProposalsCount = Number(gp.pending_count || 0);
    state.pendingOutboxCount = Number(obx.pending_count ?? (obx.items || []).length ?? 0);
    state.mcpConnectedCount = Number(mcp.connected_count || 0);
    if (!state.streams.find((x) => x.stream_id === state.activeStreamId) && state.streams.length) {
      state.activeStreamId = state.streams[0].stream_id;
    }

    const st = b.self_state || {};
    const val = Number(st.mood_valence ?? 0);
    const valSign = val >= 0 ? `+${val.toFixed(2)}` : val.toFixed(2);
    const moodPill = $("top-mood-pill");
    if (moodPill) {
      moodPill.className = `pill-chip clickable ${val >= 0.2 ? "gold" : val <= -0.3 ? "danger" : ""}`;
      moodPill.textContent = `${st.mood_label || "平静"} (${valSign})`;
    }
    if ($("sb-mood-line")) {
      $("sb-mood-line").textContent = `${st.mood_label || "平静"} · ${valSign}`;
    }

    const ob = b.onebot || {};
    const qqPill = $("top-qq-pill");
    if (qqPill) {
      qqPill.className = `pill-chip clickable ${ob.online ? "ok" : ob.enabled ? "warn" : ""}`;
      const obLabel = ob.online
        ? "在线"
        : !ob.enabled
          ? "已关"
          : ob.status === "disconnected" || ob.status === "error" || !ob.status
            ? "未连"
            : ob.status;
      qqPill.innerHTML = `<i class="dot"></i>QQ: ${esc(obLabel)}`;
    }

    const g = b.guard || {};
    const rb = g.risk_breaker || {};
    const spPill = $("top-speak-pill");
    if (spPill) {
      spPill.className = `pill-chip clickable ${rb.tripped ? "danger" : g.paused_speaking ? "warn" : "ok"}`;
      spPill.innerHTML = `<i class="dot"></i>发言: ${rb.tripped ? "熔断" : g.paused_speaking ? "暂停" : "正常"}`;
    }

    const sv = b.stream_vision || {};
    const svPill = $("top-sv-pill");
    if (svPill) {
      svPill.className = `pill-chip clickable ${sv.armed ? "ok" : ""}`;
      svPill.innerHTML = `<i class="dot"></i>视觉: ${sv.armed ? "观察" : sv.enabled ? "待命" : "关"}`;
    }

    if ($("nav-stream-count")) $("nav-stream-count").textContent = String(state.streams.length || "");
    if ($("nav-growth-badge")) $("nav-growth-badge").textContent = state.pendingProposalsCount ? String(state.pendingProposalsCount) : "";
    if ($("nav-outbox-badge")) $("nav-outbox-badge").textContent = state.pendingOutboxCount ? String(state.pendingOutboxCount) : "";
    if ($("nav-model-count")) $("nav-model-count").textContent = String((m.providers || []).length || "");
    if ($("nav-debug-count")) {
      const nTraces = (b.recent_thoughts || []).length;
      $("nav-debug-count").textContent = nTraces ? String(nTraces) : "";
    }
  } catch (e) {
    console.warn(e);
  }
}

// =========================================================================
// UNIFIED TOPBAR SUBNAV & WORKSPACE ROUTER (5 Clean Workspaces)
// =========================================================================
function selectedSubtabFor(page) {
  if (page === "debug") return state.debugTab;
  if (page === "memory") return state.memTab;
  if (page === "brain") return state.brainTab;
  if (page === "channels") return state.channelsTab;
  return "";
}

function findSubtabGroup(page, rawTab) {
  const groups = WORKSPACE_SUBTABS[page] || [];
  for (const g of groups) {
    if (g.id === rawTab || g.defaultTab === rawTab) return g;
    if ((g.children || []).some(([cid]) => cid === rawTab)) return g;
  }
  return groups[0] || null;
}

function setSubtabFor(page, tab) {
  if (!tab) return;
  const grp = findSubtabGroup(page, tab);
  const resolved = grp && grp.id === tab ? grp.defaultTab : tab;
  if (page === "debug") state.debugTab = resolved;
  else if (page === "memory") state.memTab = resolved;
  else if (page === "brain") state.brainTab = resolved;
  else if (page === "channels") {
    state.channelsTab = resolved;
    if (resolved !== "qq" && resolved !== "hub" && resolved !== "mcp") state.pluginsTab = resolved;
  }
}

function subtabBadgeFor(page, groupId) {
  if (page === "memory" && groupId === "growth" && state.pendingProposalsCount > 0) {
    return `<span class="subnav-badge alert">${state.pendingProposalsCount}</span>`;
  }
  if (page === "channels" && groupId === "platform_group" && state.pendingOutboxCount > 0) {
    return `<span class="subnav-badge alert">${state.pendingOutboxCount}</span>`;
  }
  if (page === "channels" && groupId === "ext_group" && state.mcpConnectedCount > 0) {
    return `<span class="subnav-badge">${state.mcpConnectedCount}</span>`;
  }
  return "";
}

function renderTopSubnav() {
  const bar = $("subnav-bar");
  if (!bar) return;
  const groups = WORKSPACE_SUBTABS[state.page] || [];
  if (!groups.length) {
    bar.innerHTML = "";
    return;
  }
  const curTab = selectedSubtabFor(state.page);
  const activeGrp = findSubtabGroup(state.page, curTab);
  bar.innerHTML = groups
    .map((g, idx) => {
      const num = String(idx + 1).padStart(2, "0");
      const isAct = activeGrp && activeGrp.id === g.id;
      return `<button type="button" class="subnav-btn ${isAct ? "active" : ""}" data-subnav-grp="${esc(g.id)}" data-subnav-default="${esc(g.defaultTab)}"><span class="subnav-idx">${num}</span>${esc(g.label)}${subtabBadgeFor(state.page, g.id)}</button>`;
    })
    .join("");
  bar.querySelectorAll("[data-subnav-grp]").forEach((btn) => {
    btn.onclick = () => {
      const grpId = btn.dataset.subnavGrp;
      const curGrp = findSubtabGroup(state.page, selectedSubtabFor(state.page));
      if (curGrp && curGrp.id === grpId) return;
      clearPageTimers();
      setSubtabFor(state.page, btn.dataset.subnavDefault);
      renderTopSubnav();
      renderPage();
    };
  });
}

function mountInnerSegBar(stage) {
  const curTab = selectedSubtabFor(state.page);
  const activeGrp = findSubtabGroup(state.page, curTab);
  const children = (activeGrp && activeGrp.children) || [];
  if (children.length <= 1) return stage;

  const segBar = document.createElement("div");
  segBar.className = "ak-seg-bar";
  const obOnline = Boolean(state.brain && state.brain.onebot && state.brain.onebot.online);
  const provCount = ((state.modelsCfg && state.modelsCfg.providers) || []).length;
  segBar.innerHTML = `
    <span class="ak-seg-label">切换子视图</span>
    <div class="ak-seg-tabs" role="tablist">
      ${children
        .map(([cid, clabel], idx) => {
          let badge = "";
          if (state.page === "channels" && cid === "hub" && state.pendingOutboxCount > 0) {
            badge = `<span class="subnav-badge alert">${state.pendingOutboxCount}</span>`;
          } else if (state.page === "channels" && cid === "qq") {
            badge = `<span class="ak-seg-dot ${obOnline ? "ok" : ""}" title="${obOnline ? "QQ 在线" : "QQ 未在线"}"></span>`;
          } else if (state.page === "channels" && cid === "mcp" && state.mcpConnectedCount > 0) {
            badge = `<span class="subnav-badge">${state.mcpConnectedCount}</span>`;
          } else if (state.page === "brain" && cid === "models" && provCount > 0) {
            badge = `<span class="subnav-badge">${provCount}</span>`;
          }
          const num = String(idx + 1).padStart(2, "0");
          return `<button type="button" role="tab" aria-selected="${curTab === cid}" class="ak-seg-btn ${curTab === cid ? "active" : ""}" data-inner-tab="${esc(cid)}"><span class="ak-seg-num">${num}</span><span>${esc(clabel)}</span>${badge}</button>`;
        })
        .join("")}
    </div>
  `;
  segBar.querySelectorAll("[data-inner-tab]").forEach((btn) => {
    btn.onclick = () => {
      const next = btn.dataset.innerTab;
      if (selectedSubtabFor(state.page) === next) return;
      clearPageTimers();
      setSubtabFor(state.page, next);
      renderTopSubnav();
      renderPage();
    };
  });
  const bodyHost = document.createElement("div");
  stage.appendChild(segBar);
  stage.appendChild(bodyHost);
  return bodyHost;
}

const pageCtx = {
  syncTopBar,
  navigate,
  renderPage,
  openDebugDrawer,
  closeDebugDrawer,
};

async function navigate(rawPage, subTab = "") {
  const key = String(rawPage || "home").trim() || "home";
  const page = PAGE_ALIASES[key] || key;

  // Map legacy hashes to exact subtabs cleanly
  if (!subTab) {
    if (key === "overview") subTab = "live";
    else if (key === "logs") subTab = "traces";
    else if (key === "flow") subTab = "flow";
    else if (key === "prompts") subTab = "prompts";
    else if (key === "models") subTab = "models";
    else if (key === "bindings") subTab = "routing";
    else if (key === "persona" || key === "personas") subTab = "self_model";
    else if (key === "qq") subTab = "qq";
    else if (key === "plugins") subTab = state.pluginsTab || "overview";
  } else if (key === "prompts" && subTab === "flow") {
    // Legacy navigate("prompts", "flow") -> #debug/flow
    state.debugTab = "flow";
    return navigate("debug", "flow");
  } else if (key === "prompts" && subTab === "studio") {
    subTab = "prompts";
  } else if (key === "plugins") {
    state.channelsTab = subTab;
    state.pluginsTab = subTab;
  }

  const targetPage = PAGE_TITLES[page] ? page : "home";
  const prevSub = selectedSubtabFor(state.page);
  if (subTab) setSubtabFor(targetPage, subTab);
  const nextSub = selectedSubtabFor(targetPage);

  if (targetPage !== state.page || nextSub !== prevSub) {
    clearPageTimers();
  }
  state.page = targetPage;
  if (location.hash.replace(/^#/, "") !== state.page) {
    location.hash = state.page;
  }
  document.querySelectorAll(".nav-link").forEach((a) => {
    a.classList.toggle("active", a.dataset.page === state.page);
  });
  if ($("topbar-code")) $("topbar-code").textContent = `PRTS // ${PAGE_CODES[state.page] || "00"}`;
  if ($("breadcrumb")) $("breadcrumb").textContent = PAGE_TITLES[state.page] || state.page;
  renderTopSubnav();
  if ($("sidebar")) $("sidebar").classList.remove("open");
  await renderPage();
}

async function renderPage() {
  const seq = ++_navSeq;
  const host = $("content");
  if (!host) return;
  setLoading(true);
  const stage = document.createElement("div");
  stage.className = "sf-page-stage";
  stage.dataset.navSeq = String(seq);
  try {
    await syncTopBar();
    if (seq !== _navSeq) return;
    renderTopSubnav();
    host.replaceChildren(stage);
    const pageRoot = mountInnerSegBar(stage);
    if (state.page === "home") await renderHome(pageRoot, pageCtx);
    else if (state.page === "chat") await renderChat(pageRoot, pageCtx);
    else if (state.page === "debug") await renderDebugWorkbench(pageRoot, pageCtx);
    else if (state.page === "memory") await renderMemory(pageRoot, pageCtx);
    else if (state.page === "brain") await renderBrain(pageRoot, pageCtx);
    else if (state.page === "channels") {
      if (state.channelsTab === "hub") await renderChannelsHub(pageRoot, pageCtx);
      else if (state.channelsTab === "qq") await renderQQ(pageRoot, pageCtx);
      else if (state.channelsTab === "mcp") await renderMCPHub(pageRoot, pageCtx);
      else {
        state.pluginsTab = state.channelsTab || "overview";
        await renderPlugins(pageRoot, pageCtx);
      }
    }
  } catch (e) {
    if (seq !== _navSeq) return;
    host.innerHTML = `<div class="alert-box danger row-between">
      <div><strong>页面渲染失败</strong>：${esc(e.message || String(e))}</div>
      <button class="btn small primary" id="err-retry-btn">重试</button>
    </div>`;
    const retryBtn = $("err-retry-btn");
    if (retryBtn) retryBtn.onclick = () => renderPage();
  } finally {
    if (seq === _navSeq) setLoading(false);
  }
}

// =========================================================================
// THEME, SIDEBAR RAIL & BRANDING CONTROLS
// =========================================================================
const THEME_SUN_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2.5M12 19.5V22M4.93 4.93l1.77 1.77M17.3 17.3l1.77 1.77M2 12h2.5M19.5 12H22M4.93 19.07l1.77-1.77M17.3 6.7l1.77-1.77"/></svg>`;
const THEME_MOON_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79Z"/></svg>`;

function applyTheme(theme) {
  const dark = theme === "dark";
  if (dark) document.documentElement.setAttribute("data-theme", "dark");
  else document.documentElement.removeAttribute("data-theme");
  const btn = $("btn-theme-toggle");
  if (btn) {
    btn.innerHTML = dark ? THEME_SUN_SVG : THEME_MOON_SVG;
    btn.title = dark ? "切换到罗德岛白昼档案（浅色）" : "切换到罗德岛暗域战术（深色）";
  }
  try {
    localStorage.setItem("sf_theme", dark ? "dark" : "light");
  } catch {}
}

function toggleSidebarRail() {
  const collapsed = document.documentElement.classList.toggle("sb-collapsed");
  const btn = $("btn-sb-collapse");
  if (btn) btn.title = collapsed ? "展开侧边栏 ([)" : "折叠侧边栏 ([)";
  try {
    localStorage.setItem("sf_sb_collapsed", collapsed ? "1" : "0");
  } catch {}
}

// =========================================================================
// COMMAND PALETTE (Ctrl+K / Cmd+K)
// =========================================================================
function openCommandPalette() {
  const dlg = $("cmd-dialog");
  const inp = $("cmd-input");
  const list = $("cmd-list");
  if (!dlg || !inp || !list) return;

  const actions = [
    { label: "00 指挥中枢 · 全局态势总览", hint: "#home", run: () => navigate("home") },
    { label: "01 对话现场 · 全平台聊天", hint: "#chat", run: () => navigate("chat") },
    { label: "02 角色与记忆 · 成长与技能 (PR 提案 / SKILL.md)", hint: "#memory · growth", run: () => navigate("memory", "growth") },
    { label: "02 角色与记忆 · 人设与自我 · 活体自我 SELF.md", hint: "#memory · self_model", run: () => navigate("memory", "self_model") },
    { label: "02 角色与记忆 · 人设与自我 · 核心主干 persona.md", hint: "#memory · identity", run: () => navigate("memory", "identity") },
    { label: "02 角色与记忆 · 人设与自我 · 常驻对话示范", hint: "#memory · voice", run: () => navigate("memory", "voice") },
    { label: "02 角色与记忆 · 人设与自我 · 自我草稿 (L4)", hint: "#memory · self_notes", run: () => navigate("memory", "self_notes") },
    { label: "02 角色与记忆 · 人物关系与跨端绑定", hint: "#memory · persons", run: () => navigate("memory", "persons") },
    { label: "02 角色与记忆 · 记忆档案 · 事件池 V2", hint: "#memory · units", run: () => navigate("memory", "units") },
    { label: "02 角色与记忆 · 记忆档案 · 日记与分池审计", hint: "#memory · diaries", run: () => navigate("memory", "diaries") },
    { label: "03 通道与扩展 · 平台与草稿 · 多平台总览", hint: "#channels · hub", run: () => navigate("channels", "hub") },
    { label: "03 通道与扩展 · 平台与草稿 · QQ 与风控 (Anchor)", hint: "#channels · qq", run: () => navigate("channels", "qq") },
    { label: "03 通道与扩展 · MCP 与插件 · 标准 MCP 扩展", hint: "#channels · mcp", run: () => navigate("channels", "mcp") },
    { label: "03 通道与扩展 · MCP 与插件 · 内置能力与插件", hint: "#channels · overview", run: () => navigate("channels", "overview") },
    { label: "03 通道与扩展 · MCP 与插件 · B站 / 联网 / 梗库", hint: "#channels · network", run: () => navigate("channels", "network") },
    { label: "03 通道与扩展 · 表情与视觉 · 图鉴与表情库", hint: "#channels · media", run: () => navigate("channels", "media") },
    { label: "03 通道与扩展 · 表情与视觉 · 桌面视觉", hint: "#channels · desktop", run: () => navigate("channels", "desktop") },
    { label: "04 核心配置 · 模型与路由 · 脑区路由与心流", hint: "#brain · routing", run: () => navigate("brain", "routing") },
    { label: "04 核心配置 · 模型与路由 · 模型网关管理", hint: "#brain · models", run: () => navigate("brain", "models") },
    { label: "04 核心配置 · 提示词工作室", hint: "#brain · prompts", run: () => navigate("brain", "prompts") },
    { label: "04 核心配置 · 自主与参数 · 自主探索与意图", hint: "#brain · autonomy", run: () => navigate("brain", "autonomy") },
    { label: "04 核心配置 · 自主与参数 · 运行时高级参数", hint: "#brain · knobs", run: () => navigate("brain", "knobs") },
    { label: "05 观测与日志 · 遥测与控制", hint: "#debug · live", run: () => navigate("debug", "live") },
    { label: "05 观测与日志 · LLM 调用流透视", hint: "#debug · flow", run: () => navigate("debug", "flow") },
    { label: "05 观测与日志 · 轨迹与日志", hint: "#debug · traces", run: () => navigate("debug", "traces") },
    { label: "05 观测与日志 · 原始状态 JSON", hint: "#debug · raw", run: () => navigate("debug", "raw") },
    { label: "打开新人引导教程（智能体与参数上手指南）", hint: "指南 / 教程", run: () => openOnboardingModal(pageCtx) },
    { label: "打开 / 关闭右侧快捷战术调试抽屉", hint: "Alt+D", run: toggleDebugDrawer },
    { label: `自定义 ${getBotName()} 名称、头像与外观`, hint: "外观", run: () => openBrandingStudioModal(() => renderPage()) },
    { label: "更换背景壁纸与调节玻璃立体度", hint: "壁纸", run: () => openWallpaperStudioModal() },
    {
      label: "立即整理记忆 (consolidate_now)",
      hint: "调试触发",
      run: async () => {
        const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
        toast(`整理完成：事件 +${r.hot_added || 0}`);
        renderPage();
      },
    },
    {
      label: "切换日光 / 深色主题",
      hint: "外观",
      run: () => applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark"),
    },
  ];

  let selIdx = 0;
  let filtered = actions;

  const draw = () => {
    const kw = inp.value.trim().toLowerCase();
    filtered = kw ? actions.filter((a) => `${a.label} ${a.hint}`.toLowerCase().includes(kw)) : actions;
    selIdx = Math.max(0, Math.min(selIdx, filtered.length - 1));
    list.innerHTML = filtered.length
      ? filtered
          .map(
            (a, i) => `<button type="button" class="cmd-item ${i === selIdx ? "active" : ""}" data-cmd-idx="${i}">
              <span>${esc(a.label)}</span>
              <small>${esc(a.hint)}</small>
            </button>`,
          )
          .join("")
      : `<div class="empty-state" style="padding:16px">无匹配命令</div>`;
    list.querySelectorAll("[data-cmd-idx]").forEach((btn) => {
      btn.onclick = () => {
        const act = filtered[Number(btn.dataset.cmdIdx)];
        dlg.close();
        if (act) act.run();
      };
    });
  };

  inp.value = "";
  draw();
  if (!dlg.open) dlg.showModal();
  inp.focus();

  inp.oninput = () => {
    selIdx = 0;
    draw();
  };
  inp.onkeydown = (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      selIdx = (selIdx + 1) % Math.max(1, filtered.length);
      draw();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      selIdx = (selIdx - 1 + Math.max(1, filtered.length)) % Math.max(1, filtered.length);
      draw();
    } else if (e.key === "Enter" && filtered[selIdx]) {
      e.preventDefault();
      const act = filtered[selIdx];
      dlg.close();
      act.run();
    }
  };
  dlg.onclick = (e) => {
    if (e.target === dlg) dlg.close();
  };
}

// =========================================================================
// LIVE WEBSOCKET (HttpOnly sf_token Cookie)
// =========================================================================
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/live`);
  ws.onopen = () => {
    if ($("ws-dot")) $("ws-dot").classList.add("online");
    if ($("ws-eq")) $("ws-eq").classList.add("online");
    if ($("ws-text")) $("ws-text").textContent = "PRTS // ONLINE";
  };
  ws.onclose = () => {
    if ($("ws-dot")) $("ws-dot").classList.remove("online");
    if ($("ws-eq")) $("ws-eq").classList.remove("online");
    if ($("ws-text")) $("ws-text").textContent = "RECONNECTING...";
    setTimeout(connectWS, 3000);
  };
  ws.onmessage = (e) => {
    try {
      const msg = JSON.parse(e.data);
      const payload = JSON.stringify(msg.data ?? {});
      const line = `[${new Date().toLocaleTimeString()}] [${msg.type}] ${payload}`;
      state.liveEvents.push(line);
      if (state.liveEvents.length > 150) state.liveEvents.shift();

      if (msg.type === "self_state_updated" || msg.type === "onebot_status") {
        syncTopBar().then(() => {
          if (state.page === "debug" && state.debugTab === "live" && msg.type === "self_state_updated") {
            const hasOpenModal = $("modal-dialog") && $("modal-dialog").open;
            if (hasOpenModal) return;
            clearTimeout(_debugRefreshTimer);
            _debugRefreshTimer = setTimeout(() => {
              if (state.page === "debug" && state.debugTab === "live") renderPage();
            }, 600);
          }
        });
      }
      if (msg.type === "outbox_update") {
        if (msg.payload && msg.payload.action === "created") {
          toast("📮 收到一条待审阅的外发草稿（03 通道与扩展 → 多平台总览）");
        }
        syncTopBar().then(() => renderTopSubnav());
        if (window.__sfRefreshChannelsHub) window.__sfRefreshChannelsHub();
        if (window.__sfRefreshHome) window.__sfRefreshHome();
      }
      if (msg.type === "growth_proposal_update") {
        if (msg.payload && msg.payload.action === "created") {
          toast("🛡️ 收到一条待审成长提案（02 成长与记忆 → 成长提案 & 技能）");
        }
        syncTopBar().then(() => renderTopSubnav());
        if (window.__sfRefreshGrowth) window.__sfRefreshGrowth();
        if (window.__sfRefreshHome) window.__sfRefreshHome();
      }
      if (state.page === "chat" && (msg.type === "message_received" || msg.type === "message_sent")) {
        if (window.__sfRefreshChatTimeline) window.__sfRefreshChatTimeline();
      }
      if (msg.type === "llm_call") {
        if (state.page === "debug" && state.debugTab === "flow" && window.__sfRefreshPromptsFlow) {
          window.__sfRefreshPromptsFlow();
        }
        if (state.debugDrawerOpen) {
          renderDebugDrawer($("debug-drawer-body"), pageCtx);
        }
      }
      if (state.page === "debug" && state.debugTab === "traces" && !state.livePaused && $("logs-live-box")) {
        const d = document.createElement("div");
        d.textContent = line;
        $("logs-live-box").prepend(d);
      }
    } catch {}
  };
}

// =========================================================================
// BOOTSTRAP & GLOBAL EVENTS
// =========================================================================
document.body.addEventListener("click", (e) => {
  const link = e.target.closest("[data-page]");
  if (!link) return;
  e.preventDefault();
  if (state.debugDrawerOpen && link.id === "drawer-open-full") closeDebugDrawer();
  navigate(link.dataset.page, link.dataset.subtab || "");
});

if ($("menu-toggle")) $("menu-toggle").onclick = () => $("sidebar").classList.toggle("open");
if ($("sidebar-backdrop")) $("sidebar-backdrop").onclick = () => $("sidebar").classList.remove("open");
if ($("btn-sb-collapse")) $("btn-sb-collapse").onclick = toggleSidebarRail;
if ($("btn-top-refresh")) $("btn-top-refresh").onclick = () => renderPage();
if ($("btn-sidebar-cmd")) $("btn-sidebar-cmd").onclick = openCommandPalette;

if ($("btn-onboarding-guide")) $("btn-onboarding-guide").onclick = () => openOnboardingModal(pageCtx);
if ($("btn-debug-drawer")) $("btn-debug-drawer").onclick = toggleDebugDrawer;
if ($("btn-debug-drawer-close")) $("btn-debug-drawer-close").onclick = closeDebugDrawer;
if ($("debug-drawer-backdrop")) $("debug-drawer-backdrop").onclick = closeDebugDrawer;

const openBranding = () => openBrandingStudioModal(() => renderPage());
if ($("btn-open-branding")) $("btn-open-branding").onclick = openBranding;
if ($("btn-brand-quick-edit")) $("btn-brand-quick-edit").onclick = openBranding;
if ($("btn-wallpaper-quick")) $("btn-wallpaper-quick").onclick = () => openWallpaperStudioModal();

if ($("top-mood-pill")) $("top-mood-pill").onclick = () => navigate("debug", "live");
if ($("top-qq-pill")) $("top-qq-pill").onclick = () => navigate("channels", "qq");
if ($("top-sv-pill")) $("top-sv-pill").onclick = () => navigate("channels", "desktop");
if ($("top-speak-pill")) {
  $("top-speak-pill").onclick = async () => {
    const g = (state.brain && state.brain.guard) || {};
    if (g.risk_breaker && g.risk_breaker.tripped) {
      navigate("channels", "qq");
      return;
    }
    const paused = Boolean(g.paused_speaking);
    await api("/api/brain/control", {
      method: "POST",
      body: JSON.stringify({ action: paused ? "resume_speaking" : "pause_speaking" }),
    });
    toast(paused ? "已恢复说话" : "已暂停说话");
    await syncTopBar();
    if (state.debugDrawerOpen) renderDebugDrawer($("debug-drawer-body"), pageCtx);
    if (state.page === "debug" && state.debugTab === "live") renderPage();
  };
}

applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light");
if ($("btn-theme-toggle")) {
  $("btn-theme-toggle").onclick = () =>
    applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
}

window.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    openCommandPalette();
    return;
  }
  if (e.altKey && e.key.toLowerCase() === "d") {
    e.preventDefault();
    toggleDebugDrawer();
    return;
  }
  if (e.key === "Escape" && state.debugDrawerOpen) {
    closeDebugDrawer();
    return;
  }
  const tag = (e.target && e.target.tagName) || "";
  if (e.key === "[" && !e.ctrlKey && !e.metaKey && !e.altKey && !["INPUT", "TEXTAREA", "SELECT"].includes(tag)) {
    e.preventDefault();
    toggleSidebarRail();
  }
});

window.addEventListener("hashchange", () => {
  const target = location.hash.replace(/^#/, "") || "home";
  if (target !== state.page) navigate(target);
});

(async function boot() {
  await loadBranding();
  applyBrandingToShell();
  initDesktopShell();
  const initPage = location.hash.replace(/^#/, "") || "home";
  await navigate(initPage);
  connectWS();
  setTimeout(() => {
    initOnboarding(pageCtx);
  }, 260);
})();
