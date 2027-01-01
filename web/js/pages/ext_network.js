import { esc, renderInlineMarkdown } from "../../md.js";
import { $, api, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

// 联网搜索（Surf / DeepSeek 原生联网与搜图）+ 梗百科（MemeWiki）。B 站登录已迁到 channel_bilibili.js。
export async function renderExtNetwork(root) {
  const [appCfg, plgRes, mwStateRes] = await Promise.all([
    api("/api/config/app"),
    api("/api/plugins").catch(() => ({ plugins: [] })),
    api("/api/plugins/memewiki/state").catch(() => ({ ok: false, total: 0 })),
  ]);
  state.appCfg = appCfg;
  const surfCfg = (appCfg.plugins || {}).surf || {};
  const mwCfg = (appCfg.plugins || {}).memewiki || {};
  const surfPlugin = (plgRes.plugins || []).find((p) => p.id === "surf") || {};
  const imageSearchReady = Boolean(surfPlugin.image_search_ready);
  const mwRepo = String(mwStateRes.official_repo || "thawline/dsh-memewiki");
  const mwUrl = /^https:\/\//.test(String(mwStateRes.official_url || "")) ? String(mwStateRes.official_url) : "";
  const mwBuilt = String(mwStateRes.built_at || "").trim();
  const mwSourceHtml = mwUrl
    ? `<a href="${esc(mwUrl)}" target="_blank" rel="noopener noreferrer">${esc(mwRepo)}</a>`
    : esc(mwRepo);

  root.innerHTML = `
    <div class="page-heading">
      <div>
        <h1>联网与梗库</h1>
        <p>联网搜索（Surf / DeepSeek 原生联网与搜图）与梗百科；B 站登录与互动在「聊天通道 → B 站接入」。</p>
      </div>
    </div>
    <div class="grid-2">
      <div class="panel">
        <div class="panel-header">
          <div><h2>🌐 联网搜索</h2><small>搜索引擎、Key、代理与常逛书签</small></div>
          <span class="badge ${surfCfg.enabled ? "green" : ""}">${surfCfg.enabled ? "已启用" : "已关闭"}</span>
        </div>
        <div class="panel-body">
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
            <label class="field"><span>公共代理 (如 http://127.0.0.1:7890)</span><input id="surf-proxy" value="${esc(surfCfg.proxy_url || "")}" /></label>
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

  $("surf-en").onchange = async (e) => {
    await api("/api/plugins/surf/toggle", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
    renderExtNetwork(root);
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
    const res = await api("/api/config/app", { method: "PUT", body: JSON.stringify(next) });
    if (res && res.config) state.appCfg = res.config;
    toast("联网与代理设置已保存");
    renderExtNetwork(root);
  };
  $("mw-en").onchange = async (e) => {
    await api("/api/plugins/memewiki/config", { method: "POST", body: JSON.stringify({ enabled: e.target.checked }) });
    renderExtNetwork(root);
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
      if (res && res.ok === false) throw new Error(res.error || "更新失败");
      toast(`梗百科已更新：新增 ${Number(res.added) || 0}，更新 ${Number(res.updated) || 0}，本地保留 ${Number(res.local_only) || 0}，共 ${Number(res.total) || 0} 条`);
      renderExtNetwork(root);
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
}
