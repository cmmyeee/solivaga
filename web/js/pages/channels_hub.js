import { esc } from "../../md.js";
import { $, api, fmtDateTime, toast } from "../api.js";
import { openExternalPluginPanelForChannel } from "../ext_panel.js?v=172";
import { state } from "../state.js";
import { channelCard, emptyState } from "../ui.js";

// 纯通道卡片网格 + 统一多平台外发审阅箱。B 站登录与互动配置在 channel_bilibili.js。
export async function renderChannelsHub(root, ctx) {
  const outboxFilter = state.outboxStatusFilter || "pending";
  const [chRes, outboxRes] = await Promise.all([
    api("/api/channels"),
    api(`/api/channels/outbox?status=${encodeURIComponent(outboxFilter)}&limit=60`),
  ]);
  state.channels = chRes.channels || [];
  const channels = state.channels;
  const drafts = outboxRes.items || [];
  const pendingCount = Number(outboxRes.pending_count || chRes.pending_outbox || 0);
  const enabledChannels = channels.filter((c) => c.health && c.health.enabled !== false && c.health.status !== "disabled");
  const runningChannels = enabledChannels.filter((c) => c.health.status === "running");
  const hasExternal = channels.some((c) => !["web", "qq", "bilibili"].includes(c.platform_id));

  const platformFilter = state.outboxPlatformFilter || "";
  const platforms = Array.from(new Set(drafts.map((d) => String(d.platform || "")).filter(Boolean)));
  const shownDrafts = platformFilter ? drafts.filter((d) => String(d.platform || "") === platformFilter) : drafts;

  const actionsFor = (ch) => {
    const pid = String(ch.platform_id || "");
    if (pid === "web") return `<button type="button" class="btn xs tonal" data-ch-go="chat">进入对话</button>`;
    if (pid === "qq") return `<button type="button" class="btn xs tonal" data-ch-go="channels:qq">配置 QQ 通道</button>`;
    if (pid === "bilibili") return `<button type="button" class="btn xs tonal" data-ch-go="channels:bilibili">配置 B 站接入</button>`;
    return `<button type="button" class="btn xs primary" data-ch-ext-panel="${esc(pid)}">⚙️ 配置通道</button>`;
  };

  root.innerHTML = `
    <section class="panel" style="margin-bottom:16px">
      <div class="panel-header">
        <div>
          <h2>多平台通道总览</h2>
          <small>统一管理所有聊天平台（${runningChannels.length}/${enabledChannels.length} 在线）；公开评论区强制隔离私域记忆，其余窗口默认共享统一记忆池</small>
        </div>
        <button class="btn small" id="ch-hub-refresh">↻ 刷新状态</button>
      </div>
      <div class="panel-body">
        <div class="ch-grid">
          ${channels.map((ch) => channelCard(ch, { toggleAttr: "data-ch-toggle", actionsHtml: actionsFor(ch) })).join("")}
          ${
            hasExternal
              ? ""
              : `<article class="ch-card" style="border-style:dashed;opacity:.82">
                  <div class="ch-card-top"><div class="ch-card-name"><strong>获取更多通道</strong></div><span class="badge">可扩展</span></div>
                  <small class="ch-card-desc">外部通道通过通用 ChannelAdapter + Plugin SDK 接入；前往「插件与能力」安装或启用。</small>
                  <div class="ch-card-actions"><button type="button" class="btn xs tonal" data-ch-go="extensions:plugins">前往插件与能力 →</button></div>
                </article>`
          }
        </div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-header">
        <div>
          <h2>📮 多平台外发审阅箱 ${pendingCount ? `<span class="badge amber">待审 ${pendingCount}</span>` : ""}</h2>
          <small>各平台（公开评论、私信等）的外发草稿先停在这里，确认语气与内容后再一键发出；支持直接修改文案后再发送</small>
        </div>
        <div class="row" style="gap:8px">
          <div class="filter-pills">
            ${[
              ["pending", `待审阅 (${pendingCount})`],
              ["sent", "已发送"],
              ["failed", "发送失败"],
              ["discarded", "已丢弃"],
              ["all", "全部"],
            ]
              .map(([k, lbl]) => `<button type="button" class="filter-pill ${outboxFilter === k ? "active" : ""}" data-outbox-st="${k}">${lbl}</button>`)
              .join("")}
          </div>
          ${
            platforms.length
              ? `<div class="filter-pills">
                  <button type="button" class="filter-pill ${!platformFilter ? "active" : ""}" data-outbox-plat="">全部平台</button>
                  ${platforms.map((p) => `<button type="button" class="filter-pill ${platformFilter === p ? "active" : ""}" data-outbox-plat="${esc(p)}">${esc(p)}</button>`).join("")}
                </div>`
              : ""
          }
        </div>
      </div>
      <div class="panel-body">
        ${
          shownDrafts.length
            ? `<div class="list-stack" style="max-height:560px">
                ${shownDrafts
                  .map((d) => {
                    const meta = d.target_meta || {};
                    const tc = meta.thread_context || {};
                    const title = meta.title || tc.title || meta.chat_name || meta.group_name || d.stream_id;
                    const srcUrl = meta.source_url || tc.source_url || "";
                    const sender = meta.sender_name || "路人";
                    const trigTxt = meta.trigger_text || "";
                    const deferredReason = meta.deferred_reason || "";
                    const stCls = d.status === "sent" ? "green" : d.status === "failed" ? "red" : d.status === "pending" ? "amber" : "";
                    const stLbl = d.status === "sent" ? "已发送" : d.status === "failed" ? "失败" : d.status === "pending" ? "待审阅" : "已丢弃";
                    const editable = d.status === "pending" || d.status === "failed";
                    return `<div class="outbox-card">
                      <div class="row-between" style="margin-bottom:6px">
                        <div class="row" style="gap:6px;flex-wrap:wrap">
                          <span class="badge accent">${esc(d.platform)}</span>
                          <span class="badge ${stCls}">${stLbl}</span>
                          <strong>${esc(title)}</strong>
                          ${srcUrl ? `<a href="${esc(srcUrl)}" target="_blank" rel="noopener noreferrer" style="font-size:12px">打开原帖 ↗</a>` : ""}
                        </div>
                        <small>${fmtDateTime(d.created_at)}</small>
                      </div>
                      ${trigTxt ? `<div class="chat-quote-box" style="margin-bottom:8px"><strong>${esc(sender)}：</strong>${esc(trigTxt)}</div>` : ""}
                      ${
                        editable
                          ? `<textarea class="outbox-edit" data-draft-text="${esc(d.draft_id)}" rows="2">${esc(d.effective_text || d.draft_text)}</textarea>`
                          : `<div style="font-size:13px;padding:6px 2px">${esc(d.effective_text || d.draft_text)}</div>`
                      }
                      ${deferredReason && !d.error ? `<div style="color:var(--amber, #d97706);font-size:12px;margin-top:4px">回落审阅原因：${esc(deferredReason)}</div>` : ""}
                      ${d.error ? `<div style="color:var(--red);font-size:12px;margin-top:4px">错误：${esc(d.error)}</div>` : ""}
                      ${
                        editable
                          ? `<div class="row" style="justify-content:flex-end;gap:8px;margin-top:8px">
                              <button class="btn small danger" data-outbox-discard="${esc(d.draft_id)}">✕ 丢弃</button>
                              <button class="btn small primary" data-outbox-approve="${esc(d.draft_id)}">✓ 批准并发送</button>
                            </div>`
                          : ""
                      }
                    </div>`;
                  })
                  .join("")}
              </div>`
            : emptyState("当前筛选下没有外发草稿。通道产生待确认的外发内容时会自动出现在这里。")
        }
      </div>
    </section>
  `;

  if (ctx.onBus) {
    ctx.onBus("outbox:changed", () => {
      if (state.page === "channels" && state.channelsTab === "hub") renderChannelsHub(root, ctx);
    });
    ctx.onBus("channels:changed", () => {
      if (state.page === "channels" && state.channelsTab === "hub") renderChannelsHub(root, ctx);
    });
  }

  if ($("ch-hub-refresh")) $("ch-hub-refresh").onclick = () => renderChannelsHub(root, ctx);
  root.querySelectorAll("[data-ch-go]").forEach((b) => {
    b.onclick = () => {
      const [pg, sub] = String(b.dataset.chGo || "").split(":");
      if (pg && ctx.navigate) ctx.navigate(pg, sub || "");
    };
  });
  root.querySelectorAll("[data-ch-ext-panel]").forEach((b) => {
    b.onclick = async () => {
      const ok = await openExternalPluginPanelForChannel(b.dataset.chExtPanel);
      if (!ok && ctx.navigate) ctx.navigate("extensions", "plugins");
    };
  });

  root.querySelectorAll("[data-ch-toggle]").forEach((sw) => {
    sw.onchange = async (e) => {
      const pid = sw.dataset.chToggle;
      try {
        await api(`/api/channels/${encodeURIComponent(pid)}/toggle`, {
          method: "POST",
          body: JSON.stringify({ enabled: e.target.checked }),
        });
        toast(`${pid} 通道已${e.target.checked ? "启用" : "停用"}`);
        if (ctx.syncTopBar) await ctx.syncTopBar();
        await renderChannelsHub(root, ctx);
      } catch (err) {
        toast(`切换失败: ${err.message || err}`, true);
        e.target.checked = !e.target.checked;
      }
    };
  });

  root.querySelectorAll("[data-outbox-st]").forEach((btn) => {
    btn.onclick = () => {
      state.outboxStatusFilter = btn.dataset.outboxSt;
      renderChannelsHub(root, ctx);
    };
  });

  root.querySelectorAll("[data-outbox-plat]").forEach((btn) => {
    btn.onclick = () => {
      state.outboxPlatformFilter = btn.dataset.outboxPlat || "";
      renderChannelsHub(root, ctx);
    };
  });

  root.querySelectorAll("[data-outbox-approve]").forEach((btn) => {
    btn.onclick = async () => {
      const id = btn.dataset.outboxApprove;
      const ta = root.querySelector(`[data-draft-text="${id}"]`);
      const text = ta ? ta.value.trim() : undefined;
      btn.disabled = true;
      try {
        await api(`/api/channels/outbox/${encodeURIComponent(id)}/approve`, {
          method: "POST",
          body: JSON.stringify({ text }),
        });
        toast("已发送成功");
        await renderChannelsHub(root, ctx);
      } catch (err) {
        toast(`发送失败: ${err.message || err}`, true);
        btn.disabled = false;
      }
    };
  });

  root.querySelectorAll("[data-outbox-discard]").forEach((btn) => {
    btn.onclick = async () => {
      const id = btn.dataset.outboxDiscard;
      await api(`/api/channels/outbox/${encodeURIComponent(id)}/discard`, { method: "POST" });
      toast("草稿已丢弃");
      await renderChannelsHub(root, ctx);
    };
  });
}
