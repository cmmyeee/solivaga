import { esc } from "../../md.js";
import { $, api, fmtDateTime, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

function statusBadge(health) {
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

function capPills(cap) {
  if (!cap) return "";
  const tags = [];
  if (cap.supports_dm) tags.push("私聊");
  if (cap.supports_group) tags.push("群聊");
  if (cap.supports_public_thread) tags.push("公开评论");
  if (cap.supports_meme) tags.push("表情包");
  if (cap.supports_image_in) tags.push("看图");
  if (!cap.default_hot_session) tags.push("无状态防串味");
  return tags.map((t) => `<span class="stage-pill">${esc(t)}</span>`).join("");
}

export async function renderChannelsHub(root, ctx) {
  const outboxFilter = state.outboxStatusFilter || "pending";
  const [chRes, outboxRes] = await Promise.all([
    api("/api/channels"),
    api(`/api/channels/outbox?status=${encodeURIComponent(outboxFilter)}&limit=60`),
  ]);
  const channels = chRes.channels || [];
  const biliCfg = chRes.bilibili_config || {};
  const biliCh = channels.find((c) => c.platform_id === "bilibili") || {};
  const biliHealth = biliCh.health || {};
  const biliRate = biliHealth.rate || { hour_sent: 0, hour_cap: 6, day_sent: 0, day_cap: 30 };
  const drafts = outboxRes.items || [];
  const pendingCount = Number(outboxRes.pending_count || chRes.pending_outbox || 0);

  root.innerHTML = `
    <section class="panel" style="margin-bottom:16px">
      <div class="panel-header">
        <div>
          <h2>多平台通道总览</h2>
          <small>统一管理所有聊天平台；公开评论区强制隔离私域记忆，其余窗口默认共享统一记忆池（可在「人设与记忆」改为严格隔离）</small>
        </div>
        <button class="btn small" id="ch-hub-refresh">↻ 刷新状态</button>
      </div>
      <div class="panel-body">
        <div class="grid-3">
          ${channels
            .map((ch) => {
              const h = ch.health || {};
              const pid = ch.platform_id;
              const canToggle = pid === "qq" || pid === "bilibili";
              return `<div class="model-card">
                <div class="row-between">
                  <strong>${esc(ch.display_name || pid)}</strong>
                  ${
                    canToggle
                      ? `<label class="switch"><input type="checkbox" data-ch-toggle="${esc(pid)}" ${h.enabled ? "checked" : ""} /><span class="switch-track"></span></label>`
                      : `<span class="badge green">核心常驻</span>`
                  }
                </div>
                <div class="row" style="gap:6px;flex-wrap:wrap">
                  ${statusBadge(h)}
                  ${h.account_masked ? `<code>${esc(h.account_masked)}</code>` : ""}
                  ${h.account_name ? `<small>${esc(h.account_name)}</small>` : ""}
                </div>
                <small>${esc(h.detail || ch.description || "")}</small>
                ${h.last_error ? `<small style="color:var(--red)">${esc(h.last_error)}</small>` : ""}
                <div class="row" style="gap:4px;flex-wrap:wrap">${capPills(ch.capabilities)}</div>
                <div class="row" style="gap:6px;margin-top:4px">
                  ${pid === "qq" ? `<button class="btn xs tonal" data-ch-jump="qq">配置 QQ 通道</button>` : ""}
                  ${pid === "bilibili" ? `<button class="btn xs tonal" data-ch-jump="network">扫码登录 B 站</button><button class="btn xs" id="ch-bili-poll-quick">立即拉取</button>` : ""}
                </div>
              </div>`;
            })
            .join("")}
          <div class="model-card" style="opacity:.76;border-style:dashed">
            <div class="row-between">
              <strong>微信通道（规划中）</strong>
              <span class="badge">二期预留</span>
            </div>
            <small>架构已解耦为标准 <code>ChannelAdapter</code>，后续确认个人号/企微方案后可直接热插接入。</small>
            <div class="row" style="gap:4px;flex-wrap:wrap">
              <span class="stage-pill">私聊/群聊预留</span>
              <span class="stage-pill">四档信任域就绪</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section class="panel" style="margin-bottom:16px">
      <div class="panel-header">
        <div>
          <h2>📺 B 站双向互动配置（评论 @/回复 + 白名单私信）</h2>
          <small>登录态：${biliHealth.logged_in ? `已登录 ${esc(biliHealth.account_name || biliHealth.account_masked || "")}${biliHealth.has_csrf ? " · CSRF 正常" : " · 缺少 bili_jct，请重新扫码"}` : "未登录（请先到「B站 · 联网 · 梗库」扫码登录）"} · 与 B 站工具共享登录态（切人格不切号） · 发送配额：本小时 ${biliRate.hour_sent}/${biliRate.hour_cap} · 今日 ${biliRate.day_sent}/${biliRate.day_cap}</small>
        </div>
        <div class="row" style="gap:6px">
          <button class="btn small" id="bc-goto-login">扫码登录 B 站</button>
          <button class="btn small tonal" id="bc-poll-now">立即拉取一轮</button>
          <button class="btn small primary" id="bc-save">保存并生效</button>
        </div>
      </div>
      <div class="panel-body">
        <div class="row" style="gap:16px;flex-wrap:wrap;margin-bottom:12px">
          ${toggleSwitchHtml("bc-enabled", Boolean(biliCfg.enabled), "启用 B 站互动通道")}
          ${toggleSwitchHtml("bc-comments", biliCfg.comments_enabled !== false, "评论区 @我的 / 回复我的")}
          ${toggleSwitchHtml("bc-review", biliCfg.review_before_send !== false, "先入草稿审阅箱（推荐防风控）")}
          ${toggleSwitchHtml("bc-dm", biliCfg.dm_enabled !== false, "白名单私信")}
          ${toggleSwitchHtml("bc-daystream", biliCfg.push_highlights_to_day_stream !== false, "把评论区有趣见闻同步给主脑")}
        </div>
        <div class="form-grid">
          <label class="field"><span>轮询间隔（秒，≥30）</span><input id="bc-poll-iv" type="number" min="30" max="600" value="${Number(biliCfg.poll_interval_sec ?? 90)}" /></label>
          <label class="field"><span>每小时外发硬上限</span><input id="bc-max-h" type="number" min="1" max="30" value="${Number(biliCfg.max_replies_per_hour ?? 6)}" /></label>
          <label class="field"><span>每日外发硬上限</span><input id="bc-max-d" type="number" min="1" max="100" value="${Number(biliCfg.max_replies_per_day ?? 30)}" /></label>
          <label class="field"><span>单楼最多回复轮数（防对线）</span><input id="bc-max-turns" type="number" min="1" max="5" value="${Number(biliCfg.max_turns_per_thread ?? 2)}" /></label>
          <label class="field"><span>主人的 B 站 UID（跨平台认主）</span><input id="bc-owner-uid" value="${esc(biliCfg.owner_uid || "")}" placeholder="数字 UID，留空不设" /></label>
          <label class="field"><span>私信白名单 UID（逗号分隔）</span><input id="bc-dm-uids" value="${esc((biliCfg.allowed_dm_uids || []).join(", "))}" placeholder="仅回应列表内用户与主人" /></label>
          <label class="field"><span>免审阅自动回复 UID（逗号分隔）</span><input id="bc-auto-uids" value="${esc((biliCfg.auto_send_whitelist_uids || []).join(", "))}" placeholder="填主人/熟人 UID 可跳过审阅箱" /></label>
          <label class="field"><span>仅限监听的视频/动态 OID（逗号分隔）</span><input id="bc-oids" value="${esc((biliCfg.allowed_comment_oids || []).join(", "))}" placeholder="留空表示所有 @/回复通知" /></label>
          <label class="field" style="grid-column:1/-1"><span>公开评论区场合分寸提示（只约束场合分寸，不改核心性格）</span><textarea id="bc-style" rows="2">${esc(biliCfg.comment_style_hint || "")}</textarea></label>
        </div>
      </div>
    </section>

    <section class="panel">
      <div class="panel-header">
        <div>
          <h2>📮 公开广场外发审阅箱 ${pendingCount ? `<span class="badge amber">待审 ${pendingCount}</span>` : ""}</h2>
          <small>公开评论草稿先停在这里，确认语气与内容后再一键发出；支持直接修改文案后再发送</small>
        </div>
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
      </div>
      <div class="panel-body">
        ${
          drafts.length
            ? `<div class="list-stack" style="max-height:560px">
                ${drafts
                  .map((d) => {
                    const meta = d.target_meta || {};
                    const tc = meta.thread_context || {};
                    const title = meta.title || tc.title || d.stream_id;
                    const srcUrl = meta.source_url || tc.source_url || "";
                    const sender = meta.sender_name || "路人";
                    const trigTxt = meta.trigger_text || "";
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
            : `<div class="empty-state">当前筛选下没有外发草稿。开启 B 站评论监听后，Solivaga 拟好的评论会自动出现在这里等待确认。</div>`
        }
      </div>
    </section>
  `;

  window.__sfRefreshChannelsHub = () => {
    if (state.page === "channels" && state.channelsTab === "hub") {
      renderChannelsHub(root, ctx);
    }
  };

  if ($("ch-hub-refresh")) $("ch-hub-refresh").onclick = () => renderChannelsHub(root, ctx);
  if ($("bc-goto-login")) $("bc-goto-login").onclick = () => ctx.navigate("channels", "network");
  root.querySelectorAll("[data-ch-jump]").forEach((b) => {
    b.onclick = () => ctx.navigate("channels", b.dataset.chJump);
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
        await renderChannelsHub(root, ctx);
      } catch (err) {
        toast(`切换失败: ${err.message}`, true);
        e.target.checked = !e.target.checked;
      }
    };
  });

  const doPoll = async () => {
    try {
      const res = await api("/api/channels/bilibili/poll", { method: "POST" });
      toast(res.ok ? `拉取完成：新增 ${res.count || 0} 条互动` : `拉取未成功: ${res.error || "请先扫码登录 B 站"}`, !res.ok);
      await renderChannelsHub(root, ctx);
    } catch (err) {
      toast(`拉取失败: ${err.message}`, true);
    }
  };
  if ($("bc-poll-now")) $("bc-poll-now").onclick = doPoll;
  if ($("ch-bili-poll-quick")) $("ch-bili-poll-quick").onclick = doPoll;

  if ($("bc-save")) {
    $("bc-save").onclick = async () => {
      try {
        await api("/api/channels/bilibili/config", {
          method: "PUT",
          body: JSON.stringify({
            enabled: $("bc-enabled").checked,
            comments_enabled: $("bc-comments").checked,
            review_before_send: $("bc-review").checked,
            dm_enabled: $("bc-dm").checked,
            push_highlights_to_day_stream: $("bc-daystream").checked,
            poll_interval_sec: Number($("bc-poll-iv").value || 90),
            max_replies_per_hour: Number($("bc-max-h").value || 6),
            max_replies_per_day: Number($("bc-max-d").value || 30),
            max_turns_per_thread: Number($("bc-max-turns").value || 2),
            owner_uid: $("bc-owner-uid").value.trim(),
            allowed_dm_uids: $("bc-dm-uids").value.trim(),
            auto_send_whitelist_uids: $("bc-auto-uids").value.trim(),
            allowed_comment_oids: $("bc-oids").value.trim(),
            comment_style_hint: $("bc-style").value.trim(),
          }),
        });
        toast("B 站互动通道配置已保存");
        await renderChannelsHub(root, ctx);
      } catch (err) {
        toast(`保存失败: ${err.message}`, true);
      }
    };
  }

  root.querySelectorAll("[data-outbox-st]").forEach((btn) => {
    btn.onclick = () => {
      state.outboxStatusFilter = btn.dataset.outboxSt;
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
        toast(`发送失败: ${err.message}`, true);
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
