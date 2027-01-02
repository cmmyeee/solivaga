import { esc } from "../../md.js";
import { $, api, closeModal, readFileAsDataUrl, showModal, toast } from "../api.js";
import { openExternalPluginPanel } from "../ext_panel.js?v=172";

// 仅负责：内置能力卡片 + 外部热插拔插件管理。只请求 /api/plugins。
// B 站接入 → channel_bilibili.js；联网/梗库 → ext_network.js；表情包 → ext_memes.js。
export async function renderPlugins(root) {
  const plgRes = await api("/api/plugins");
  const externalPlugins = plgRes.external_plugins || [];
  const builtinPlugins = plgRes.plugins || [];

  root.innerHTML = `
    <div class="page-heading">
      <div>
        <h1>插件</h1>
        <p>内置能力开关与外部热插拔插件；联网、梗库、表情包与 MCP 分别在「插件与能力」的对应 Tab。</p>
      </div>
    </div>
    <div class="grid-3" style="margin-bottom:16px">
      ${builtinPlugins
        .map(
          (p) => `<div class="panel panel-body">
            <div class="row-between">
              <h3>${esc(p.name)}</h3>
              ${p.can_toggle === false ? `<span class="badge green">核心常驻</span>` : `<label class="switch"><input type="checkbox" data-plugin-toggle="${esc(p.id)}" ${p.enabled ? "checked" : ""} /><span class="switch-track"></span></label>`}
            </div>
            <div style="margin:6px 0"><span class="badge ${p.enabled ? "green" : "red"}">${p.enabled ? "已启用" : "已关闭"}</span></div>
            <p style="margin:4px 0 10px"><small>${esc(p.description)}</small></p>
            ${
              p.id === "vision" && p.cache
                ? `<div class="row" style="gap:5px;flex-wrap:wrap;margin:0 0 8px">
                    <span class="badge" title="本地图片缓存数量 / 上限">缓存 ${Number(p.cache.count || 0)}/${Number(p.cache.max_files || 0)}</span>
                    <span class="badge accent" title="按需图片摘要缓存命中率">摘要命中 ${Number(p.cache.summary_hit_rate || 0)}%</span>
                    <span class="badge" title="预处理图片缓存命中率">预处理命中 ${Number(p.cache.prepared_hit_rate || 0)}%</span>
                  </div>`
                : ""
            }
            <div class="row" style="flex-wrap:wrap;gap:5px">${(p.tools || [])
              .map((t) => {
                const ac = Boolean(t.autonomy_core);
                const def = Boolean(t.deferred);
                const suffix = ac ? " ·自主核心" : def ? " ·按需" : "";
                const tip = ac
                  ? `自主核心：自主窗口直发；聊天是否可用取决于通道/信任域限制${def ? "（允许时也可用 tool_discover / tool_invoke 按需调用）" : ""}`
                  : def
                    ? "按需：仅当前场景与信任域允许时，可通过 tool_discover 查参数并由 tool_invoke 执行"
                    : "常规工具：仅在当前场景与信任域允许时直发";
                return `<code title="${esc(tip)}">${esc(t.name)}${suffix}</code>`;
              })
              .join("")}</div>
          </div>`,
        )
        .join("")}
    </div>

    <div class="panel">
      <div class="panel-header">
        <div>
          <h2>🔌 外部热插拔插件 (${esc(plgRes.plugins_dir || "plugins/")})</h2>
          <small>支持自定义工具、HTTP 路由、WebUI 面板、定时任务与平台通道；将 <code>*.py</code> 放入目录（纯 Python 依赖可放 <code>_libs/</code>）后点右侧扫描。ZIP 安装后默认禁用；启用即授权任意 Python 代码以本进程权限运行。</small>
        </div>
        <div class="row" style="gap:6px;flex-wrap:wrap;justify-content:flex-end">
          <input type="file" id="ext-plugin-zip-input" accept=".zip,application/zip" style="display:none" />
          <button class="btn small tonal" id="ext-plugin-zip-btn">📦 导入 ZIP 插件</button>
          <button class="btn small primary" id="ext-plugin-rescan-btn">🔄 扫描/加载新插件</button>
        </div>
      </div>
      <div class="panel-body">
        ${
          externalPlugins.length
            ? `<div class="ch-grid">${externalPlugins
                .map((ep) => {
                  const stCls = ep.status === "loaded" ? "green" : ep.status === "error" ? "red" : "";
                  const stLbl = ep.status === "loaded" ? "已加载" : ep.status === "error" ? "加载报错" : ep.status === "disabled" ? "已禁用" : "未加载";
                  const tools = ep.tools || [];
                  const routes = ep.routes || [];
                  const panels = ep.panels || [];
                  const channels = ep.channels || [];
                  const schedules = ep.schedules || [];
                  return `<div class="ch-card">
                    <div class="ch-card-top">
                      <div class="ch-card-name"><strong>${esc(ep.name)}</strong> <small>v${esc(ep.version || "0.1.0")}</small></div>
                      <label class="switch"><input type="checkbox" data-plugin-toggle="${esc(ep.id)}" ${ep.enabled ? "checked" : ""} /><span class="switch-track"></span></label>
                    </div>
                    <div class="row" style="gap:5px;flex-wrap:wrap">
                      <span class="badge ${stCls}">${stLbl}</span>
                      ${tools.length ? `<span class="badge accent">工具 ${tools.length}</span>` : ""}
                      ${routes.length ? `<span class="badge">路由 ${routes.length}</span>` : ""}
                      ${panels.length ? `<span class="badge gold">面板 ${panels.length}</span>` : ""}
                      ${channels.length ? `<span class="badge green">通道 ${channels.length}</span>` : ""}
                      ${schedules.length ? `<span class="badge">定时 ${schedules.length}</span>` : ""}
                    </div>
                    <small class="ch-card-desc">${esc(ep.description || "")}</small>
                    ${tools.length ? `<div class="row" style="flex-wrap:wrap;gap:4px">${tools.map((t) => `<span class="badge" title="${esc(t.name)}">${esc(t.short_label || t.name)}${t.autonomy_core ? " · 自主" : ""}${t.deferred ? " · 按需" : ""}</span>`).join("")}</div>` : ""}
                    ${ep.last_error ? `<div class="alert-box warn" style="margin:4px 0;padding:6px 8px"><small>${esc(ep.last_error)}</small></div>` : ""}
                    <div class="ch-card-actions">
                      ${panels.length && ep.loaded ? `<button class="btn small primary" data-ext-panel="${esc(ep.id)}">面板</button>` : ""}
                      <button class="btn small tonal" data-ext-reload="${esc(ep.id)}">重载</button>
                      <button class="btn small" data-ext-cfg="${esc(ep.id)}">配置</button>
                      <button class="btn small danger" data-ext-unload="${esc(ep.id)}">停用/移出内存</button>
                    </div>
                  </div>`;
                })
                .join("")}</div>`
            : `<div class="empty-state">暂无外部插件：把 <code>example_hello.py.template</code> 改名为 <code>example_hello.py</code> 或放入自己的 <code>*.py</code> 到 <code>${esc(plgRes.plugins_dir || "user_data/plugins/")}</code>，然后点击右上角「扫描/加载新插件」。</div>`
        }
      </div>
    </div>
  `;

  const rerender = () => renderPlugins(root);

  root.querySelectorAll("[data-plugin-toggle]").forEach((sw) => {
    sw.onchange = async (e) => {
      await api(`/api/plugins/${encodeURIComponent(sw.dataset.pluginToggle)}/toggle`, {
        method: "POST",
        body: JSON.stringify({ enabled: e.target.checked }),
      });
      rerender();
    };
  });
  $("ext-plugin-rescan-btn").onclick = async () => {
    const res = await api("/api/plugins/external/rescan", { method: "POST" });
    toast(`发现 ${(res.external_plugins || []).length} 个外部插件`);
    rerender();
  };
  const zipInput = $("ext-plugin-zip-input");
  if ($("ext-plugin-zip-btn") && zipInput) {
    $("ext-plugin-zip-btn").onclick = () => zipInput.click();
    zipInput.onchange = async () => {
      const file = zipInput.files && zipInput.files[0];
      zipInput.value = "";
      if (!file) return;
      if (file.size > 10 * 1024 * 1024) {
        toast("ZIP 不能超过 10 MiB", true);
        return;
      }
      const dataUrl = await readFileAsDataUrl(file);
      const content = String(dataUrl || "").split(",")[1] || "";
      if (!content) return toast("读取 ZIP 失败", true);
      const warning = "ZIP 中的插件是任意 Python 代码，启用后以 SoulFlow 进程权限运行。安装后保持禁用，请确认来源可信。继续导入？";
      if (!window.confirm(warning)) return;
      const post = async (overwrite) => api("/api/plugins/external/install_zip", {
        method: "POST",
        body: JSON.stringify({ filename: file.name, content_base64: content, overwrite: Boolean(overwrite) }),
      });
      try {
        const res = await post(false);
        toast(`已安装 ${res.plugin_id}（默认禁用）`);
      } catch (e) {
        const msg = String(e.message || e || "");
        if (msg.includes("409") || msg.includes("已存在") || msg.includes("overwrite")) {
          if (window.confirm("同名插件已存在。覆盖会先停用旧插件并替换文件，是否继续？")) {
            try {
              const res = await post(true);
              toast(`已覆盖安装 ${res.plugin_id}（默认禁用）`);
            } catch (err) {
              toast(`导入失败: ${err.message || err}`, true);
            }
          }
        } else {
          toast(`导入失败: ${msg}`, true);
        }
      }
      rerender();
    };
  }
  root.querySelectorAll("[data-ext-reload]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/plugins/external/${encodeURIComponent(b.dataset.extReload)}/reload`, { method: "POST" });
      toast("外部插件已重载");
      rerender();
    };
  });
  root.querySelectorAll("[data-ext-unload]").forEach((b) => {
    b.onclick = async () => {
      await api(`/api/plugins/external/${encodeURIComponent(b.dataset.extUnload)}/unload`, { method: "POST" });
      toast("已停用并从内存卸载（插件文件保留）");
      rerender();
    };
  });
  root.querySelectorAll("[data-ext-cfg]").forEach((b) => {
    b.onclick = async () => {
      const pid = b.dataset.extCfg;
      const res = await api(`/api/plugins/external/${encodeURIComponent(pid)}/config`);
      showModal(`<div class="modal-head"><h2 style="margin:0">${esc(pid)} 配置</h2><button class="btn small" id="ec-close">关闭</button></div>
        <div class="panel-body"><textarea id="ec-json" class="code" rows="10" style="width:100%">${esc(JSON.stringify(res.config || {}, null, 2))}</textarea>
        <div class="row" style="justify-content:flex-end;margin-top:8px"><button class="btn primary" id="ec-save">保存</button></div></div>`);
      $("ec-close").onclick = closeModal;
      $("ec-save").onclick = async () => {
        try {
          await api(`/api/plugins/external/${encodeURIComponent(pid)}/config`, { method: "PUT", body: JSON.stringify({ config: JSON.parse($("ec-json").value || "{}") }) });
          closeModal();
          toast("插件配置已保存");
        } catch (e) {
          toast(`JSON 无效: ${e.message}`, true);
        }
      };
    };
  });
  root.querySelectorAll("[data-ext-panel]").forEach((b) => {
    b.onclick = () => {
      const ep = externalPlugins.find((x) => x.id === b.dataset.extPanel);
      openExternalPluginPanel(ep);
    };
  });
}
