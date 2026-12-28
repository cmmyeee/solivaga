import { esc } from "../md.js";
import { $, api, toast } from "./api.js";

let _desktopInfo = null;

export async function initDesktopShell() {
  try {
    const info = await api("/api/desktop/info");
    if (!info || !info.desktop) return;
    _desktopInfo = info;

    const btn = $("btn-desktop-hub");
    const verEl = $("desktop-ver-label");
    if (verEl) verEl.textContent = `桌面版 v${info.version || "1.0.0"}`;
    if (btn) {
      btn.classList.remove("hidden");
      btn.onclick = () => openDesktopHubModal();
    }

    const quitBtn = $("btn-desktop-quit");
    if (quitBtn) {
      quitBtn.classList.remove("hidden");
      quitBtn.onclick = () => openCloseDialog();
    }

    // Invoked by Tauri when user clicks the OS window × button under close_behavior === "ask"
    window.__sfOpenCloseDialog = () => openCloseDialog();
  } catch {
    // Web-only server or older backend: silently stay hidden.
  }
}

export function openCloseDialog() {
  const dlg = $("modal-dialog");
  const body = $("modal-body");
  if (!dlg || !body) return;

  body.innerHTML = `
    <div class="modal-head">
      <div>
        <h3 style="margin:0">关闭 SoulFlow</h3>
        <small class="muted">选择退回后台托盘挂机，或彻底关闭后端与 QQ 引擎</small>
      </div>
      <button type="button" class="icon-btn" id="dt-close-cancel-x" aria-label="取消">✕</button>
    </div>
    <div class="stack" style="gap:12px;margin-top:14px">
      <div class="card" style="padding:12px;font-size:12.5px;line-height:1.6">
        <div><strong>最小化到托盘</strong>：窗口隐藏到右下角托盘（可能在 <code>^</code> 折叠区），机器人继续 24 小时挂机回复。</div>
        <div style="margin-top:6px"><strong>彻底退出软件</strong>：优雅保存记忆库并停止本地后端与托管 QQ 引擎。</div>
      </div>
      <label class="row" style="gap:8px;font-size:12.5px;cursor:pointer;user-select:none">
        <input type="checkbox" id="dt-close-remember" />
        <span>记住我的选择（下次点右上角 × 直接执行，可在左下角「桌面版」中修改）</span>
      </label>
      <div class="row" style="justify-content:flex-end;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn small" id="dt-close-cancel">取消</button>
        <button type="button" class="btn small" id="dt-close-minimize">最小化到托盘</button>
        <button type="button" class="btn primary small" id="dt-close-quit" style="background:var(--red,#dc2626);border-color:var(--red,#dc2626)">彻底退出软件</button>
      </div>
    </div>
  `;

  if (!dlg.open) dlg.showModal();
  const close = () => {
    if (dlg.open) dlg.close();
  };
  if ($("dt-close-cancel-x")) $("dt-close-cancel-x").onclick = close;
  if ($("dt-close-cancel")) $("dt-close-cancel").onclick = close;
  dlg.onclick = (e) => {
    if (e.target === dlg) close();
  };

  const maybeRemember = async (behavior) => {
    if ($("dt-close-remember")?.checked) {
      try {
        await api("/api/desktop/settings", {
          method: "PUT",
          body: JSON.stringify({ close_behavior: behavior }),
        });
      } catch {}
    }
  };

  if ($("dt-close-minimize")) {
    $("dt-close-minimize").onclick = async () => {
      await maybeRemember("minimize");
      close();
      try {
        await api("/api/desktop/action", {
          method: "POST",
          body: JSON.stringify({ action: "hide_window" }),
        });
      } catch (e) {
        toast(`隐藏窗口失败: ${e.message || e}`);
      }
    };
  }

  if ($("dt-close-quit")) {
    $("dt-close-quit").onclick = async () => {
      const qBtn = $("dt-close-quit");
      if (qBtn) {
        qBtn.disabled = true;
        qBtn.textContent = "正在退出...";
      }
      await maybeRemember("quit");
      toast("正在保存记忆库并关闭 SoulFlow...");
      try {
        await api("/api/desktop/action", {
          method: "POST",
          body: JSON.stringify({ action: "quit_app" }),
        });
      } catch {
        // Sidecar may close before sending response when exiting.
      }
    };
  }
}

