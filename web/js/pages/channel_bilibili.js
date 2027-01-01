import { esc } from "../../md.js";
import { $, api, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

// B 站接入单页：扫码登录 / Cookie / 代理 / 工具开关（plugins.bilibili）
// 与评论 @/回复、白名单私信互动（channels.bilibili）合二为一。
export async function renderChannelBilibili(root, ctx) {
  const [chRes, appCfg, biliStatusRes] = await Promise.all([
    api("/api/channels"),
    api("/api/config/app"),
    api("/api/plugins/bilibili/status").catch(() => ({ status: {} })),
  ]);
  state.appCfg = appCfg;
  const biliToolCfg = (appCfg.plugins || {}).bilibili || {};
  const biliChCfg = chRes.bilibili_config || {};
  const surfCfg = (appCfg.plugins || {}).surf || {};
  const acc = biliStatusRes.status || {};
  const ch = (chRes.channels || []).find((c) => c.platform_id === "bilibili") || {};
  const health = ch.health || {};
  const rate = health.rate || { hour_sent: 0, hour_cap: 6, day_sent: 0, day_cap: 30 };
  const loggedIn = Boolean(acc.logged_in || health.logged_in);

  root.innerHTML = `
    <div class="page-heading">
      <div>
        <h1>B 站接入</h1>
        <p>登录态与工具、互动通道共享同一账号（切人格不切号）：${loggedIn ? `已登录 ${esc(acc.uname || health.account_name || health.account_masked || "")}` : "当前匿名模式"} · 发送配额：本小时 ${rate.hour_sent}/${rate.hour_cap} · 今日 ${rate.day_sent}/${rate.day_cap}</p>
      </div>
      <div class="row" style="gap:6px">
        <button class="btn small tonal" id="bc-poll-now">立即拉取一轮</button>
        <button class="btn small primary" id="bc-save">保存并生效</button>
      </div>
    </div>

    <div class="grid-2">
      <section class="panel">
        <div class="panel-header">
          <div><h2>账号与工具</h2><small>扫码登录 / Cookie 导入 / 代理；工具与互动通道共享登录态</small></div>
          ${toggleSwitchHtml("bili-en", Boolean(biliToolCfg.enabled), biliToolCfg.enabled ? "B站工具已开" : "已关")}
        </div>
        <div class="panel-body">
          <div class="row" style="margin-bottom:10px">
            <button class="btn primary small" id="bili-qr-start-btn">📱 扫码登录</button>
            <button class="btn small" id="bili-cookie-btn">🔑 导入 Cookie</button>
            ${loggedIn ? `<button class="btn small danger" id="bili-logout-btn">退出登录</button>` : ""}
          </div>
          ${
            state.biliQrImg || state.biliQrSvg
              ? `<div style="border:1px solid var(--line);border-radius:var(--radius);padding:12px;text-align:center;margin-bottom:10px;background:#fff;color:#111">
                  ${state.biliQrImg ? `<img src="${esc(state.biliQrImg)}" style="width:185px;height:185px" />` : `<img src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(state.biliQrSvg)}" style="width:185px;height:185px" alt="Bilibili QR" />`}
                  <div id="bili-qr-msg" style="margin-top:6px"><small>${esc(state.biliQrMsg)}</small></div>
                  <button class="btn small" id="bili-qr-cancel-btn" style="margin-top:6px">取消</button>
                </div>`
              : ""
          }
          <div id="bili-cookie-box" class="hidden" style="margin-bottom:10px">
            <div class="row"><input id="bili-cookie-input" type="password" style="flex:1" placeholder="SESSDATA=...; bili_jct=..." /><button class="btn small primary" id="bili-cookie-submit">导入</button></div>
          </div>
          <div class="form-grid">
            <label class="field"><span>公共代理 (如 http://127.0.0.1:7890)</span><input id="bili-proxy" value="${esc(biliToolCfg.proxy_url || surfCfg.proxy_url || "")}" placeholder="留空直连" /></label>
          </div>
          <small class="muted" style="display:block;margin-top:8px">代理会同时写入联网搜索（Surf）的 proxy_url；代理本身在「插件与能力 → 联网与梗库」里有独立说明。</small>
        </div>
      </section>

      <section class="panel">
        <div class="panel-header">
          <div><h2>评论与私信互动</h2><small>${health.enabled ? "互动通道已启用" : "互动通道未启用"} · ${loggedIn ? "登录态正常" : "未登录，请先扫码"}</small></div>
          <span class="badge ${loggedIn ? "green" : "amber"}">${loggedIn ? "已登录" : "未登录"}</span>
        </div>
        <div class="panel-body">
          <div class="row" style="gap:16px;flex-wrap:wrap;margin-bottom:12px">
            ${toggleSwitchHtml("bc-enabled", Boolean(biliChCfg.enabled), "启用 B 站互动通道")}
            ${toggleSwitchHtml("bc-comments", biliChCfg.comments_enabled !== false, "评论区 @我的 / 回复我的")}
            ${toggleSwitchHtml("bc-review", biliChCfg.review_before_send !== false, "先入草稿审阅箱（推荐防风控）")}
            ${toggleSwitchHtml("bc-dm", biliChCfg.dm_enabled !== false, "白名单私信")}
          </div>
          <div class="form-grid">
            <label class="field"><span>轮询间隔（秒，≥30）</span><input id="bc-poll-iv" type="number" min="30" max="600" value="${Number(biliChCfg.poll_interval_sec ?? 90)}" /></label>
            <label class="field"><span>每小时外发硬上限</span><input id="bc-max-h" type="number" min="1" max="30" value="${Number(biliChCfg.max_replies_per_hour ?? 6)}" /></label>
            <label class="field"><span>每日外发硬上限</span><input id="bc-max-d" type="number" min="1" max="100" value="${Number(biliChCfg.max_replies_per_day ?? 30)}" /></label>
            <label class="field"><span>单楼最多回复轮数（防对线）</span><input id="bc-max-turns" type="number" min="1" max="5" value="${Number(biliChCfg.max_turns_per_thread ?? 2)}" /></label>
            <label class="field"><span>主人的 B 站 UID（跨平台认主）</span><input id="bc-owner-uid" value="${esc(biliChCfg.owner_uid || "")}" placeholder="数字 UID，留空不设" /></label>
            <label class="field"><span>私信白名单 UID（逗号分隔）</span><input id="bc-dm-uids" value="${esc((biliChCfg.allowed_dm_uids || []).join(", "))}" placeholder="仅回应列表内用户与主人" /></label>
            <label class="field"><span>免审阅自动回复 UID（逗号分隔）</span><input id="bc-auto-uids" value="${esc((biliChCfg.auto_send_whitelist_uids || []).join(", "))}" placeholder="填主人/熟人 UID 可跳过审阅箱" /></label>
            <label class="field"><span>仅限监听的视频/动态 OID（逗号分隔）</span><input id="bc-oids" value="${esc((biliChCfg.allowed_comment_oids || []).join(", "))}" placeholder="留空表示所有 @/回复通知" /></label>
            <label class="field" style="grid-column:1/-1"><span>公开评论区场合分寸提示（只约束场合分寸，不改核心性格）</span><textarea id="bc-style" rows="2">${esc(biliChCfg.comment_style_hint || "")}</textarea></label>
          </div>
        </div>
      </section>
    </div>
  `;

  if ($("bili-en")) {
    $("bili-en").onchange = async (e) => {
      await api("/api/plugins/bilibili/toggle", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
      renderChannelBilibili(root, ctx);
    };
  }
  if ($("bili-logout-btn")) {
    $("bili-logout-btn").onclick = async () => {
      await api("/api/plugins/bilibili/logout", { method: "POST" });
      renderChannelBilibili(root, ctx);
    };
  }
  $("bili-cookie-btn").onclick = () => $("bili-cookie-box").classList.toggle("hidden");
  $("bili-cookie-submit").onclick = async () => {
    await api("/api/plugins/bilibili/login/import", { method: "POST", body: JSON.stringify({ cookie: $("bili-cookie-input").value.trim() }) });
    toast("Cookie 已导入");
    renderChannelBilibili(root, ctx);
  };

  $("bili-qr-start-btn").onclick = async () => {
    const res = await api("/api/plugins/bilibili/login/start", { method: "POST" });
    state.biliQrKey = res.qrcode_key;
    state.biliQrImg = res.image_data_url || "";
    state.biliQrSvg = res.svg || "";
    state.biliQrMsg = "请手机 B 站扫码";
    if (state._biliPollTimer) clearInterval(state._biliPollTimer);
    renderChannelBilibili(root, ctx);
    let pollCount = 0;
    state._biliPollTimer = setInterval(async () => {
      if (!state.biliQrKey || state.page !== "channels" || state.channelsTab !== "bilibili") {
        clearInterval(state._biliPollTimer);
        state._biliPollTimer = null;
        return;
      }
      pollCount += 1;
      if (pollCount > 90) {
        clearInterval(state._biliPollTimer);
        state._biliPollTimer = null;
        if ($("bili-qr-msg")) $("bili-qr-msg").textContent = "扫码超时，请重新生成二维码";
        return;
      }
      try {
        const p = await api("/api/plugins/bilibili/login/poll", { method: "POST", body: JSON.stringify({ qrcode_key: state.biliQrKey }) });
        if (p.state === "logged_in") {
          clearInterval(state._biliPollTimer);
          state._biliPollTimer = null;
          state.biliQrKey = "";
          state.biliQrImg = "";
          state.biliQrSvg = "";
          renderChannelBilibili(root, ctx);
        } else if (p.state === "expired") {
          clearInterval(state._biliPollTimer);
          state._biliPollTimer = null;
          state.biliQrMsg = p.message || "二维码已过期，请重新获取";
          if ($("bili-qr-msg")) $("bili-qr-msg").textContent = state.biliQrMsg;
        } else if ($("bili-qr-msg")) {
          $("bili-qr-msg").textContent = p.message || "";
        }
      } catch (err) {
        if ($("bili-qr-msg")) $("bili-qr-msg").textContent = `轮询异常：${err.message || err}`;
      }
    }, 2000);
  };
  if ($("bili-qr-cancel-btn")) {
    $("bili-qr-cancel-btn").onclick = () => {
      clearInterval(state._biliPollTimer);
      state._biliPollTimer = null;
      state.biliQrKey = "";
      state.biliQrImg = "";
      state.biliQrSvg = "";
      renderChannelBilibili(root, ctx);
    };
  }

  if ($("bc-poll-now")) {
    $("bc-poll-now").onclick = async () => {
      try {
        const res = await api("/api/channels/bilibili/poll", { method: "POST" });
        toast(res.ok ? `拉取完成：新增 ${res.count || 0} 条互动` : `拉取未成功: ${res.error || "请先扫码登录 B 站"}`, !res.ok);
        renderChannelBilibili(root, ctx);
      } catch (err) {
        toast(`拉取失败: ${err.message || err}`, true);
      }
    };
  }

  $("bc-save").onclick = async () => {
    try {
      await api("/api/channels/bilibili/config", {
        method: "PUT",
        body: JSON.stringify({
          enabled: $("bc-enabled").checked,
          comments_enabled: $("bc-comments").checked,
          review_before_send: $("bc-review").checked,
          dm_enabled: $("bc-dm").checked,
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
      const proxy = $("bili-proxy").value.trim();
      const next = structuredClone(state.appCfg);
      next.plugins.bilibili = { ...(next.plugins.bilibili || {}), proxy_url: proxy };
      next.plugins.surf = { ...(next.plugins.surf || {}), proxy_url: proxy };
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res && res.config) state.appCfg = res.config;
      toast("B 站接入配置已保存");
      renderChannelBilibili(root, ctx);
    } catch (err) {
      toast(`保存失败: ${err.message || err}`, true);
    }
  };
}
