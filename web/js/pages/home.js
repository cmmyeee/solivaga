import { esc } from "../../md.js";
import { $, api, cacheHitStats, fmtTime, toast } from "../api.js";
import { getBotName, getBrandingData, renderAvatarInner } from "../branding.js";
import { openOnboardingModal } from "../onboarding.js";
import { state, triggerLabel } from "../state.js";

function fmtTokens(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

export async function renderHome(root, ctx) {
  const [chRes, propRes, skRes, mcpRes, smRes] = await Promise.all([
    api("/api/channels").catch(() => ({ channels: [], pending_outbox: 0 })),
    api("/api/growth/proposals?status=pending&limit=5").catch(() => ({ items: [], pending_count: 0, config: {} })),
    api("/api/skills?include_archived=false").catch(() => ({ items: [], enabled: true })),
    api("/api/mcp/servers").catch(() => ({ servers: [], connected_count: 0, total_tools: 0, enabled: true })),
    api("/api/self_model").catch(() => ({ beliefs: [], retired_beliefs: [], markdown: "" })),
  ]);

  const b = state.brain || {};
  const st = b.self_state || {};
  const g = b.guard || {};
  const rb = g.risk_breaker || {};
  const ob = b.onebot || {};
  const streams = state.streams || [];
  const modelsCfg = state.modelsCfg || {};
  const usageItems = (state.usage && state.usage.items) || [];

  const pendingProposals = Number(propRes.pending_count || 0);
  const pendingOutbox = Number(chRes.pending_outbox || 0);
  const channels = chRes.channels || [];
  const activeSkills = (skRes.items || []).filter((x) => x.status === "active");
  const activeBeliefs = smRes.beliefs || smRes.active_beliefs || [];
  const mcpConnected = Number(mcpRes.connected_count || 0);
  const mcpTools = Number(mcpRes.total_tools || 0);
  const totalUnread = streams.reduce((acc, s) => acc + Number(s.unread_count || 0), 0);
  const enabledStreams = streams.filter((s) => s.enabled).length;

  const totalCalls = usageItems.reduce((a, x) => a + Number(x.calls || 0), 0);
  const totalPromptTok = usageItems.reduce((a, x) => a + Number(x.prompt_tokens || 0), 0);
  const totalCompTok = usageItems.reduce((a, x) => a + Number(x.completion_tokens || 0), 0);
  const cacheStats = cacheHitStats(usageItems);
  const kvPct = Math.max(0, Math.min(100, Math.round(Number(cacheStats.hitPct ?? cacheStats.ratePct ?? 0))));
  const plannerProvId = (modelsCfg.roles && modelsCfg.roles.planner) || "";
  const plannerProv = (modelsCfg.providers || []).find((p) => p.id === plannerProvId);

  const branding = getBrandingData();
  const botName = getBotName();
  const speakStatus = rb.tripped
    ? { cls: "red", text: "风控已熔断" }
    : g.paused_speaking
      ? { cls: "amber", text: "发言已暂停" }
      : { cls: "green", text: "运行正常" };

  // 只在真的有待处理事项时展示提醒条
  const alerts = [];
  if (rb.tripped) {
    alerts.push({ level: "danger", text: `风控熔断已触发：${rb.reason || "请检查 QQ 连接和频率设置"}`, cta: "前往解除", action: "goto_qq" });
  }
  if (pendingProposals > 0) {
    alerts.push({ level: "amber", text: `有 ${pendingProposals} 条待你确认的自我认知或技能更新`, cta: "去审阅", action: "goto_growth" });
  }
  if (pendingOutbox > 0) {
    alerts.push({ level: "amber", text: `有 ${pendingOutbox} 条 B 站评论草稿等待确认发送`, cta: "去看看", action: "goto_channels" });
  }
  if (g.paused_speaking) {
    alerts.push({ level: "amber", text: "当前处于全局暂停发言状态，所有渠道（含网页直聊）的自动回复都会被拦截", cta: "恢复发言", action: "toggle_speak" });
  }
  if (ob.enabled && !ob.online) {
    alerts.push({ level: "warn", text: "QQ 通道已开启但目前未在线", cta: "检查连接", action: "goto_qq" });
  }

  const hasDanger = alerts.some((a) => a.level === "danger");
  const topStreams = [...streams]
    .sort((a, c) => Number(c.unread_count || 0) - Number(a.unread_count || 0) || Number(c.last_msg_at || 0) - Number(a.last_msg_at || 0))
    .slice(0, 6);
  const recentThoughts = (b.recent_thoughts || []).slice(0, 5);

  const channelChipsHtml = channels.length
    ? channels
        .map((c) => {
          const h = c.health || {};
          const cls = h.status === "running" ? "ok" : h.enabled ? "warn" : "";
          return `<span class="ak-ch-tag ${cls}"><i></i>${esc(c.display_name || c.platform_id)}</span>`;
        })
        .join("")
    : `<span class="ak-ch-tag ${ob.online ? "ok" : ""}"><i></i>QQ</span><span class="ak-ch-tag ok"><i></i>网页</span>`;

  root.innerHTML = `
    <div class="ak-home">
      <section class="ak-cmd-hero">
        <div class="ak-cmd-hero-inner">
          <div class="ak-cmd-op-left">
            <div class="ak-cmd-av">${renderAvatarInner()}</div>
            <div class="ak-cmd-op-meta">
              <div class="row" style="gap:8px;align-items:center">
                <h1 class="ak-cmd-name">${esc(botName)}</h1>
                <span class="badge ${speakStatus.cls}">${speakStatus.text}</span>
                <span class="ak-cmd-stat-pill">情绪：<b>${esc(st.mood_label || "平静")}</b></span>
                ${totalUnread ? `<span class="ak-cmd-stat-pill">未读 <b>${totalUnread}</b></span>` : ""}
              </div>
              <div class="ak-cmd-subrow">
                <div class="ak-tile-pills">${channelChipsHtml}</div>
              </div>
            </div>
          </div>

          <div class="ak-cmd-op-actions">
            <button type="button" class="btn primary" data-home-act="goto_chat">进入对话</button>
            <button type="button" class="btn small ${g.paused_speaking ? "tonal" : ""}" data-home-act="toggle_speak">
              ${g.paused_speaking ? "恢复发言" : "暂停发言"}
            </button>
            <button type="button" class="btn small" data-home-act="consolidate_now">立即整理记忆</button>
          </div>
        </div>
      </section>

      ${
        alerts.length
          ? `<section class="ak-hazard-banner ${hasDanger ? "is-danger" : ""}">
              <div class="ak-hazard-body">
                <div class="ak-hazard-head">
                  <strong>待处理提醒 (${alerts.length})</strong>
                </div>
                <div class="ak-alert-list">
                  ${alerts
                    .map(
                      (a) => `<div class="ak-alert-row">
                        <span class="ak-alert-text">${esc(a.text)}</span>
                        <button type="button" class="btn xs ${a.level === "danger" ? "danger" : "primary"}" data-home-act="${esc(a.action)}">${esc(a.cta)}</button>
                      </div>`,
                    )
                    .join("")}
                </div>
              </div>
            </section>`
          : ""
      }

      <div class="ak-focus-grid">
        <div class="ak-focus-col">
          <section class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <h2>活跃会话 (${enabledStreams}/${streams.length})</h2>
              <button type="button" class="btn xs" data-home-act="goto_chat">全部对话 →</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              ${
                topStreams.length
                  ? `<div class="ak-feed-list">${topStreams
                      .map((s) => {
                        const tag = s.platform === "bilibili" ? "B站" : s.chat_type === "group" ? "QQ群" : s.chat_type === "private" ? "私聊" : "网页";
                        return `<button type="button" class="ak-feed-row" data-jump-stream="${esc(s.stream_id)}">
                          <span class="ak-feed-tag">${tag}</span>
                          <span class="ak-feed-main"><strong>${esc(s.chat_name || s.stream_id)}</strong></span>
                          ${s.unread_count ? `<span class="badge amber">未读 ${s.unread_count}</span>` : `<span class="badge ${s.enabled ? "green" : ""}">${s.enabled ? "监听中" : "已静音"}</span>`}
                        </button>`;
                      })
                      .join("")}</div>`
                  : `<div class="empty-state" style="padding:18px">暂无会话窗口</div>`
              }
            </div>
          </section>

          <section class="panel" style="margin-bottom:0">
            <div class="panel-header">
              <h2>最近回复记录</h2>
              <button type="button" class="btn xs" data-home-act="goto_debug">查看详情 →</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              ${
                recentThoughts.length
                  ? `<div class="ak-feed-list">${recentThoughts
                      .map((t) => {
                        const spoke = t.decision === "spoke";
                        const decision = (t.bubbles && t.bubbles.length ? t.bubbles[0] : "") || t.thought || (spoke ? "已回复" : "未回复");
                        return `<div class="ak-feed-row static">
                          <small>${fmtTime(t.created_at || t.ts)}</small>
                          <span class="badge ${spoke ? "green" : ""}">${spoke ? "已回复" : "跳过"}</span>
                          <span class="badge">${esc(triggerLabel(t.trigger_type || t.trigger))}</span>
                          <span class="ak-feed-main" title="${esc(String(decision))}">${esc(String(decision).slice(0, 72))}</span>
                        </div>`;
                      })
                      .join("")}</div>`
                  : `<div class="empty-state" style="padding:18px">启动后暂无对话记录</div>`
              }
            </div>
          </section>
        </div>

        <div class="ak-focus-col">
          <div class="ak-tile-grid">
            <article class="ak-tile" role="button" tabindex="0" data-nav-tile="channels:hub">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">平台与草稿</span>
                ${pendingOutbox > 0 ? `<span class="badge amber">待审 ${pendingOutbox}</span>` : `<span class="badge">多通道</span>`}
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${enabledStreams}</span>
                <span class="ak-kpi-unit">监听中会话</span>
              </div>
              <div class="ak-tile-foot">
                <span>QQ / B 站接入与草稿箱</span>
                <span class="ak-arrow">进入 →</span>
              </div>
            </article>

            <article class="ak-tile ${pendingProposals > 0 ? "ak-tile-alert" : ""}" role="button" tabindex="0" data-nav-tile="memory:growth">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">成长与技能</span>
                <span class="badge ${pendingProposals > 0 ? "amber" : ""}">${pendingProposals > 0 ? `待审 ${pendingProposals}` : `${activeSkills.length} 个技能`}</span>
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${pendingProposals > 0 ? pendingProposals : activeSkills.length}</span>
                <span class="ak-kpi-unit">${pendingProposals > 0 ? "条待你批准" : "项生效技能"}</span>
              </div>
              <div class="ak-tile-foot">
                <span>审阅认知变化与技能手册</span>
                <span class="ak-arrow">查看 →</span>
              </div>
            </article>

            <article class="ak-tile" role="button" tabindex="0" data-nav-tile="brain:routing">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">模型与用量</span>
                ${mcpConnected > 0 ? `<span class="badge green">MCP ${mcpConnected}</span>` : `<span class="badge">近 24h</span>`}
              </div>
              <div class="ak-tile-kpi">
                <span class="ak-kpi-num">${totalCalls}</span>
                <span class="ak-kpi-unit">次 · ${fmtTokens(totalPromptTok + totalCompTok)}</span>
              </div>
              <div class="ak-kv-strip">
                <div class="row-between" style="font-size:11px">
                  <span class="muted" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:140px">${esc((plannerProv && plannerProv.model) || plannerProvId || "未配置模型")}</span>
                  <small title="服务商返回的缓存 token 占比；未上报时为 0">服务商缓存占比 ${kvPct}%</small>
                </div>
                <div class="ak-kv-bar"><i style="width:${kvPct}%"></i></div>
              </div>
              <div class="ak-tile-foot">
                <span>模型配置与思考强度${mcpTools ? ` · ${mcpTools} 工具` : ""}</span>
                <span class="ak-arrow">配置 →</span>
              </div>
            </article>

            <article class="ak-tile" role="button" tabindex="0" data-nav-tile="memory:units">
              <div class="ak-tile-top">
                <span class="ak-tile-idx">人设与记忆</span>
                <span class="ak-dossier-stamp">${activeBeliefs.length} 条认知</span>
              </div>
              <div class="ak-self-preview">
                ${
                  activeBeliefs.length
                    ? activeBeliefs
                        .slice(0, 2)
                        .map(
                          (bl) => `<div class="ak-belief-line">
                            <span>· ${esc(String(bl.statement || "").slice(0, 48))}</span>
                          </div>`,
                        )
                        .join("")
                    : `<div class="ak-belief-line muted"><span>查看聊天记忆、认识的人与人设档案</span></div>`
                }
              </div>
              <div class="ak-tile-foot">
                <span>管理记忆库与人物印象</span>
                <span class="ak-arrow">打开 →</span>
              </div>
            </article>
          </div>

          <section class="panel" style="margin-bottom:0">
            <div class="panel-header" style="padding:10px 14px">
              <h3>常用入口</h3>
              <button type="button" class="btn xs" data-home-act="open_guide">新人教程</button>
            </div>
            <div class="panel-body" style="padding:10px 12px">
              <div class="ak-quick-links">
                <button type="button" class="ak-qlink" data-nav-tile="channels:qq"><strong>QQ 连接与白名单</strong><small>扫码登录 · 群聊开关</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="memory:persons"><strong>认识的人</strong><small>查看或遗忘记错的印象</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="brain:prompts"><strong>系统提示词</strong><small>调整说话规则与风格</small></button>
                <button type="button" class="ak-qlink" data-nav-tile="memory:identity"><strong>基础人设</strong><small>修改名字、性格与底线</small></button>
              </div>
            </div>
          </section>
        </div>
      </div>
    </div>
  `;

  root.querySelectorAll("[data-nav-tile]").forEach((el) => {
    const activate = () => {
      const [p, sub] = String(el.dataset.navTile || "").split(":");
      if (p) ctx.navigate(p, sub || "");
    };
    el.onclick = activate;
    if (el.tagName !== "BUTTON") {
      el.onkeydown = (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          activate();
        }
      };
    }
  });

  root.querySelectorAll("[data-jump-stream]").forEach((btn) => {
    btn.onclick = () => {
      state.activeStreamId = btn.dataset.jumpStream;
      ctx.navigate("chat");
    };
  });

  root.querySelectorAll("[data-home-act]").forEach((btn) => {
    btn.onclick = async () => {
      const act = btn.dataset.homeAct;
      if (act === "open_guide") return openOnboardingModal(ctx);
      if (act === "goto_chat") return ctx.navigate("chat");
      if (act === "goto_growth") return ctx.navigate("memory", "growth");
      if (act === "goto_channels") return ctx.navigate("channels", "hub");
      if (act === "goto_qq") return ctx.navigate("channels", "qq");
      if (act === "goto_debug") return ctx.navigate("debug", "flow");
      if (act === "toggle_speak") {
        const paused = Boolean(g.paused_speaking);
        await api("/api/brain/control", {
          method: "POST",
          body: JSON.stringify({ action: paused ? "resume_speaking" : "pause_speaking" }),
        });
        toast(paused ? "已恢复发言" : "已暂停发言");
        return ctx.renderPage();
      }
      if (act === "consolidate_now") {
        toast("正在整理记忆...");
        const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
        toast(`记忆整理完成：新增 ${r.hot_added || 0} 条`);
        return ctx.renderPage();
      }
    };
  });

  window.__sfRefreshHome = () => {
    if (state.page === "home") renderHome(root, ctx);
  };
}