export async function openDesktopHubModal() {
  const dlg = $("modal-dialog");
  const body = $("modal-body");
  if (!dlg || !body) return;

  try {
    _desktopInfo = await api("/api/desktop/info");
  } catch (e) {
    toast(`读取桌面版信息失败: ${e.message || e}`);
    return;
  }
  const info = _desktopInfo || {};
  const slots = info.slots || {};
  const prevVer = slots.previous || "";
  const lastErr = String(slots.last_error || "").trim();
  const closeBehavior = String(info.close_behavior || "ask");
  const bridge = Boolean(info.bridge_ready);

  const defaultManifestUrl = String(info.default_update_manifest_url || "https://github.com/cmmyeee/solivaga/releases/latest/download/manifest.json");
  const rawManifestUrl = String(info.update_manifest_url || "").trim();
  const isCustomManifest = Boolean(rawManifestUrl);
  const effectiveManifestUrl = rawManifestUrl || defaultManifestUrl;
  const isGitHubSource = /github\.com|githubusercontent\.com/i.test(effectiveManifestUrl);

  body.innerHTML = `
    <div class="modal-head">
      <div>
        <h3 style="margin:0">SoulFlow 桌面端与热更新</h3>
        <small class="muted">Tauri v2 原生壳 · 代码与数据彻底隔离 · 升级不丢记忆</small>
      </div>
      <button type="button" class="icon-btn" id="dt-modal-close" aria-label="关闭">✕</button>
    </div>
    <div class="stack" style="gap:12px;margin-top:12px">
      ${lastErr ? `<div class="card" style="padding:10px 12px;border-color:var(--red,#e55);font-size:12px"><strong>上次更新已回滚：</strong>${esc(lastErr)}</div>` : ""}
      <div class="card" style="padding:12px;display:grid;gap:6px;font-size:12.5px">
        <div class="row" style="justify-content:space-between">
          <span class="muted">当前版本</span>
          <strong>v${esc(info.version || "1.0.0")} <span class="badge accent">:${esc(info.port || 9300)}</span></strong>
        </div>
        <div class="row" style="justify-content:space-between">
          <span class="muted">可回滚槽位</span>
          <span>${prevVer ? `v${esc(prevVer)}` : "<span class='muted'>暂无（首次安装）</span>"}</span>
        </div>
        <div class="row" style="justify-content:space-between">
          <span class="muted">在线更新源</span>
          <span>${isCustomManifest ? (isGitHubSource ? "自定义 GitHub 源" : "自定义 HTTPS 源") : "GitHub Releases（默认）"}</span>
        </div>
        <div class="row" style="justify-content:space-between;gap:12px">
          <span class="muted" style="flex-shrink:0">用户数据目录</span>
          <code style="font-size:11px;word-break:break-all;text-align:right">${esc(info.data_dir || "")}</code>
        </div>
        <div class="row" style="justify-content:space-between;gap:12px">
          <span class="muted" style="flex-shrink:0">当前代码槽位</span>
          <code style="font-size:11px;word-break:break-all;text-align:right">${esc(info.code_dir || "")}</code>
        </div>
      </div>

      <div class="card" style="padding:12px;display:grid;gap:8px">
        <div style="font-weight:600;font-size:13px">一键升级与维护</div>
        <div id="dt-action-status" class="hidden" style="font-size:12px;padding:8px 10px;border-radius:6px;background:var(--bg-elevated,rgba(127,127,127,0.12));line-height:1.5"></div>
        <div class="row" style="flex-wrap:wrap;gap:8px">
          <button type="button" class="btn primary small" id="dt-btn-local-upd" ${bridge ? "" : "disabled"}>从更新包热更新 (.zip)</button>
          <button type="button" class="btn small" id="dt-btn-remote-upd" ${bridge ? "" : "disabled"}>检查在线更新（GitHub）</button>
          ${prevVer ? `<button type="button" class="btn small" id="dt-btn-rollback" ${bridge ? "" : "disabled"}>回滚到 v${esc(prevVer)}</button>` : ""}
          <button type="button" class="btn small" id="dt-btn-open-data" ${bridge ? "" : "disabled"}>打开数据目录</button>
          <button type="button" class="btn small" id="dt-btn-restart" ${bridge ? "" : "disabled"}>重启后端</button>
          <button type="button" class="btn small" id="dt-btn-quit" ${bridge ? "" : "disabled"} style="color:var(--red,#dc2626);border-color:var(--red,#dc2626)">彻底退出软件</button>
        </div>
        <small class="muted">
          在线更新从 <strong>${isGitHubSource ? "GitHub" : "远程 HTTPS 地址"}</strong> 拉取清单与更新包${isGitHubSource ? "，自动读取 Windows HTTP 系统代理；国内直连可能较慢或失败（暂不支持 SOCKS/PAC 自动代理）" : ""}。若拉取失败，可手动下载更新包后点「从更新包热更新 (.zip)」。每次升级前都会自动备份 <code>brain.sqlite</code> 至 <code>user_data/backups/</code>，新版本启动失败会自动回滚。
        </small>
      </div>

      <div class="card" style="padding:12px;display:grid;gap:8px">
        <div class="row" style="justify-content:space-between;gap:12px">
          <label style="font-weight:600;font-size:13px" for="dt-close-behavior">点窗口右上角 × 时</label>
          <select id="dt-close-behavior" style="min-width:190px">
            <option value="ask" ${closeBehavior === "ask" ? "selected" : ""}>每次询问（推荐）</option>
            <option value="minimize" ${closeBehavior === "minimize" ? "selected" : ""}>最小化到托盘继续挂机</option>
            <option value="quit" ${closeBehavior === "quit" ? "selected" : ""}>直接彻底退出软件</option>
          </select>
        </div>
      </div>

      <div class="card" style="padding:12px;display:grid;gap:8px">
        <label style="font-weight:600;font-size:13px" for="dt-manifest-url">远程更新清单地址（留空使用 GitHub Releases 默认源）</label>
        <div class="row" style="gap:8px">
          <input id="dt-manifest-url" type="url" style="flex:1" placeholder="${esc(defaultManifestUrl)}" value="${esc(rawManifestUrl)}" />
          <button type="button" class="btn small" id="dt-btn-save-url">保存</button>
        </div>
      </div>
    </div>
  `;

  if (!dlg.open) dlg.showModal();
  const close = () => {
    if (dlg.open) dlg.close();
  };
  if ($("dt-modal-close")) $("dt-modal-close").onclick = close;
  dlg.onclick = (e) => {
    if (e.target === dlg) close();
  };

  let _actionBusy = false;
  const setStatus = (msg, isErr = false) => {
    const el = $("dt-action-status");
    if (!el) return;
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.classList.remove("hidden");
    el.style.color = isErr ? "var(--red,#dc2626)" : "";
    el.textContent = msg;
  };
  const setBusyButtons = (busy) => {
    _actionBusy = busy;
    for (const id of ["dt-btn-local-upd", "dt-btn-remote-upd", "dt-btn-rollback", "dt-btn-restart"]) {
      const btn = $(id);
      if (btn) btn.disabled = busy || !bridge;
    }
  };

  const waitForReload = (prevPid) => {
    const startedAt = Date.now();
    const timer = setInterval(async () => {
      if (Date.now() - startedAt > 45000) {
        clearInterval(timer);
        toast("等待新版本重启超时，请查看日志或手动重启桌面端", true);
        return;
      }
      try {
        const resp = await fetch("/api/health", { cache: "no-store" });
        if (resp.ok) {
          const h = await resp.json();
          if (h && h.ok && (!prevPid || h.pid !== prevPid)) {
            clearInterval(timer);
            location.reload();
          }
        }
      } catch {
        // Sidecar is restarting; keep polling.
      }
    }, 1200);
  };

  const runAction = async (action, label) => {
    if (_actionBusy) return;
    setBusyButtons(true);
    const hint = action === "check_remote_update"
      ? `${label}中（正在从 ${isGitHubSource ? "GitHub" : "远程地址"} 拉取，如走代理或网速较慢可能需要数秒至数十秒）...`
      : action === "pick_local_update"
        ? "请在弹出的系统文件窗口中选择热更新包 (.zip)..."
        : `${label}中，请稍候...`;
    setStatus(hint, false);
    toast(`${label}...`);
    try {
      const res = await api("/api/desktop/action", {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      setStatus(res.message || `${label}完成`, false);
      toast(res.message || `${label}完成`);
      if (res.reloading) {
        close();
        waitForReload(info.pid);
      }
    } catch (e) {
      const msg = `${label}失败: ${e.message || e}`;
      setStatus(msg, true);
      toast(msg, true);
    } finally {
      setBusyButtons(false);
    }
  };

  if ($("dt-btn-local-upd")) $("dt-btn-local-upd").onclick = () => runAction("pick_local_update", "选择并应用更新包");
  if ($("dt-btn-remote-upd")) $("dt-btn-remote-upd").onclick = () => runAction("check_remote_update", "检查在线更新");
  if ($("dt-btn-rollback")) $("dt-btn-rollback").onclick = () => runAction("rollback_version", "回滚上一版本");
  if ($("dt-btn-open-data")) $("dt-btn-open-data").onclick = () => runAction("open_data_dir", "打开用户数据目录");
  if ($("dt-btn-restart")) $("dt-btn-restart").onclick = () => runAction("restart_backend", "重启后端服务");
  if ($("dt-btn-quit")) $("dt-btn-quit").onclick = () => openCloseDialog();
  if ($("dt-close-behavior")) {
    $("dt-close-behavior").onchange = async (e) => {
      const val = String(e.target.value || "ask");
      try {
        await api("/api/desktop/settings", {
          method: "PUT",
          body: JSON.stringify({ close_behavior: val }),
        });
        toast("关闭按钮行为已保存");
      } catch (err) {
        toast(`保存失败: ${err.message || err}`);
      }
    };
  }
  if ($("dt-btn-save-url")) {
    $("dt-btn-save-url").onclick = async () => {
      const val = ($("dt-manifest-url")?.value || "").trim();
      try {
        await api("/api/desktop/settings", {
          method: "PUT",
          body: JSON.stringify({ update_manifest_url: val }),
        });
        toast("更新清单地址已保存");
      } catch (e) {
        toast(`保存失败: ${e.message || e}`);
      }
    };
  }
}
