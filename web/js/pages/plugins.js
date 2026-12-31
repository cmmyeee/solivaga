import { esc, renderInlineMarkdown } from "../../md.js";
import { $, api, closeModal, openImageLightbox, readFileAsDataUrl, showModal, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

export async function renderPlugins(root) {
  const [plgRes, svData, appCfg, biliStatusRes, memeRes, mwStateRes] = await Promise.all([
    api("/api/plugins"),
    api("/api/plugins/stream_vision"),
    api("/api/config/app"),
    api("/api/plugins/bilibili/status"),
    api("/api/memes"),
    api("/api/plugins/memewiki/state").catch(() => ({ ok: false, total: 0 })),
  ]);
  state.appCfg = appCfg;
  const info = svData.info || {};
  const svCfg = svData.config || {};
  const surfCfg = (appCfg.plugins || {}).surf || {};
  const biliCfg = (appCfg.plugins || {}).bilibili || {};
  const memeCfg = (appCfg.plugins || {}).memes || {};
  const memeStatus = memeRes.status || {};
  const memeItems = memeRes.items || [];
  const mwCfg = (appCfg.plugins || {}).memewiki || {};
  const biliAcc = biliStatusRes.status || {};
  const surfPlugin = (plgRes.plugins || []).find((p) => p.id === "surf") || {};
  const imageSearchReady = Boolean(surfPlugin.image_search_ready);

  root.innerHTML = `<div id="plugins-body"></div>`;

  const body = $("plugins-body");

  if (state.pluginsTab === "overview") {
    body.innerHTML = `
      <div class="grid-3" style="margin-bottom:16px">
        ${(plgRes.plugins || [])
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
            <small>支持自定义工具、HTTP 路由、WebUI 面板、定时任务与平台通道；将 <code>*.py</code> 放入目录（纯 Python 依赖可放 <code>_libs/</code>）后点右侧扫描，详见目录内 <code>README_PLUGINS.md</code>。ZIP 安装后默认禁用；启用即授权任意 Python 代码以本进程权限运行。</small>
          </div>
          <div class="row" style="gap:6px;flex-wrap:wrap;justify-content:flex-end">
            <input type="file" id="ext-plugin-zip-input" accept=".zip,application/zip" style="display:none" />
            <button class="btn small tonal" id="ext-plugin-zip-btn">📦 导入 ZIP 插件</button>
            <button class="btn small primary" id="ext-plugin-rescan-btn">🔄 扫描/加载新插件</button>
          </div>
        </div>
        <div class="panel-body">
          ${
            (plgRes.external_plugins || []).length
              ? `<div class="grid-3">${plgRes.external_plugins
                  .map((ep) => {
                    const stCls = ep.status === "loaded" ? "green" : ep.status === "error" ? "red" : "";
                    const stLbl = ep.status === "loaded" ? "已加载" : ep.status === "error" ? "加载报错" : ep.status === "disabled" ? "已禁用" : "未加载";
                    const tools = ep.tools || [];
                    const routes = ep.routes || [];
                    const panels = ep.panels || [];
                    const channels = ep.channels || [];
                    const schedules = ep.schedules || [];
                    return `<div class="model-card">
                      <div class="row-between">
                        <div><strong>${esc(ep.name)}</strong> <small>v${esc(ep.version || "0.1.0")}</small></div>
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
                      <small>${esc(ep.description || "")}</small>
                      ${tools.length ? `<div class="row" style="flex-wrap:wrap;gap:4px">${tools.map((t) => `<span class="badge" title="${esc(t.name)}">${esc(t.short_label || t.name)}${t.autonomy_core ? " · 自主" : ""}${t.deferred ? " · 按需" : ""}</span>`).join("")}</div>` : ""}
                      ${ep.last_error ? `<div class="alert-box warn" style="margin:4px 0;padding:6px 8px"><small>${esc(ep.last_error)}</small></div>` : ""}
                      <div class="row" style="flex-wrap:wrap;gap:6px">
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

    body.querySelectorAll("[data-plugin-toggle]").forEach((sw) => {
      sw.onchange = async (e) => {
        await api(`/api/plugins/${encodeURIComponent(sw.dataset.pluginToggle)}/toggle`, { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
        renderPlugins(root);
      };
    });
    $("ext-plugin-rescan-btn").onclick = async () => {
      const res = await api("/api/plugins/external/rescan", { method: "POST" });
      toast(`发现 ${(res.external_plugins || []).length} 个外部插件`);
      renderPlugins(root);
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
        renderPlugins(root);
      };
    }
    body.querySelectorAll("[data-ext-reload]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/plugins/external/${encodeURIComponent(b.dataset.extReload)}/reload`, { method: "POST" });
        toast("外部插件已重载");
        renderPlugins(root);
      };
    });
    body.querySelectorAll("[data-ext-unload]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/plugins/external/${encodeURIComponent(b.dataset.extUnload)}/unload`, { method: "POST" });
        toast("已停用并从内存卸载（插件文件保留）");
        renderPlugins(root);
      };
    });
    body.querySelectorAll("[data-ext-cfg]").forEach((b) => {
      b.onclick = async () => {
        const pid = b.dataset.extCfg;
        const res = await api(`/api/plugins/external/${encodeURIComponent(pid)}/config`);
        showModal(`<div class="panel-header"><h2>${esc(pid)} 配置</h2><button class="btn small" id="ec-close">关闭</button></div>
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

    body.querySelectorAll("[data-ext-panel]").forEach((b) => {
      b.onclick = () => {
        const pid = b.dataset.extPanel;
        const ep = (plgRes.external_plugins || []).find((x) => x.id === pid);
        if (!ep || !(ep.panels || []).length) return;
        const panels = ep.panels || [];
        const routes = ep.routes || [];

        const renderField = (panelIdx, f) => {
          const fid = `epf-${panelIdx}-${f.key}`;
          if (f.type === "checkbox") {
            return `<label class="row" style="gap:8px;font-size:12.5px"><input id="${esc(fid)}" type="checkbox" ${f.default ? "checked" : ""} /><span>${esc(f.label)}</span></label>`;
          }
          if (f.type === "textarea") {
            return `<label class="field"><span>${esc(f.label)}</span><textarea id="${esc(fid)}" rows="3" placeholder="${esc(f.placeholder || "")}">${esc(String(f.default ?? ""))}</textarea></label>`;
          }
          if (f.type === "select") {
            return `<label class="field"><span>${esc(f.label)}</span><select id="${esc(fid)}">${(f.options || [])
              .map((o) => `<option value="${esc(o.value)}" ${String(f.default ?? "") === String(o.value) ? "selected" : ""}>${esc(o.label)}</option>`)
              .join("")}</select></label>`;
          }
          return `<label class="field"><span>${esc(f.label)}</span><input id="${esc(fid)}" type="${f.type === "number" ? "number" : "text"}" value="${esc(String(f.default ?? ""))}" placeholder="${esc(f.placeholder || "")}" /></label>`;
        };

        showModal(`
          <div class="modal-head">
            <div>
              <h3 style="margin:0">${esc(ep.name)} · 插件扩展面板</h3>
              <small class="muted">作用域 API：<code>/api/plugins/external/${esc(pid)}/ext/...</code>（受控制台令牌保护）</small>
            </div>
            <button type="button" class="icon-btn" id="ep-panel-close" aria-label="关闭">✕</button>
          </div>
          <div class="stack" style="gap:12px;margin-top:12px">
            ${panels
              .map(
                (p, idx) => `<div class="panel" style="margin-bottom:0">
                  <div class="panel-header">
                    <div><h3>${esc(p.title)}</h3>${p.description ? `<small>${esc(p.description)}</small>` : ""}</div>
                    ${p.summary_route ? `<button type="button" class="btn xs" data-ep-summary="${idx}">刷新状态</button>` : ""}
                  </div>
                  <div class="panel-body stack" style="gap:10px">
                    ${p.summary_route ? `<pre id="ep-sum-${idx}" class="code" style="margin:0;padding:8px 10px;max-height:140px;overflow:auto;white-space:pre-wrap">加载中...</pre>` : ""}
                    ${(p.fields || []).length ? `<div class="form-grid">${p.fields.map((f) => renderField(idx, f)).join("")}</div>` : ""}
                    ${
                      p.action_route
                        ? `<div class="row-between">
                            <small class="muted"><code>${esc(p.action_method || "POST")} /${esc(p.action_route)}</code></small>
                            <button type="button" class="btn small primary" data-ep-act="${idx}">${esc(p.action_label || "执行")}</button>
                          </div>
                          <pre id="ep-out-${idx}" class="code hidden" style="margin:0;padding:8px 10px;max-height:200px;overflow:auto;white-space:pre-wrap"></pre>`
                        : ""
                    }
                  </div>
                </div>`,
              )
              .join("")}
            ${
              routes.length
                ? `<div class="card" style="padding:10px 12px;font-size:12px">
                    <strong>已注册路由 (${routes.length})：</strong>
                    <div class="row" style="flex-wrap:wrap;gap:6px;margin-top:6px">${routes.map((r) => `<code>${esc(r.method)} ${esc(r.url)}</code>`).join("")}</div>
                  </div>`
                : ""
            }
          </div>
        `);

        if ($("ep-panel-close")) $("ep-panel-close").onclick = closeModal;

        const fmtResp = (data) => (typeof data === "string" ? data : JSON.stringify(data, null, 2));
        const loadSummary = async (idx) => {
          const p = panels[idx];
          const box = $(`ep-sum-${idx}`);
          if (!p || !p.summary_route || !box) return;
          box.textContent = "加载中...";
          try {
            const res = await api(`/api/plugins/external/${encodeURIComponent(pid)}/ext/${p.summary_route}`);
            box.textContent = fmtResp(res);
          } catch (e) {
            box.textContent = `读取失败: ${e.message || e}`;
          }
        };

        panels.forEach((p, idx) => {
          if (p.summary_route) loadSummary(idx);
        });
        document.querySelectorAll("[data-ep-summary]").forEach((btn) => {
          btn.onclick = () => loadSummary(Number(btn.dataset.epSummary));
        });
        document.querySelectorAll("[data-ep-act]").forEach((btn) => {
          btn.onclick = async () => {
            const idx = Number(btn.dataset.epAct);
            const p = panels[idx];
            if (!p || !p.action_route) return;
            const payload = {};
            for (const f of p.fields || []) {
              const el = $(`epf-${idx}-${f.key}`);
              if (!el) continue;
              if (f.type === "checkbox") payload[f.key] = Boolean(el.checked);
              else if (f.type === "number") payload[f.key] = el.value === "" ? null : Number(el.value);
              else payload[f.key] = el.value;
            }
            const outBox = $(`ep-out-${idx}`);
            const method = String(p.action_method || "POST").toUpperCase();
            let url = `/api/plugins/external/${encodeURIComponent(pid)}/ext/${p.action_route}`;
            const opts = { method };
            if (method === "GET") {
              const qs = new URLSearchParams();
              Object.entries(payload).forEach(([k, v]) => {
                if (v !== null && v !== undefined && v !== "") qs.set(k, String(v));
              });
              const qStr = qs.toString();
              if (qStr) url += `?${qStr}`;
            } else {
              opts.body = JSON.stringify(payload);
            }
            try {
              const res = await api(url, opts);
              if (outBox) {
                outBox.classList.remove("hidden");
                outBox.textContent = fmtResp(res);
              }
              if (p.summary_route) loadSummary(idx);
              toast("执行成功");
            } catch (e) {
              if (outBox) {
                outBox.classList.remove("hidden");
                outBox.textContent = `错误: ${e.message || e}`;
              }
              toast(`执行失败: ${e.message || e}`, true);
            }
          };
        });
      };
    });
  } else if (state.pluginsTab === "media") {
    const memeKw = (state.memeFilter || "").trim().toLowerCase();
    const shownMemes = (memeKw ? memeItems.filter((m) => `${m.description || ""} ${(m.tags || []).join(" ")} ${m.meme_id}`.toLowerCase().includes(memeKw)) : memeItems).slice(0, 40);

    body.innerHTML = `
      <section class="panel">
        <div class="panel-header">
          <div><h2>🎭 表情包图库 (${memeStatus.total || 0}张)</h2><small>内置 ${(memeStatus.counts || {}).builtin || 0} · 偷 QQ ${(memeStatus.counts || {}).stolen_qq || 0} · 手动上传 ${(memeStatus.counts || {}).uploaded || 0}</small></div>
          <div class="row">
            <input id="meme-filter" placeholder="搜标签/描述..." style="width:150px;padding:5px 9px;font-size:12px" value="${esc(state.memeFilter)}" />
            ${toggleSwitchHtml("meme-en", Boolean(memeCfg.enabled !== false), "启用表情库")}
          </div>
        </div>
        <div class="panel-body">
          <div class="row-between" style="margin-bottom:10px">
            ${toggleSwitchHtml("meme-steal", Boolean(memeCfg.auto_steal !== false), "自动偷群友表情")}
            <div class="row">
              <small>随机盲附概率</small>
              <input id="meme-prob" type="number" step="0.05" min="0" max="1" style="width:74px" value="${memeCfg.send_probability ?? 0}" />
              <button class="btn small primary" id="meme-save-btn">保存策略</button>
            </div>
          </div>
          <div class="row" style="margin-bottom:12px">
            <input id="meme-upload-tags" style="flex:1" placeholder="标签（逗号分隔，如：无语,吃瓜）" />
            <input id="meme-upload-file" type="file" accept="image/*" multiple style="flex:1;padding:5px" />
            <button class="btn small primary" id="meme-upload-btn">上传表情</button>
          </div>
          <div class="meme-grid" id="meme-grid-box" style="max-height:360px">
            ${
              shownMemes.length
                ? shownMemes
                    .map(
                      (m) => `<div class="meme-card">
                        <img src="${esc(m.media_url)}" data-meme-zoom="${esc(m.media_url)}" data-meme-cap="${esc(m.description || m.meme_id)}" alt="${esc(m.description)}" />
                        <small title="${esc(m.description || "")}">${esc((m.tags || []).slice(0, 2).join("/") || m.meme_id)}</small>
                        <div class="row"><button class="btn xs" data-meme-send="${esc(m.meme_id)}">发图</button><button class="btn xs danger" data-meme-del="${esc(m.meme_id)}">删</button></div>
                      </div>`,
                    )
                    .join("")
                : `<div class="empty-state" style="grid-column:1/-1">暂无匹配表情包</div>`
            }
          </div>
        </div>
      </section>
    `;

    const bindMemeGridHandlers = () => {
      body.querySelectorAll("[data-meme-zoom]").forEach((img) => {
        img.onclick = () => openImageLightbox(img.dataset.memeZoom, img.dataset.memeCap || "", "表情包预览");
      });
      body.querySelectorAll("[data-meme-send]").forEach((b) => {
        b.onclick = async () => {
          await api(`/api/memes/${b.dataset.memeSend}/send`, { method: "POST", body: JSON.stringify({ stream_id: state.activeStreamId || "web:main" }) });
          toast(`已发送到 ${state.activeStreamId || "web:main"}`);
        };
      });
      body.querySelectorAll("[data-meme-del]").forEach((b) => {
        b.onclick = async () => {
          await api(`/api/memes/${b.dataset.memeDel}`, { method: "DELETE" });
          renderPlugins(root);
        };
      });
    };
    $("meme-filter").oninput = (e) => {
      state.memeFilter = e.target.value;
      const kw = (state.memeFilter || "").trim().toLowerCase();
      const filtered = (kw
        ? memeItems.filter((m) => `${(m.tags || []).join(" ")} ${m.description || ""} ${m.meme_id || ""}`.toLowerCase().includes(kw))
        : memeItems).slice(0, 40);
      const box = $("meme-grid-box");
      if (box) {
        box.innerHTML = filtered.length
          ? filtered
              .map(
                (m) => `<div class="meme-card">
                  <img src="${esc(m.media_url)}" data-meme-zoom="${esc(m.media_url)}" data-meme-cap="${esc(m.description || m.meme_id)}" alt="${esc(m.description)}" />
                  <small title="${esc(m.description || "")}">${esc((m.tags || []).slice(0, 2).join("/") || m.meme_id)}</small>
                  <div class="row"><button class="btn xs" data-meme-send="${esc(m.meme_id)}">发图</button><button class="btn xs danger" data-meme-del="${esc(m.meme_id)}">删</button></div>
                </div>`,
              )
              .join("")
          : `<div class="empty-state" style="grid-column:1/-1">暂无匹配表情包</div>`;
        bindMemeGridHandlers();
      }
    };
    $("meme-en").onchange = async (e) => {
      await api("/api/plugins/memes/toggle", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
      renderPlugins(root);
    };
    $("meme-save-btn").onclick = async () => {
      const next = structuredClone(state.appCfg);
      next.plugins.memes = { ...(next.plugins.memes || {}), enabled: $("meme-en").checked, auto_steal: $("meme-steal").checked, send_probability: Number($("meme-prob").value) || 0 };
      await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      toast("已保存表情包设置");
    };
    $("meme-upload-btn").onclick = async () => {
      const files = $("meme-upload-file").files;
      if (!files || !files.length) return toast("请先选择图片文件", true);
      for (const file of files) {
        const b64 = await readFileAsDataUrl(file);
        await api("/api/memes/upload", { method: "POST", body: JSON.stringify({ content_base64: b64, tags: $("meme-upload-tags").value.trim(), description: file.name }) });
      }
      toast(`已上传 ${files.length} 张表情包`);
      renderPlugins(root);
    };
    bindMemeGridHandlers();
  } else if (state.pluginsTab === "network") {
    const mwRepo = String(mwStateRes.official_repo || "thawline/dsh-memewiki");
    const mwUrl = /^https:\/\//.test(String(mwStateRes.official_url || "")) ? String(mwStateRes.official_url) : "";
    const mwBuilt = String(mwStateRes.built_at || "").trim();
    const mwSourceHtml = mwUrl
      ? `<a href="${esc(mwUrl)}" target="_blank" rel="noopener noreferrer">${esc(mwRepo)}</a>`
      : esc(mwRepo);
    body.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>📺 B 站登录 &amp; 联网搜索代理</h2><small>${biliAcc.logged_in ? `已登录: ${esc(biliAcc.uname || "")}` : "当前匿名模式"} · 工具与互动通道共享同一账号（切人格不切号）</small></div>
            ${toggleSwitchHtml("bili-en", Boolean(biliCfg.enabled), biliCfg.enabled ? "B站已开" : "已关")}
          </div>
          <div class="panel-body">
            <div class="row" style="margin-bottom:10px">
              <button class="btn primary small" id="bili-qr-start-btn">📱 扫码登录</button>
              <button class="btn small" id="bili-cookie-btn">🔑 导入 Cookie</button>
              ${biliAcc.logged_in ? `<button class="btn small danger" id="bili-logout-btn">退出登录</button>` : ""}
            </div>
            ${
              state.biliQrImg || state.biliQrSvg
                ? `<div style="border:1px solid var(--line);border-radius:10px;padding:12px;text-align:center;margin-bottom:10px;background:#fff;color:#111">
                    ${state.biliQrImg ? `<img src="${esc(state.biliQrImg)}" style="width:185px;height:185px" />` : `<img src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(state.biliQrSvg)}" style="width:185px;height:185px" alt="Bilibili QR" />`}
                    <div id="bili-qr-msg" style="margin-top:6px"><small>${esc(state.biliQrMsg)}</small></div>
                    <button class="btn small" id="bili-qr-cancel-btn" style="margin-top:6px">取消</button>
                  </div>`
                : ""
            }
            <div id="bili-cookie-box" class="hidden" style="margin-bottom:10px">
              <div class="row"><input id="bili-cookie-input" type="password" style="flex:1" placeholder="SESSDATA=...; bili_jct=..." /><button class="btn small primary" id="bili-cookie-submit">导入</button></div>
            </div>
            <div class="setting-row">
              <div><strong>联网搜索与正文阅读 (Surf)</strong></div>
              <div class="row">${toggleSwitchHtml("surf-en", Boolean(surfCfg.enabled))} ${toggleSwitchHtml("surf-read-en", Boolean(surfCfg.allow_web_read), "读正文")}</div>
            </div>
            <div class="setting-row">
              <div><strong>DeepSeek 原生服务端联网</strong><div><small>开启后在 DeepSeek 主脑自动使用 <code>deepseek_web_search / deepseek_read_url</code> 替代本地抓取</small></div></div>
              ${toggleSwitchHtml("surf-ds-native", Boolean(surfCfg.use_deepseek_native_search))}
            </div>
            <div class="setting-row">
              <div><strong>DeepSeek 官方搜图 (search_image)</strong><div><small>支持本地聊图以图搜图 / 局部框选 / 以文搜图，自动复用 DeepSeek Key</small></div></div>
              <span class="badge ${imageSearchReady ? "green" : "amber"}">${imageSearchReady ? "已就绪" : !surfCfg.enabled ? "Surf 未启用" : "需 DeepSeek Key"}</span>
            </div>
            <div class="form-grid" style="margin-top:10px">
              <label class="field"><span>搜索引擎</span><select id="surf-engine">
                <option value="deepseek" ${surfCfg.search_engine === "deepseek" ? "selected" : ""}>DeepSeek 搜索 API (推荐)</option>
                <option value="bing" ${!surfCfg.search_engine || surfCfg.search_engine === "bing" ? "selected" : ""}>Bing 免Key</option>
                <option value="brave" ${surfCfg.search_engine === "brave" ? "selected" : ""}>Brave API</option>
                <option value="sogou" ${surfCfg.search_engine === "sogou" ? "selected" : ""}>搜狗搜索</option>
                <option value="so360" ${surfCfg.search_engine === "so360" ? "selected" : ""}>360搜索</option>
              </select></label>
              <label class="field"><span>DeepSeek Key (*** 不改)</span><input id="surf-ds-key" type="password" value="${esc(surfCfg.deepseek_api_key || "")}" placeholder="可选" /></label>
              <label class="field"><span>Brave Key (*** 不改)</span><input id="surf-brave-key" type="password" value="${esc(surfCfg.brave_api_key || "")}" /></label>
              <label class="field"><span>公共代理 (如 http://127.0.0.1:7890)</span><input id="surf-proxy" value="${esc(biliCfg.proxy_url || surfCfg.proxy_url || "")}" /></label>
            </div>
            <label class="field" style="margin-top:10px"><span>常逛书签（每行一个 http/https 链接；只作自主浏览线索）</span>
              <textarea id="surf-favorite-sites" rows="3" placeholder="https://example.org/">${esc((Array.isArray(surfCfg.favorite_sites) ? surfCfg.favorite_sites : []).join("\n"))}</textarea>
            </label>
            <button class="btn small primary" id="surf-save-btn" style="margin-top:12px">💾 保存联网与代理设置</button>
          </div>
        </div>

        <div class="panel">
          <div class="panel-header">
            <div><h2>📖 梗百科 (${mwStateRes.total || 0}条)</h2><small>群聊问梗自动预取解释 · 官方库 ${mwSourceHtml}${mwBuilt ? ` · 构建 ${esc(mwBuilt)}` : ""}</small></div>
            ${toggleSwitchHtml("mw-en", Boolean(mwCfg.enabled ?? true))}
          </div>
          <div class="panel-body">
            <div class="row" style="margin-bottom:10px">
              ${toggleSwitchHtml("mw-auto", Boolean(mwCfg.auto_prefetch ?? true), "问梗自动注入")}
              ${toggleSwitchHtml("mw-troll-on", Boolean(mwCfg.troll_override), "调串子度")}
              <input id="mw-troll-lvl" type="number" min="0" max="100" style="width:72px" value="${Number(mwCfg.troll_level ?? 50)}" />
              <button class="btn small primary" id="mw-save-cfg">保存</button>
              <button class="btn small tonal" id="mw-update-btn" title="从官方仓库 ${esc(mwRepo)} 拉取最新词库（保留本地独有词，自动备份旧库）">⬇️ 拉取官方更新</button>
            </div>
            <div class="row" style="margin-bottom:10px">
              <input id="mw-search-q" style="flex:1" placeholder="搜梗，如 薯条..." />
              <button class="btn small tonal" id="mw-search-btn">查梗</button>
            </div>
            <div id="mw-results" class="list-stack" style="max-height:260px"><div class="empty-state">输入关键词检索梗百科。</div></div>
          </div>
        </div>
      </div>
    `;

    $("bili-en").onchange = async (e) => {
      await api("/api/plugins/bilibili/toggle", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
      renderPlugins(root);
    };
    $("surf-en").onchange = async (e) => {
      await api("/api/plugins/surf/toggle", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
      renderPlugins(root);
    };
    $("surf-save-btn").onclick = async () => {
      const next = structuredClone(state.appCfg);
      next.plugins.surf.enabled = $("surf-en").checked;
      next.plugins.surf.allow_web_read = $("surf-read-en").checked;
      next.plugins.surf.use_deepseek_native_search = Boolean($("surf-ds-native") && $("surf-ds-native").checked);
      next.plugins.surf.search_engine = $("surf-engine").value;
      next.plugins.surf.deepseek_api_key = $("surf-ds-key").value.trim();
      next.plugins.surf.brave_api_key = $("surf-brave-key").value.trim();
      next.plugins.surf.proxy_url = $("surf-proxy").value.trim();
      next.plugins.surf.favorite_sites = $("surf-favorite-sites").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
      next.plugins.bilibili.enabled = $("bili-en").checked;
      next.plugins.bilibili.proxy_url = $("surf-proxy").value.trim();
      const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
      if (res?.config) state.appCfg = res.config;
      toast("联网与代理设置已保存");
      renderPlugins(root);
    };
    if ($("bili-logout-btn")) {
      $("bili-logout-btn").onclick = async () => {
        await api("/api/plugins/bilibili/logout", { method: "POST" });
        renderPlugins(root);
      };
    }
    $("bili-cookie-btn").onclick = () => $("bili-cookie-box").classList.toggle("hidden");
    $("bili-cookie-submit").onclick = async () => {
      await api("/api/plugins/bilibili/login/import", { method: "POST", body: JSON.stringify({ cookie: $("bili-cookie-input").value.trim() }) });
      toast("Cookie 已导入");
      renderPlugins(root);
    };
    $("bili-qr-start-btn").onclick = async () => {
      const res = await api("/api/plugins/bilibili/login/start", { method: "POST" });
      state.biliQrKey = res.qrcode_key;
      state.biliQrImg = res.image_data_url || "";
      state.biliQrSvg = res.svg || "";
      state.biliQrMsg = "请手机 B 站扫码";
      if (state._biliPollTimer) clearInterval(state._biliPollTimer);
      renderPlugins(root);
      let _biliPollCount = 0;
      state._biliPollTimer = setInterval(async () => {
        if (!state.biliQrKey || state.page !== "channels" || state.channelsTab !== "network") {
          clearInterval(state._biliPollTimer);
          state._biliPollTimer = null;
          return;
        }
        _biliPollCount += 1;
        if (_biliPollCount > 90) {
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
            renderPlugins(root);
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
        state.biliQrKey = "";
        state.biliQrImg = "";
        state.biliQrSvg = "";
        renderPlugins(root);
      };
    }
    $("mw-en").onchange = async (e) => {
      await api("/api/plugins/memewiki/config", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
      renderPlugins(root);
    };
    $("mw-save-cfg").onclick = async () => {
      await api("/api/plugins/memewiki/config", {
        method: "POST",
        body: JSON.stringify({
          enabled: $("mw-en").checked,
          auto_prefetch: $("mw-auto").checked,
          troll_override: $("mw-troll-on").checked,
          troll_level: Number($("mw-troll-lvl").value) || 50,
        }),
      });
      toast("已保存梗百科设置");
    };
    $("mw-update-btn").onclick = async () => {
      const btn = $("mw-update-btn");
      if (btn.disabled) return;
      if (!window.confirm(`将从官方仓库 ${mwRepo} 拉取最新词库；官方词会更新，本地独有词保留，旧词库会自动备份。继续？`)) return;
      btn.disabled = true;
      btn.textContent = "更新中…";
      try {
        const res = await api("/api/plugins/memewiki/update", { method: "POST" });
        if (res?.ok === false) throw new Error(res.error || "更新失败");
        toast(`梗百科已更新：新增 ${Number(res.added) || 0}，更新 ${Number(res.updated) || 0}，本地保留 ${Number(res.local_only) || 0}，共 ${Number(res.total) || 0} 条`);
        renderPlugins(root);
      } catch (err) {
        toast(`梗百科更新失败：${err.message || err}`);
        btn.disabled = false;
        btn.textContent = "⬇️ 拉取官方更新";
      }
    };
    $("mw-search-btn").onclick = async () => {
      const res = await api(`/api/plugins/memewiki/entries?q=${encodeURIComponent($("mw-search-q").value.trim())}&limit=12`);
      $("mw-results").innerHTML =
        (res.items || [])
          .map((it) => `<div class="item-box"><div><strong>${esc(it.title)}</strong><div class="md-prose" style="font-size:12px">${renderInlineMarkdown((it.usage || it.summary || "").slice(0, 160))}</div></div></div>`)
          .join("") || `<div class="empty-state">无结果</div>`;
    };
  } else {
    body.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-header">
            <div><h2>🖥 StreamVision 桌面视觉</h2><small>用于看电脑屏幕/视频窗口；群聊发图已走主脑同窗直看</small></div>
            ${toggleSwitchHtml("sv-enable-sw", Boolean(svCfg.enabled), svCfg.enabled ? "已开启" : "已关闭")}
          </div>
          <div class="panel-body">
            <div class="row" style="margin-bottom:10px">
              <button class="btn primary small" id="sv-arm-btn">${info.armed ? "⏹ 停止观察" : "▶ 启动观察"}</button>
              <button class="btn small" id="sv-sample-btn">📷 采一帧</button>
              <button class="btn small" id="sv-ocr-btn">🔤 OCR</button>
            </div>
            <div class="svg-stage">${svData.last_svg ? `<img src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(svData.last_svg)}" alt="StreamVision preview" style="max-width:100%;max-height:100%" />` : `<small style="color:#94a3b8">暂无桌面采样</small>`}</div>
            <div class="row" style="margin-top:10px">
              ${toggleSwitchHtml("sv-public-sw", Boolean(svCfg.allow_in_public_groups), "允许公开群读屏")}
              <input id="sv-blacklist" style="flex:1" placeholder="隐私窗口黑名单（逗号分隔）" value="${esc((svCfg.blacklist_window_keywords || []).join(", "))}" />
              <button class="btn small primary" id="sv-save-cfg">保存</button>
            </div>
          </div>
        </div>
      </div>
    `;

    $("sv-enable-sw").onchange = async (e) => {
      await api("/api/plugins/stream_vision/control", { method: "POST", body: JSON.stringify({ action: e.target.checked ? "enable" : "disable" }) });
      renderPlugins(root);
    };
    $("sv-arm-btn").onclick = async () => {
      await api("/api/plugins/stream_vision/control", { method: "POST", body: JSON.stringify({ action: info.armed ? "disarm" : "arm" }) });
      renderPlugins(root);
    };
    $("sv-sample-btn").onclick = async () => {
      await api("/api/plugins/stream_vision/control", { method: "POST", body: JSON.stringify({ action: "sample_once" }) });
      renderPlugins(root);
    };
    $("sv-ocr-btn").onclick = async () => {
      await api("/api/plugins/stream_vision/control", { method: "POST", body: JSON.stringify({ action: "scan_text" }) });
      renderPlugins(root);
    };
    $("sv-save-cfg").onclick = async () => {
      const kw = $("sv-blacklist").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      await api("/api/plugins/stream_vision/control", { method: "POST", body: JSON.stringify({ action: "update_settings", allow_in_public_groups: $("sv-public-sw").checked, blacklist_window_keywords: kw }) });
      toast("视觉隐私已保存");
    };
  }
}
