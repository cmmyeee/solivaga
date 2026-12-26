import { esc } from "../../md.js";
import { $, api, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

const anchorBase = "/api/backends/anchor";
const anchorApi = (path, opts) => api(anchorBase + path, opts);
const engineBase = "/api/qq/engine";
const engineApi = (path, opts) => api(engineBase + path, opts);

const ENGINE_MODES = [
  { id: "napuketto", label: "Napuketto (MIT 开源托管)" },
  { id: "external", label: "外部自备 OneBot v11" },
  { id: "anchor", label: "Anchor (本机兼容)" },
];

// 登录码有效期倒计时：QQ 扫码码约 2 分钟失效。
function qrLeftText(info) {
  const age = Number(info && info.qr_age_sec != null ? info.qr_age_sec : 0);
  const ttl = Number((info && info.qr_ttl_sec) || 150);
  const left = Math.max(0, ttl - age);
  return left <= 0 ? "已过期，等换新码" : `剩余 ${left} 秒`;
}

function renderDoctorPanel(doc) {
  if (!doc || !Array.isArray(doc.checks)) return "";
  const sum = doc.summary || {};
  const badgeCls = doc.status === "pass" ? "green" : doc.status === "warn" ? "amber" : "red";
  return `
    <div style="margin-top:10px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--surface-2)">
      <div class="row-between" style="margin-bottom:6px">
        <strong>🩺 环境体检报告</strong>
        <span class="badge ${badgeCls}">${esc(doc.status || "unknown")} · 通过 ${esc(sum.pass ?? 0)} / 警告 ${esc(sum.warn ?? 0)} / 失败 ${esc(sum.fail ?? 0)}</span>
      </div>
      <div class="list-stack" style="max-height:200px">
        ${doc.checks
          .map((c) => {
            const cls = c.status === "pass" ? "green" : c.status === "warn" ? "amber" : "red";
            return `<div class="item-box row" style="gap:8px;align-items:flex-start">
              <span class="badge ${cls}" style="flex-shrink:0">${esc(c.status)}</span>
              <small><b>[${esc(c.group || c.id || "")}]</b> ${esc(c.message || "")}</small>
            </div>`;
          })
          .join("")}
      </div>
    </div>
  `;
}

function renderQrCard(info, qrImgBase, label) {
  if (!info || info.engine_online) return "";
  if (info.qr_available) {
    return `
      <div id="qq-qr-card" style="margin-top:10px;padding:12px;border:1px solid var(--line);border-radius:12px;background:var(--surface-2);display:flex;gap:16px;align-items:center;flex-wrap:wrap">
        <img id="qq-qr-img" src="${qrImgBase}&ts=${Date.now()}" style="width:240px;height:240px;border-radius:8px;background:#fff;padding:8px;image-rendering:pixelated" alt="${esc(label)} 登录二维码" />
        <div style="flex:1;min-width:220px">
          <strong>📱 等待手机 QQ 扫码登录 <small id="qq-qr-age">(${qrLeftText(info)})</small></strong>
          <div style="margin-top:4px"><small>手机 QQ → 右上角「+」→ 扫一扫。本页每 5 秒自动同步登录状态，登录成功后将自动接入。</small></div>
          ${info.qr_url ? `<div style="margin-top:6px"><small>链接: <code id="qq-qr-link">${esc(info.qr_url)}</code></small></div>` : ""}
          <div class="row" style="margin-top:8px"><button class="btn small" id="qq-qr-refresh">🔄 重新检测</button></div>
        </div>
      </div>
    `;
  }
  if (info.qr_stale) {
    return `
      <div id="qq-qr-card" style="margin-top:10px;padding:12px;border:1px dashed var(--line);border-radius:12px;background:var(--surface-2)">
        <strong>⏳ 二维码刚过期</strong>
        <div style="margin-top:4px"><small>上一张是 ${esc(info.qr_age_sec)} 秒前生成的（有效期约 ${esc(info.qr_ttl_sec || 150)} 秒），已不能扫。请等待协议端换码，或重新点击启动拉一张新码。</small></div>
      </div>
    `;
  }
  return "";
}

export async function renderQQ(root) {
  const [cfg, gStat] = await Promise.all([
    api("/api/config/app"),
    api("/api/guard/status"),
  ]);
  state.appCfg = cfg;
  const ob = cfg.onebot || {};
  const g = cfg.guard || {};
  const npkCfg = (cfg.plugins && cfg.plugins.napuketto) || {};
  const activeMode = ["napuketto", "external", "anchor"].includes(ob.engine_mode) ? ob.engine_mode : "anchor";
  if (!["napuketto", "external", "anchor"].includes(state.qqEngineViewMode)) {
    state.qqEngineViewMode = activeMode;
  }
  const viewMode = state.qqEngineViewMode;

  const engInfo = await (
    viewMode === "anchor"
      ? anchorApi("").catch(() => null)
      : engineApi(`?mode=${encodeURIComponent(viewMode)}`).catch(() => null)
  );
  state.qqEngineInfo = engInfo;
  if (viewMode === "anchor") state.anchorInfo = engInfo;

  const obStatus = gStat.onebot || {};
  const probe = state.probeResult;
  const engPort = (engInfo && engInfo.port) || (viewMode === "napuketto" ? npkCfg.ws_port || 3001 : 3001);
  const engHttpPort = (engInfo && engInfo.http_port) || (viewMode === "napuketto" ? npkCfg.http_port || 3000 : 3000);
  const engSelf = (engInfo && engInfo.engine && engInfo.engine.self) || {};
  const issues = (engInfo && engInfo.issues) || [];
  const isManaged = viewMode === "napuketto" || viewMode === "anchor";
  const needSwitch = Boolean(
    isManaged &&
      engInfo &&
      engInfo.engine_online &&
      ((ob.ws_url && engInfo.ws_url && ob.ws_url !== engInfo.ws_url) || activeMode !== viewMode),
  );
  const topBannerCls = obStatus.online ? "ok" : needSwitch ? "warn" : ob.enabled ? "warn" : "info";
  const modeDisplayName = viewMode === "napuketto" ? "Napuketto (MIT)" : viewMode === "external" ? "外部 OneBot v11" : "锚 Anchor";
  const topBannerTitle = obStatus.online
    ? `QQ 已连线 · ${esc(obStatus.self_nickname || engSelf.nickname || obStatus.account_id_masked || "")} (${esc(activeMode)} · ${esc(obStatus.connection_mode || ob.connection_mode)} → ${esc(ob.ws_url || "")})`
    : needSwitch
      ? `${esc(modeDisplayName)} 已在 ${esc(engInfo.ws_url)} 上线，点击右侧按钮立即接入`
      : `OneBot 未连上 (${esc(obStatus.status || "disconnected")} · 引擎: ${esc(activeMode)} · ${esc(ob.ws_url || "")})`;

  const renderNapukettoCard = () => {
    const d = engInfo || {};
    const docMatches = state.qqDoctorResult && state.qqDoctorResult.mode === "napuketto" ? state.qqDoctorResult : null;
    const qqArt = d.qq_artifact || {};
    const qqUpd = d.qq_update || {};
    const artStatus = qqArt.status || "ok";
    const artBadgeCls = artStatus === "ok" ? "green" : artStatus === "outdated" ? "red" : "amber";
    const artBadgeText =
      artStatus === "outdated"
        ? `QQ 构件过旧: ${qqArt.active_version || "旧版"} (需 >= ${qqArt.min_known_version || "9.9.33"})`
        : artStatus === "managed_missing"
          ? "受管 QQ 构件未下载"
          : artStatus === "missing"
            ? "未检测到本机 QQ (可下载推荐构件)"
            : artStatus === "behind"
              ? `QQ 构件: ${qqArt.active_version || ""} (可升 ${qqArt.recommended_version || ""})`
              : qqArt.active_version
                ? `QQ 构件: ${qqArt.active_version}${qqArt.source === "managed" ? " · 受管隔离" : ""}`
                : "QQ 构件: 自动探测";
    const updRunning = Boolean(qqUpd.running);
    const updBtnLabel = updRunning
      ? "⏳ 正在下载 QQ 构件..."
      : qqArt.managed_ready
        ? `🔄 更新推荐 QQ 构件 (${qqArt.managed_version || "已缓存"})`
        : `⬇️ 下载推荐 QQ 构件${qqArt.recommended_version ? ` (${qqArt.recommended_version})` : ""}`;
    const showArtBanner =
      updRunning ||
      qqUpd.status === "error" ||
      qqUpd.status === "done" ||
      artStatus === "outdated" ||
      artStatus === "managed_missing";
    const artBannerCls =
      qqUpd.status === "error" || artStatus === "outdated"
        ? "warn"
        : qqUpd.status === "done" && !updRunning
          ? "ok"
          : "info";
    const artBannerHtml = showArtBanner
      ? `<div class="alert-box ${artBannerCls} row-between" style="margin-bottom:10px;gap:10px;flex-wrap:wrap">
          <div style="flex:1;min-width:220px">
            ${
              updRunning
                ? `<strong>⏳ 正在准备受管推荐 QQ 构件（不影响本机桌面 QQ）</strong><div><small id="npk-qq-upd-stage">${esc(qqUpd.stage || "下载与 7z 解包中，请稍候…")}</small></div>`
                : qqUpd.status === "error"
                  ? `<strong>⚠️ 推荐 QQ 构件下载失败</strong><div><small>${esc(qqUpd.error || "请检查网络连接后重试")}</small></div>`
                  : qqUpd.status === "done"
                    ? `<strong>✅ ${esc(qqUpd.stage || `受管 QQ 构件 ${qqUpd.version || ""} 已就绪`)}</strong><div><small>启动 Napuketto 时将自动使用隔离的新版构件，无需改动你电脑上的桌面 QQ。</small></div>`
                    : `<strong>${artStatus === "outdated" ? "⚠️ 本机 QQ 构件版本过旧" : "ℹ️ 受管 QQ 构件尚未下载"}</strong><div><small>${esc(qqArt.message || "")}</small></div>`
            }
          </div>
          <button class="btn small ${artStatus === "outdated" || artStatus === "managed_missing" ? "primary" : "tonal"}" id="npk-qq-update-btn" ${updRunning ? "disabled" : ""}>${esc(updBtnLabel)}</button>
        </div>`
      : "";
    return `
      <div class="panel" style="margin-bottom:16px">
        <div class="panel-header">
          <div>
            <h2>🧩 Napuketto 开源协议端 (MIT${d.version ? ` · v${esc(d.version)}` : ""})</h2>
            <small>公开分发推荐 · Node.js >= 24.11 · HTTP :${esc(engHttpPort)} / WS :${esc(engPort)}</small>
          </div>
          <div class="row" style="flex-wrap:wrap;gap:6px">
            ${activeMode !== "napuketto" ? `<button class="btn small tonal" id="qq-set-active-mode">✅ 设为当前引擎</button>` : `<span class="badge green">当前生效</span>`}
            <button class="btn small" id="npk-detect-btn">🔍 检测</button>
            <button class="btn small" id="npk-doctor-btn">🩺 环境体检</button>
            ${!showArtBanner ? `<button class="btn small" id="npk-qq-update-btn" ${updRunning ? "disabled" : ""}>${esc(updBtnLabel)}</button>` : ""}
            <button class="btn small tonal" id="npk-connect-btn">🔌 接入引擎</button>
            <button class="btn small primary" id="npk-launch-btn">🚀 启动 Napuketto</button>
            <button class="btn small danger" id="npk-stop-btn">⏹ 停止</button>
          </div>
        </div>
        <div class="panel-body">
          <div class="row" style="margin-bottom:10px;flex-wrap:wrap;gap:6px">
            <span class="badge ${d.installed ? "green" : "red"}">${d.installed ? `CLI 已安装 (${esc(d.install_dir)})` : "未安装 @napuketto/cli"}</span>
            <span class="badge ${d.node_ok ? "green" : "red"}">${d.node_ok ? `Node ${esc(d.node_version || "OK")}` : `Node 不满足 (${esc(d.node_version || "未找到")}，需 >= 24.11)`}</span>
            <span class="badge ${artBadgeCls}">${esc(artBadgeText)}</span>
            <span class="badge ${d.qq_uin_valid ? "green" : "amber"}">${d.qq_uin_valid ? `Bot QQ: ${esc(d.qq_uin_masked)}` : "未填有效 Bot QQ 号"}</span>
            <span class="badge ${d.engine_online ? "green" : "amber"}">${d.engine_online ? `在线 · ${esc(engSelf.nickname || engSelf.user_id_masked || "就绪")}` : `状态: ${esc(d.login_phase || "stopped")}`}</span>
          </div>
          ${artBannerHtml}

          <div class="form-grid" style="margin-bottom:10px">
            <label class="field"><span>Bot QQ 号 (必填，留 *** 不改)</span><input id="npk-qq-uin" placeholder="输入 5~11 位真实 QQ 小号" value="${esc(npkCfg.qq_uin || "")}" /></label>
            <label class="field"><span>HTTP 端口</span><input id="npk-http-port" type="number" value="${esc(npkCfg.http_port ?? 3000)}" /></label>
            <label class="field"><span>WS 端口</span><input id="npk-ws-port" type="number" value="${esc(npkCfg.ws_port ?? 3001)}" /></label>
            <label class="field"><span>协议层 Token (127.0.0.1 可留空)</span><input id="npk-token" type="password" placeholder="留空表示本机免鉴权" value="${esc(npkCfg.token || "")}" /></label>
            <label class="field"><span>安装目录 (留空自动探测)</span><input id="npk-install-dir" placeholder="默认 user_data/napuketto" value="${esc(npkCfg.install_dir || "")}" /></label>
            <label class="field"><span>Node.js 路径 (留空自动探测)</span><input id="npk-node-path" placeholder="需 Node >= 24.11" value="${esc(npkCfg.node_path || "")}" /></label>
            <label class="field"><span>QQNT 路径 (可选覆盖)</span><input id="npk-qq-path" placeholder="留空自动探测（开启受管隔离时无需填写）" value="${esc(npkCfg.qq_path || "")}" /></label>
            <div class="field" style="justify-content:center">
              <div class="setting-row" style="margin:0;padding:4px 0"><span>桌面启动时自动拉起</span>${toggleSwitchHtml("npk-autostart", Boolean(npkCfg.auto_start))}</div>
            </div>
          </div>

          <div class="row" style="gap:16px;flex-wrap:wrap;margin-bottom:8px">
            <label class="row" style="font-size:12px;gap:6px"><input type="checkbox" id="npk-native-media-patch" ${npkCfg.native_media_patch !== false ? "checked" : ""} /> 启用 Windows 收图兼容补丁（推荐开启，否则收到的图片会显示「图片不可用」）</label>
            <label class="row" style="font-size:12px;gap:6px"><input type="checkbox" id="npk-use-managed-qq" ${npkCfg.use_managed_qq ? "checked" : ""} /> 优先使用受管新版 QQ 构件（隔离本机旧 QQ，不改桌面 QQ）</label>
            <label class="row" style="font-size:12px;gap:6px"><input type="checkbox" id="npk-kill-desktop-qq" /> 启动 Napuketto 时顺便关闭桌面 QQ（防同号互踢）</label>
            <label class="row" style="font-size:12px;gap:6px"><input type="checkbox" id="npk-qr-only" /> 强制扫码登录（跳过快速登录直接出码；快速登录失败也会自动回退扫码）</label>
          </div>
          ${issues.length ? `<div class="list-stack" style="max-height:130px;margin-bottom:8px">${issues.map((msg) => `<div class="item-box"><small>${esc(msg)}</small></div>`).join("")}</div>` : ""}
          ${renderQrCard(d, `${engineBase}/qr?mode=napuketto`, "Napuketto")}
          ${renderDoctorPanel(docMatches)}
        </div>
      </div>
    `;
  };

  const renderExternalCard = () => {
    const d = engInfo || {};
    const docMatches = state.qqDoctorResult && state.qqDoctorResult.mode === "external" ? state.qqDoctorResult : null;
    const revEndpoint = d.reverse_ws_endpoint || obStatus.reverse_ws_endpoint || "ws://127.0.0.1:9300/ws/onebot";
    return `
      <div class="panel" style="margin-bottom:16px">
        <div class="panel-header">
          <div>
            <h2>🔌 外部自备 OneBot v11 协议端（零绑定）</h2>
            <small>兼容任意标准 OneBot v11 实现：Napuketto CLI / NapCat / Lagrange.OneBot / LLOneBot</small>
          </div>
          <div class="row" style="flex-wrap:wrap;gap:6px">
            ${activeMode !== "external" ? `<button class="btn small primary" id="qq-set-active-mode">✅ 设为外部模式</button>` : `<span class="badge green">当前生效</span>`}
            <button class="btn small" id="ext-doctor-btn">🩺 连通体检</button>
            <button class="btn small tonal" id="ext-reconnect-btn">🔄 立即重连</button>
          </div>
        </div>
        <div class="panel-body">
          <div class="row" style="margin-bottom:10px;flex-wrap:wrap;gap:6px">
            <span class="badge green">纯协议解耦 · 不托管外部进程</span>
            <span class="badge ${d.engine_online ? "green" : "amber"}">${d.engine_online ? `已连线 · ${esc(engSelf.nickname || engSelf.user_id_masked || "在线")}` : "等待外部协议端连线"}</span>
            <span class="badge">${esc(ob.connection_mode === "reverse" ? `反向 WS 监听: ${revEndpoint}` : `正向 WS 目标: ${ob.ws_url || "ws://127.0.0.1:3001"}`)}</span>
          </div>
          <div class="item-box" style="margin-bottom:8px">
            <small>
              <b>使用方式：</b>在下方「OneBot v11 参数与白名单」选择 <code>forward</code>（连到你本机/远端协议端 WS 地址，如 <code>ws://127.0.0.1:3001</code>）
              或 <code>reverse</code>（在你的协议端配置反向 WS 指向 <code>${esc(revEndpoint)}</code> 并填写一致的 Access Token），保存后即可直接通讯。
            </small>
          </div>
          ${issues.length ? `<div class="list-stack" style="max-height:110px">${issues.map((msg) => `<div class="item-box"><small>${esc(msg)}</small></div>`).join("")}</div>` : ""}
          ${renderDoctorPanel(docMatches)}
        </div>
      </div>
    `;
  };

  const renderAnchorCard = () => {
    const anchor = engInfo;
    return `
      <div class="panel" style="margin-bottom:16px">
        <div class="panel-header">
          <div>
            <h2>⚓ 锚 Anchor 协议端 (${esc((anchor && anchor.version) || "2.5")})</h2>
            <small>本机旧版兼容模式（公开版不再内置打包） · HTTP :${esc(engHttpPort)} / WS :${esc(engPort)}</small>
          </div>
          <div class="row" style="flex-wrap:wrap;gap:6px">
            ${activeMode !== "anchor" ? `<button class="btn small tonal" id="qq-set-active-mode">✅ 设为当前引擎</button>` : `<span class="badge green">当前生效</span>`}
            <button class="btn small" id="anchor-detect-btn">🔍 检测</button>
            <button class="btn small tonal" id="anchor-connect-btn">🔌 接入引擎</button>
            <button class="btn small primary" id="anchor-launch-btn">🚀 启动锚引擎</button>
            <button class="btn small danger" id="anchor-stop-btn">⏹ 停止锚</button>
          </div>
        </div>
        <div class="panel-body">
          ${
            anchor
              ? `<div class="row" style="margin-bottom:8px;flex-wrap:wrap;gap:6px">
                  <span class="badge ${anchor.installed ? "green" : "red"}">${anchor.installed ? `已安装 (${esc(anchor.install_dir)})` : "未安装"}</span>
                  <span class="badge ${anchor.engine_online ? "green" : "amber"}">${anchor.engine_online ? `在线 · ${esc(engSelf.nickname || engSelf.user_id_masked || "就绪")}` : `状态: ${esc(anchor.login_phase || "未启动")}`}</span>
                  ${anchor.engine_online ? `<span class="badge ${(anchor.engine && anchor.engine.clients > 0) ? "green" : "amber"}">WS 客户端: ${esc((anchor.engine && anchor.engine.clients) ?? 0)}</span>` : ""}
                </div>
                <label class="row" style="font-size:12px;gap:6px;margin-bottom:8px"><input type="checkbox" id="anchor-kill-desktop-qq" /> 启动锚时顺便关闭桌面 QQ</label>
                ${issues.length ? `<div class="list-stack" style="max-height:110px;margin-bottom:8px">${issues.map((msg) => `<div class="item-box"><small>${esc(msg)}</small></div>`).join("")}</div>` : ""}
                ${renderQrCard(anchor, `${anchorBase}/qr?mode=anchor`, "Anchor")}`
              : `<small>获取锚 Anchor 状态失败</small>`
          }
        </div>
      </div>
    `;
  };

  root.innerHTML = `
    <div class="row-between" style="margin-bottom:10px;flex-wrap:wrap;gap:8px">
      <div class="ak-seg-bar" role="tablist" aria-label="QQ 协议引擎模式">
        ${ENGINE_MODES.map(
          (m) => `<button type="button" class="ak-seg-btn ${viewMode === m.id ? "active" : ""}" data-qq-engine-tab="${m.id}">
            ${esc(m.label)}${activeMode === m.id ? " ●" : ""}
          </button>`,
        ).join("")}
      </div>
      <div class="row">
        <button class="btn small tonal" id="qq-probe-btn">探测端口</button>
        <button class="btn small" id="qq-reconnect-btn">重连</button>
        <button class="btn small primary" id="qq-save-all">保存设置</button>
      </div>
    </div>

    <div class="alert-box ${topBannerCls} row-between">
      <div><strong>${topBannerTitle}</strong>${!obStatus.online && obStatus.last_error && !needSwitch ? `<div><small>${esc(obStatus.last_error)}</small></div>` : ""}</div>
      ${needSwitch ? `<button class="btn small primary" id="qq-quick-switch-btn">🔌 立即接入 ${esc(engInfo.ws_url)}</button>` : ""}
    </div>

    ${viewMode === "napuketto" ? renderNapukettoCard() : viewMode === "external" ? renderExternalCard() : renderAnchorCard()}

    ${probe ? `<div class="panel panel-body" style="margin-bottom:16px"><strong>本地开放端口探测结果：</strong> <code>${esc((probe.open_local_ports || []).join(", ") || "无")}</code>${Array.isArray(probe.advice) && probe.advice.length ? `<div style="margin-top:6px">${probe.advice.map((a) => `<div><small>• ${esc(a)}</small></div>`).join("")}</div>` : ""}</div>` : ""}

    <div class="grid-2">
      <div class="panel">
        <div class="panel-header"><h2>OneBot v11 参数与白名单</h2>${toggleSwitchHtml("qq-enabled", Boolean(ob.enabled), ob.enabled ? "已开启" : "已关")}</div>
        <div class="panel-body">
          <div class="form-grid">
            <label class="field"><span>WS 模式</span><select id="qq-mode"><option value="forward" ${ob.connection_mode === "forward" ? "selected" : ""}>forward (推荐)</option><option value="reverse" ${ob.connection_mode === "reverse" ? "selected" : ""}>reverse</option></select></label>
            <label class="field"><span>WS 地址</span><input id="qq-ws-url" value="${esc(ob.ws_url || "")}" /></label>
            <label class="field"><span>Access Token (留 *** 不改)</span><input id="qq-token" type="password" value="${esc(ob.access_token || "")}" /></label>
            <label class="field"><span>本机 QQ</span><input id="qq-uid" value="${esc(ob.account_id || "")}" /></label>
            <label class="field"><span>主人 QQ (逗号分隔)</span><input id="qq-owners" value="${esc((ob.owner_ids || []).join(", "))}" /></label>
            <label class="field"><span>已知其它 Bot QQ</span><input id="qq-bots" value="${esc((ob.bot_ids || []).join(", "))}" /></label>
            <label class="field"><span>私聊白名单</span><input id="qq-priv-wl" value="${esc((ob.allowed_private_users || []).join(", "))}" /></label>
            <label class="field"><span>允许群号</span><input id="qq-grp-wl" value="${esc((ob.allowed_groups || []).join(", "))}" /></label>
            <label class="field"><span>陌生人资料模式</span><select id="qq-profile-mode"><option value="confirm" ${ob.profile_lookup_mode === "confirm" ? "selected" : ""}>confirm</option><option value="whitelist" ${ob.profile_lookup_mode === "whitelist" ? "selected" : ""}>whitelist</option><option value="any" ${ob.profile_lookup_mode === "any" ? "selected" : ""}>any</option></select></label>
          </div>
          <div class="setting-row" style="margin-top:8px"><strong>允许群聊互动</strong>${toggleSwitchHtml("qq-group-en", Boolean(ob.group_enabled))}</div>
        </div>
      </div>

      <div class="panel">
        <div class="panel-header"><h2>反风控安全护栏</h2><span class="badge ${(gStat.risk_breaker || {}).tripped ? "red" : "green"}">${(gStat.risk_breaker || {}).tripped ? "熔断中" : "正常"}</span></div>
        <div class="panel-body">
          <div class="setting-row"><strong>全局暂停对外说话</strong>${toggleSwitchHtml("gd-paused", Boolean(g.paused_speaking))}</div>
          <div class="setting-row"><strong>夜间作息静默</strong>${toggleSwitchHtml("gd-quiet-en", Boolean(g.quiet_hours_enabled))}</div>
          <div class="form-grid" style="margin-top:8px">
            <label class="field"><span>静默开始时</span><input id="gd-q-start" type="number" value="${g.quiet_start_hour ?? 0}" /></label>
            <label class="field"><span>静默结束时</span><input id="gd-q-end" type="number" value="${g.quiet_end_hour ?? 8}" /></label>
            <label class="field"><span>全局冷却 (秒)</span><input id="gd-global-cd" type="number" value="${g.global_cooldown_sec ?? 8}" /></label>
            <label class="field"><span>单群冷却 (秒)</span><input id="gd-group-cd" type="number" value="${g.group_cooldown_sec ?? 300}" /></label>
            <label class="field"><span>每小时上限</span><input id="gd-hourly" type="number" value="${g.max_replies_per_hour ?? 24}" /></label>
            <label class="field"><span>熔断时长 (秒)</span><input id="gd-risk-sec" type="number" value="${g.risk_pause_sec ?? 1800}" /></label>
            <label class="field"><span>最短打字 (ms)</span><input id="gd-t-min" type="number" value="${g.typing_delay_min_ms ?? 1600}" /></label>
            <label class="field"><span>最长打字 (ms)</span><input id="gd-t-max" type="number" value="${g.typing_delay_max_ms ?? 3800}" /></label>
          </div>
        </div>
      </div>
    </div>
  `;

  // Helper to collect and save all visible settings cleanly.
  // Only changes active engine_mode when `overrideMode` is explicitly passed;
  // viewing another engine tab and saving general/guard settings preserves `activeMode`.
  const saveAllSettings = async (overrideMode = null) => {
    const next = structuredClone(state.appCfg);
    next.onebot.engine_mode = overrideMode || activeMode;
    next.onebot.enabled = $("qq-enabled").checked;
    next.onebot.connection_mode = $("qq-mode").value;
    next.onebot.ws_url = $("qq-ws-url").value.trim();
    next.onebot.access_token = $("qq-token").value.trim();
    next.onebot.account_id = $("qq-uid").value.trim();
    next.onebot.owner_ids = $("qq-owners").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    next.onebot.bot_ids = $("qq-bots").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    next.onebot.allowed_private_users = $("qq-priv-wl").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    next.onebot.allowed_groups = $("qq-grp-wl").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    next.onebot.profile_lookup_mode = $("qq-profile-mode").value;
    next.onebot.group_enabled = $("qq-group-en").checked;
    if (viewMode === "napuketto" && $("npk-qq-uin")) {
      next.plugins = next.plugins || {};
      next.plugins.napuketto = next.plugins.napuketto || {};
      next.plugins.napuketto.qq_uin = $("npk-qq-uin").value.trim();
      next.plugins.napuketto.http_port = Number($("npk-http-port").value || 3000) || 3000;
      next.plugins.napuketto.ws_port = Number($("npk-ws-port").value || 3001) || 3001;
      next.plugins.napuketto.token = $("npk-token").value.trim();
      next.plugins.napuketto.install_dir = $("npk-install-dir").value.trim();
      next.plugins.napuketto.node_path = $("npk-node-path").value.trim();
      next.plugins.napuketto.qq_path = $("npk-qq-path").value.trim();
      next.plugins.napuketto.native_media_patch = $("npk-native-media-patch") ? Boolean($("npk-native-media-patch").checked) : true;
      next.plugins.napuketto.use_managed_qq = Boolean($("npk-use-managed-qq") && $("npk-use-managed-qq").checked);
      next.plugins.napuketto.auto_start = Boolean($("npk-autostart") && $("npk-autostart").checked);
    }
    next.guard.paused_speaking = $("gd-paused").checked;
    next.guard.quiet_hours_enabled = $("gd-quiet-en").checked;
    const numOr = (id, fb) => {
      const raw = String($(id).value ?? "").trim();
      if (raw === "") return fb;
      const n = Number(raw);
      return Number.isFinite(n) ? n : fb;
    };
    next.guard.quiet_start_hour = numOr("gd-q-start", 0);
    next.guard.quiet_end_hour = numOr("gd-q-end", 0);
    next.guard.global_cooldown_sec = numOr("gd-global-cd", 0);
    next.guard.group_cooldown_sec = numOr("gd-group-cd", 5);
    next.guard.max_replies_per_hour = numOr("gd-hourly", 24);
    next.guard.risk_pause_sec = numOr("gd-risk-sec", 1800);
    next.guard.typing_delay_min_ms = numOr("gd-t-min", 100);
    next.guard.typing_delay_max_ms = numOr("gd-t-max", 500);
    const saved = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
    if (saved && saved.config) state.appCfg = saved.config;
    return saved;
  };

  // Mode switcher tabs
  root.querySelectorAll("[data-qq-engine-tab]").forEach((btn) => {
    btn.onclick = () => {
      const m = btn.dataset.qqEngineTab;
      if (m && m !== state.qqEngineViewMode) {
        state.qqEngineViewMode = m;
        renderQQ(root);
      }
    };
  });

  if ($("qq-set-active-mode")) {
    $("qq-set-active-mode").onclick = async () => {
      try {
        await saveAllSettings(viewMode);
        toast(`已切换 QQ 引擎模式为：${modeDisplayName}`);
        renderQQ(root);
      } catch (e) {
        toast("切换失败: " + (e.message || e), true);
      }
    };
  }

  if ($("qq-qr-refresh")) $("qq-qr-refresh").onclick = () => renderQQ(root);

  if ($("qq-quick-switch-btn")) {
    $("qq-quick-switch-btn").onclick = async () => {
      try {
        await engineApi("/connect", { method: "POST", body: JSON.stringify({ mode: viewMode }) });
        toast(`已接入 ${modeDisplayName}`);
        renderQQ(root);
      } catch (e) {
        toast(e.message || "接入失败", true);
      }
    };
  }

  // Auto-poll QR / login readiness for managed engines
  if (state._anchorQrTimer) {
    clearInterval(state._anchorQrTimer);
    state._anchorQrTimer = null;
  }
  if (isManaged && engInfo && !engInfo.engine_online && engInfo.serve_alive) {
    let lastUrl = engInfo.qr_url || "";
    const pollMode = viewMode;
    const qrImgUrlBase = pollMode === "anchor" ? `${anchorBase}/qr?mode=anchor` : `${engineBase}/qr?mode=napuketto`;
    state._anchorQrTimer = setInterval(async () => {
      if (state.page !== "channels" || state.channelsTab !== "qq" || state.qqEngineViewMode !== pollMode) {
        clearInterval(state._anchorQrTimer);
        state._anchorQrTimer = null;
        return;
      }
      try {
        const latest = pollMode === "anchor" ? await anchorApi("") : await engineApi(`?mode=${pollMode}`);
        if (latest.engine_online) {
          clearInterval(state._anchorQrTimer);
          state._anchorQrTimer = null;
          try {
            await engineApi("/connect", { method: "POST", body: JSON.stringify({ mode: pollMode }) });
            toast(`${modeDisplayName} 已上线并自动接入！`);
          } catch {
            toast(`${modeDisplayName} 已上线，请点「接入引擎」`);
          }
          renderQQ(root);
          return;
        }
        if (latest.qr_available && !$("qq-qr-img")) {
          renderQQ(root);
          return;
        }
        if ($("qq-qr-age") && latest.qr_age_sec != null) $("qq-qr-age").textContent = `(${qrLeftText(latest)} · 自动同步中)`;
        if ($("qq-qr-img") && latest.qr_stale && !latest.qr_available) {
          renderQQ(root);
          return;
        }
        if ($("qq-qr-img") && latest.qr_url && latest.qr_url !== lastUrl) {
          lastUrl = latest.qr_url;
          $("qq-qr-img").src = `${qrImgUrlBase}&ts=${Date.now()}`;
          if ($("qq-qr-link")) $("qq-qr-link").textContent = latest.qr_url;
        }
      } catch {}
    }, 5000);
  }

  // Auto-poll managed QQ artifact download progress while running
  if (state._npkQqUpdateTimer) {
    clearInterval(state._npkQqUpdateTimer);
    state._npkQqUpdateTimer = null;
  }
  if (viewMode === "napuketto" && engInfo && engInfo.qq_update && engInfo.qq_update.running) {
    state._npkQqUpdateTimer = setInterval(async () => {
      if (state.page !== "channels" || state.channelsTab !== "qq" || state.qqEngineViewMode !== "napuketto") {
        clearInterval(state._npkQqUpdateTimer);
        state._npkQqUpdateTimer = null;
        return;
      }
      try {
        const latest = await engineApi("?mode=napuketto");
        const u = (latest && latest.qq_update) || {};
        if ($("npk-qq-upd-stage") && u.stage) $("npk-qq-upd-stage").textContent = u.stage;
        if (!u.running) {
          clearInterval(state._npkQqUpdateTimer);
          state._npkQqUpdateTimer = null;
          if (u.status === "done") {
            toast(`推荐 QQ 构件 ${u.version || ""} 已就绪并开启隔离模式！`);
          } else if (u.status === "error") {
            toast("推荐 QQ 构件下载失败: " + (u.error || ""), true);
          }
          renderQQ(root);
        }
      } catch {}
    }, 3000);
  }

  // Napuketto actions
  if ($("npk-detect-btn")) {
    $("npk-detect-btn").onclick = () => renderQQ(root);
  }
  if ($("npk-qq-update-btn")) {
    $("npk-qq-update-btn").onclick = async () => {
      const rec = (engInfo && engInfo.qq_artifact && engInfo.qq_artifact.recommended_version) || "最新推荐版";
      if (
        !confirm(
          `将从腾讯官方渠道下载并提取推荐 QQ 构件 (${rec}，安装包约 313 MB，仅提取运行所需的 wrapper.node/DLL，不会修改你电脑上已安装的桌面 QQ)，下载完成后自动开启隔离模式。确认继续？`,
        )
      ) {
        return;
      }
      toast("已启动后台下载，请留意本页进度提示（约需 1~3 分钟）...");
      try {
        await engineApi("/qq-update", {
          method: "POST",
          body: JSON.stringify({ enable_after: true, mode: "napuketto" }),
        });
        renderQQ(root);
      } catch (e) {
        toast("启动下载失败: " + (e.message || e), true);
      }
    };
  }
  if ($("npk-doctor-btn")) {
    $("npk-doctor-btn").onclick = async () => {
      toast("正在运行 Napuketto 环境体检（只读，不切换当前引擎）...");
      try {
        state.qqDoctorResult = await engineApi("/doctor?mode=napuketto");
        renderQQ(root);
      } catch (e) {
        toast("体检失败: " + (e.message || e), true);
      }
    };
  }
  if ($("npk-connect-btn")) {
    $("npk-connect-btn").onclick = async () => {
      try {
        await saveAllSettings("napuketto");
        await engineApi("/connect", { method: "POST", body: JSON.stringify({ mode: "napuketto" }) });
        toast("已接入 Napuketto 开源协议端");
        setTimeout(() => renderQQ(root), 600);
      } catch (e) {
        toast(e.message || "接入失败", true);
      }
    };
  }
  if ($("npk-launch-btn")) {
    $("npk-launch-btn").onclick = async () => {
      const stopDesktop = Boolean($("npk-kill-desktop-qq") && $("npk-kill-desktop-qq").checked);
      const qrOnly = Boolean($("npk-qr-only") && $("npk-qr-only").checked);
      if (!confirm(`确认保存设置并启动「Napuketto (MIT)」吗？${stopDesktop ? "（将先关闭桌面 QQ）" : ""}${qrOnly ? "（直接出二维码扫码）" : ""}`)) return;
      toast("正在保存配置并启动 Napuketto...");
      try {
        await saveAllSettings("napuketto");
        const res = await engineApi("/launch", {
          method: "POST",
          body: JSON.stringify({ confirm: true, stop_desktop_qq: stopDesktop, qr_only: qrOnly, mode: "napuketto" }),
        });
        toast(
          res.qr_needed
            ? res.qr_fallback_used
              ? "快速登录未获确认，已自动切换扫码登录，请用填写的 Bot 小号扫码"
              : "Napuketto 已启动，请用填写的 Bot 小号扫码登录"
            : "Napuketto 已上线并接入！",
        );
        setTimeout(() => renderQQ(root), 800);
      } catch (e) {
        toast("启动失败: " + (e.message || e), true);
      }
    };
  }
  if ($("npk-stop-btn")) {
    $("npk-stop-btn").onclick = async () => {
      try {
        const res = await engineApi("/stop", { method: "POST", body: JSON.stringify({ mode: "napuketto" }) });
        if (res && res.ok === false) {
          toast("停止失败: " + (res.error || "进程仍在运行"), true);
        } else {
          toast("已停止 Napuketto 进程");
        }
      } catch (e) {
        toast("停止失败: " + (e.message || e), true);
      }
      setTimeout(() => renderQQ(root), 500);
    };
  }

  // External OneBot actions
  if ($("ext-doctor-btn")) {
    $("ext-doctor-btn").onclick = async () => {
      try {
        state.qqDoctorResult = await engineApi("/doctor?mode=external");
        renderQQ(root);
      } catch (e) {
        toast("体检失败: " + (e.message || e), true);
      }
    };
  }
  if ($("ext-reconnect-btn")) {
    $("ext-reconnect-btn").onclick = async () => {
      await engineApi("/connect", { method: "POST", body: JSON.stringify({ mode: "external" }) });
      toast("已切换外部模式并触发重连");
      setTimeout(() => renderQQ(root), 600);
    };
  }

  // Legacy Anchor actions (preserved for local compatibility)
  if ($("anchor-detect-btn")) {
    $("anchor-detect-btn").onclick = async () => {
      state.anchorInfo = await anchorApi("");
      renderQQ(root);
    };
  }
  if ($("anchor-connect-btn")) {
    $("anchor-connect-btn").onclick = async () => {
      try {
        await anchorApi("/connect", { method: "POST" });
        toast("已接入锚 Anchor");
        setTimeout(() => renderQQ(root), 600);
      } catch (e) {
        toast(e.message || "接入失败", true);
      }
    };
  }
  if ($("anchor-launch-btn")) {
    $("anchor-launch-btn").onclick = async () => {
      const stopDesktop = Boolean($("anchor-kill-desktop-qq") && $("anchor-kill-desktop-qq").checked);
      if (!confirm(`确认启动「锚 Anchor」吗？${stopDesktop ? "（将先关闭桌面 QQ）" : ""}`)) return;
      toast("正在启动锚 Anchor...");
      try {
        const res = await anchorApi("/launch", { method: "POST", body: JSON.stringify({ confirm: true, stop_desktop_qq: stopDesktop }) });
        toast(res.qr_needed ? "锚已启动，请扫描二维码登录" : "锚已上线并接入！");
        setTimeout(() => renderQQ(root), 800);
      } catch (e) {
        toast("启动失败: " + (e.message || e), true);
      }
    };
  }
  if ($("anchor-stop-btn")) {
    $("anchor-stop-btn").onclick = async () => {
      await anchorApi("/stop", { method: "POST" });
      toast("已停止锚进程");
      setTimeout(() => renderQQ(root), 500);
    };
  }

  // Global toolbar actions
  $("qq-probe-btn").onclick = async () => {
    state.probeResult = await api("/api/onebot/probe", { method: "POST" });
    renderQQ(root);
  };
  $("qq-reconnect-btn").onclick = async () => {
    await api("/api/onebot/reconnect", { method: "POST" });
    toast("已触发重连");
    setTimeout(() => renderQQ(root), 600);
  };
  $("qq-save-all").onclick = async () => {
    try {
      await saveAllSettings(null);
      toast("QQ 配置与防风控参数已保存");
      renderQQ(root);
    } catch (e) {
      toast("保存失败: " + (e.message || e), true);
    }
  };
}
