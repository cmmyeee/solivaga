import { esc } from "../../md.js";
import { $, api, openImageLightbox, readFileAsDataUrl, toast, toggleSwitchHtml } from "../api.js";
import { state } from "../state.js";

// 表情包图库：开关、自动偷表情、盲附概率、上传、检索、发图、删除。只拉 /api/config/app + /api/memes。
export async function renderExtMemes(root) {
  const [appCfg, memeRes] = await Promise.all([api("/api/config/app"), api("/api/memes")]);
  state.appCfg = appCfg;
  const memeCfg = (appCfg.plugins || {}).memes || {};
  const memeStatus = memeRes.status || {};
  const memeItems = memeRes.items || [];
  const initKw = (state.memeFilter || "").trim().toLowerCase();
  const shownMemes = (initKw
    ? memeItems.filter((m) => `${(m.tags || []).join(" ")} ${m.description || ""} ${m.meme_id || ""}`.toLowerCase().includes(initKw))
    : memeItems
  ).slice(0, 40);

  root.innerHTML = `
    <div class="page-heading">
      <div>
        <h1>表情包图库</h1>
        <p>启用、自动偷群友表情、盲附概率、上传与检索；发送会进入当前活跃会话。</p>
      </div>
    </div>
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
              : `<div class="empty-state" style="grid-column:1/-1">${initKw ? "暂无匹配表情包" : "暂无表情包"}</div>`
          }
        </div>
      </div>
    </section>
  `;

  const bindMemeGridHandlers = () => {
    root.querySelectorAll("[data-meme-zoom]").forEach((img) => {
      img.onclick = () => openImageLightbox(img.dataset.memeZoom, img.dataset.memeCap || "", "表情包预览");
    });
    root.querySelectorAll("[data-meme-send]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/memes/${b.dataset.memeSend}/send`, { method: "POST", body: JSON.stringify({ stream_id: state.activeStreamId || "web:main" }) });
        toast(`已发送到 ${state.activeStreamId || "web:main"}`);
      };
    });
    root.querySelectorAll("[data-meme-del]").forEach((b) => {
      b.onclick = async () => {
        await api(`/api/memes/${b.dataset.memeDel}`, { method: "DELETE" });
        renderExtMemes(root);
      };
    });
  };
  $("meme-filter").oninput = (e) => {
    state.memeFilter = e.target.value;
    const kw = (state.memeFilter || "").trim().toLowerCase();
    const filtered = (kw
      ? memeItems.filter((m) => `${(m.tags || []).join(" ")} ${m.description || ""} ${m.meme_id || ""}`.toLowerCase().includes(kw))
      : memeItems
    ).slice(0, 40);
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
    renderExtMemes(root);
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
    renderExtMemes(root);
  };
  bindMemeGridHandlers();
}
