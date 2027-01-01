import { esc, renderInlineMarkdown, renderMarkdown } from "../../md.js";
import { $, api, closeModal, fmtTime, openImageLightbox, showModal, toast, toggleSwitchHtml } from "../api.js";
import { getBotName, renderAvatarInner } from "../branding.js";
import { state, triggerLabel } from "../state.js";

export function parseBubbleContent(rawText, imageMeta, isSelf) {
  let txt = String(rawText || "");
  let recalledPrefix = "";
  if (txt.startsWith("[已撤回] ")) {
    recalledPrefix = `<span class="recalled-tag">已撤回</span>`;
    txt = txt.slice(6);
  } else if (/^\[[^\]\n]*撤回了一条消息/.test(txt)) {
    return { quoteHtml: "", bodyHtml: `<span class="recalled-tag">撤回通知</span>${esc(txt)}`, mediaHtml: "", isNotice: true };
  } else if (/^\[群动态[:：]/.test(txt)) {
    const noticeBody = txt.replace(/^\[群动态[:：]\s*/, "").replace(/\]$/, "").trim();
    return { quoteHtml: "", bodyHtml: `<span class="notice-tag">群动态</span>${esc(noticeBody)}`, mediaHtml: "", isNotice: true };
  }

  let quoteHtml = "";
  const qm = txt.match(/^\[引用:([^\]\s“"']+)(?:\s*\(([^)\]]+)\))?(?:\s*[“"']([\s\S]*?)[”"'])?\]\s*/);
  if (qm) {
    const qSender = qm[2] ? `${qm[2]}：` : "";
    const qSnippet = qm[3] ? `${qSender}${qm[3]}` : qm[2] ? `${qm[2]}的消息` : qm[1];
    quoteHtml = `<div class="chat-quote-box">回复 ${renderInlineMarkdown(qSnippet)}</div>`;
    txt = txt.slice(qm[0].length);
  }

  const imgIds = [];
  const inlineMediaNotes = {};
  const cleanTxt = txt
    .replace(/\[(?:图片|动画表情|视频)#(img_[0-9a-f]{8,16})(?:\|([^\]]*))?\]/g, (_, iid, extra) => {
      if (!imgIds.includes(iid)) imgIds.push(iid);
      if (extra) {
        const note = String(extra)
          .split("|")
          .map((s) => s.trim())
          .filter((s) => s && !s.startsWith("内容:") && !s.startsWith("旧速记参考:"))
          .join(" · ");
        if (note && !inlineMediaNotes[iid]) inlineMediaNotes[iid] = note;
      }
      return "";
    })
    .replace(/\[(?:图片|动画表情|视频):(?:\[[^\]]*\]|[^\]])*\]/g, "")
    .trim();

  for (const m of txt.matchAll(/\b(img_[0-9a-f]{8,16})\b/g)) {
    if (!imgIds.includes(m[1])) imgIds.push(m[1]);
  }

  let mediaHtml = "";
  if (imgIds.length) {
    mediaHtml = `<div class="chat-media-row">${imgIds
      .map((iid) => {
        const meta = imageMeta[iid] || {};
        const mime = String(meta.mime || "");
        const summary = String(meta.summary || "").trim();
        const isAnim = Boolean(meta.is_animated) || /动图/.test(inlineMediaNotes[iid] || "");
        const animInfo =
          inlineMediaNotes[iid] ||
          (isAnim
            ? `${meta.media_kind === "webp_anim" ? "WebP动图" : "GIF动图"}${meta.n_frames > 1 ? `·${meta.n_frames}帧` : ""}${meta.duration_sec > 0 ? `·${Number(meta.duration_sec).toFixed(1)}秒` : ""}`
            : "");
        const capText = summary || animInfo || `#${iid}`;
        const url = `/api/images/${encodeURIComponent(iid)}/raw`;
        if (mime.startsWith("video/")) {
          return `<div class="chat-media-item">
            <video class="chat-video-thumb" src="${url}" controls muted playsinline preload="metadata"></video>
            <small>${esc(capText)}</small>
          </div>`;
        }
        return `<div class="chat-media-item">
          <div class="chat-media-thumb-wrap">
            <img class="chat-img-thumb" src="${url}" data-zoom-img="${url}" data-zoom-cap="${esc(capText)}" alt="${esc(iid)}" onerror="this.style.display='none'" />
            ${isAnim ? `<span class="media-kind-badge">${esc(meta.media_kind === "webp_anim" ? "WebP" : "GIF")}</span>` : ""}
          </div>
          <small style="${isSelf ? "color:rgba(255,255,255,0.84)" : ""}">${esc(capText)}</small>
        </div>`;
      })
      .join("")}</div>`;
  }

  const sourceBody = cleanTxt || (imgIds.length ? "" : txt);
  const renderedBody = sourceBody
    ? renderMarkdown(sourceBody)
        .replace(/\[@([^\[\]]{1,24})\]/g, (_, who) => `<span class="mention-pill">@${who}</span>`)
        .replace(/\[QQ表情:([^\[\]]{1,20})\]/g, (_, face) => `<span class="qq-face-pill" title="QQ系统表情">🙂 ${face}</span>`)
        .replace(/\[超级表情:([^\[\]]{1,24})\]/g, (_, face) => `<span class="qq-face-pill" title="QQ超级表情">✨ ${face}</span>`)
        .replace(
          /\[(石头剪刀布|掷骰子|音乐分享|位置分享|名片推荐|群红包|小程序|商城表情)(?::([^\[\]]{1,48}))?\]/g,
          (_, kind, detail) => `<span class="qq-seg-pill">${kind}${detail ? `·${detail}` : ""}</span>`,
        )
    : "";

  return {
    quoteHtml,
    bodyHtml: `${recalledPrefix}${renderedBody}`,
    mediaHtml,
    isNotice: false,
  };
}

export async function renderChat(root, ctx) {
  const botName = getBotName();
  root.innerHTML = `
    <div class="chat-layout">
      <div class="panel chat-sidebar">
        <div class="panel-header">
          <h3 id="chat-stream-heading">会话窗口 (${state.streams.length})</h3>
          <button class="btn small" id="chat-refresh">↻ 刷新</button>
        </div>
        <div class="chat-search-wrap">
          <input id="chat-stream-filter" placeholder="过滤群聊 / 私聊 / ID..." value="${esc(state.streamFilter)}" />
          <div class="filter-pills" id="chat-type-pills">
            ${[
              ["all", "全部"],
              ["group", "群聊"],
              ["private", "私聊"],
              ["public_thread", "评论"],
              ["bilibili", "B站"],
              ["web", "Web"],
            ]
              .map(([k, lbl]) => `<button type="button" class="filter-pill ${state.streamTypeFilter === k ? "active" : ""}" data-stype="${k}">${lbl}</button>`)
              .join("")}
          </div>
        </div>
        <div class="stream-scroll" id="chat-stream-list"></div>
      </div>

      <div class="panel chat-main">
        <div class="panel-header chat-head">
          <div class="chat-head-main">
            <h2 id="chat-title">加载中...</h2>
            <small id="chat-submeta" class="muted"></small>
          </div>
          <div class="row">
            <button class="btn small" id="chat-hot-session-btn" title="当前窗口短期热会话状态；点击可立即重置换新窗" style="display:none">热窗</button>
            <button class="btn small" id="chat-open-flow-btn" title="直达模型调用记录查看本轮请求快照与模型返回的思考内容（若有）">调用流</button>
            <button class="btn small" id="chat-consolidate-btn" title="立即触发记忆整理">整理</button>
            <button class="btn small" id="chat-thread-view-btn" title="查看发送给主脑的客观对话视角（#序号 + 显式引用还原）">主脑视角</button>
            <div id="chat-enable-wrap"></div>
          </div>
        </div>

        <div class="chat-diary-bar" id="chat-diary-bar"></div>
        <div class="timeline" id="chat-timeline"></div>
        <div class="trace-drawer" id="chat-traces"></div>

        <div class="composer">
          <div class="composer-card">
            <textarea id="chat-input" rows="1" placeholder="给 ${esc(botName)} 说点什么... (Enter 发送 · Shift+Enter 换行)"></textarea>
            <div class="composer-bar">
              <div class="row" style="gap:8px">
                <select id="chat-mode">
                  <option value="owner_chat">主人直聊（唤醒 ${esc(botName)} 回复）</option>
                  <option value="speak_as_bot">人工代发（以 ${esc(botName)} 身份发到当前窗口）</option>
                </select>
                <small class="muted">支持 Markdown</small>
              </div>
              <button class="btn small primary" id="chat-send">发送 ↵</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  `;

  if ($("chat-open-flow-btn")) {
    $("chat-open-flow-btn").onclick = () => ctx.navigate("debug", "flow");
  }
  if ($("chat-consolidate-btn")) {
    $("chat-consolidate-btn").onclick = async () => {
      const r = await api("/api/brain/control", { method: "POST", body: JSON.stringify({ action: "consolidate_now" }) });
      toast(`记忆整理完成：事件 +${r.hot_added || 0}`);
    };
  }
  function drawStreamList() {
    const box = $("chat-stream-list");
    if (!box) return;
    if ($("chat-stream-heading")) $("chat-stream-heading").textContent = `会话窗口 (${state.streams.length})`;
    const kw = (state.streamFilter || "").trim().toLowerCase();
    const list = state.streams.filter((s) => {
      if (state.streamTypeFilter === "bilibili") {
        if (s.platform !== "bilibili") return false;
      } else if (state.streamTypeFilter !== "all" && s.chat_type !== state.streamTypeFilter) {
        return false;
      }
      if (!kw) return true;
      return `${s.chat_name || ""} ${s.stream_id || ""} ${s.platform || ""}`.toLowerCase().includes(kw);
    });
    box.innerHTML = list.length
      ? list
          .map(
            (s) => {
              const isBili = s.platform === "bilibili";
              const typeBadge = isBili
                ? (s.chat_type === "public_thread" ? "B评" : "B私")
                : (s.chat_type === "group" ? "群" : s.chat_type === "private" ? "私" : "W");
              const typeCls = isBili
                ? "bili"
                : (s.chat_type === "group" ? "group" : s.chat_type === "private" ? "private" : "web");
              const subType = isBili
                ? (s.chat_type === "public_thread" ? "B站评论" : "B站私信")
                : (s.chat_type === "group" ? "群聊" : s.chat_type === "private" ? "私聊" : "网页");
              return `<div class="stream-card ${s.stream_id === state.activeStreamId ? "active" : ""}" data-sid="${esc(s.stream_id)}">
              <div class="row" style="min-width:0;flex:1;flex-wrap:nowrap;gap:9px">
                <span class="stream-type-dot ${typeCls}">${typeBadge}</span>
                <div style="min-width:0;flex:1">
                  <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><strong>${esc(s.chat_name || s.stream_id)}</strong></div>
                  <small>${subType} · 未读 ${s.unread_count}</small>
                </div>
              </div>
              <span class="badge ${s.enabled ? "green" : "red"}">${s.enabled ? "开" : "停"}</span>
            </div>`;
            },
          )
          .join("")
      : `<div class="empty-state" style="padding:18px 10px">无匹配窗口</div>`;
    box.querySelectorAll("[data-sid]").forEach((el) => {
      el.onclick = () => {
        state.activeStreamId = el.dataset.sid;
        drawStreamList();
        loadActiveTimeline();
      };
    });
  }

  let latestTimelineData = null;

  async function loadActiveTimeline() {
    const sid = state.activeStreamId;
    if (!sid || !$("chat-timeline")) return;
    if ($("chat-mode")) $("chat-mode").value = sid === "web:main" ? "owner_chat" : "speak_as_bot";
    const d = await api(`/api/streams/${encodeURIComponent(sid)}/timeline?limit=80`);
    latestTimelineData = d;
    const st = d.stream;
    const diaries = d.diaries || [];
    const imageMeta = d.image_meta || {};
    const curBotName = getBotName();
    const miniAvHtml = renderAvatarInner();

    $("chat-title").textContent = `${st.chat_name || st.stream_id}`;
    $("chat-submeta").textContent = `${st.stream_id} · ${(d.messages || []).length} 条记录 · 日记 ${diaries.length} 篇`;
    const hsBtn = $("chat-hot-session-btn");
    if (hsBtn) {
      const hsState = (state.brain && state.brain.hot_sessions) || {};
      hsBtn.disabled = false;
      if (st.chat_type === "public_thread") {
        hsBtn.style.display = "";
        hsBtn.className = "btn small";
        hsBtn.textContent = "热窗: 此窗口不启用";
        hsBtn.title = "公开评论区不启用短期热窗口（会保持无状态全局隔离）";
        hsBtn.disabled = true;
        hsBtn.onclick = null;
      } else if (hsState.enabled) {
        const curHs = (hsState.sessions || []).find((x) => x.stream_id === sid);
        hsBtn.style.display = "";
        if (curHs) {
          const tokK = curHs.approx_tokens >= 1000 ? `${(curHs.approx_tokens / 1000).toFixed(1)}k` : `${curHs.approx_tokens}`;
          hsBtn.className = "btn small tonal";
          hsBtn.textContent = `热窗 ${curHs.turns}轮 · ~${tokK}`;
          hsBtn.title = `当前处于短期热窗口（${curHs.messages}条消息 / ${curHs.tool_msgs}条工具 / 空闲 ${curHs.idle_sec}s / 微压缩 ${curHs.micro_compactions}次）；点击立即重置换新窗`;
          hsBtn.onclick = async () => {
            await api("/api/brain/control", {
              method: "POST",
              body: JSON.stringify({ action: "reset_hot_sessions", stream_id: sid }),
            });
            toast("已重置当前窗口热会话");
            await ctx.syncTopBar();
            await loadActiveTimeline();
          };
        } else {
          hsBtn.className = "btn small";
          hsBtn.textContent = "热窗: 冷启";
          hsBtn.title = "短期热窗口已启用，本窗口下一条消息将自动建窗";
          hsBtn.onclick = () => ctx.navigate("debug", "live");
        }
      } else {
        hsBtn.style.display = "none";
      }
    }
    $("chat-enable-wrap").innerHTML = toggleSwitchHtml("chat-stream-toggle", st.enabled, "启用");
    $("chat-stream-toggle").onchange = async (e) => {
      await api(`/api/streams/${encodeURIComponent(sid)}`, { method: "PATCH", body: JSON.stringify({ enabled: e.target.checked }) });
      await ctx.syncTopBar();
      drawStreamList();
      toast(e.target.checked ? "已启用窗口" : "已停用窗口");
    };

    const diaryBar = $("chat-diary-bar");
    const renderDiaryBar = () => {
      const latestDiary = diaries.length ? diaries[diaries.length - 1] : null;
      const previewRaw = latestDiary
        ? `📔 经历日记 (${diaries.length}): ${(latestDiary.diary_text || "").replace(/\s+/g, " ")}`
        : st.vibe_summary
          ? `前情摘要: ${st.vibe_summary.replace(/\s+/g, " ")}`
          : "暂无前情压缩日记";
      const hasContent = Boolean(diaries.length || st.vibe_summary);
      diaryBar.innerHTML = `
        <div class="chat-diary-summary">
          <span class="chat-diary-preview" title="${esc(previewRaw)}">${esc(previewRaw)}</span>
          ${hasContent ? `<button class="btn small tonal" id="chat-diary-toggle">${state.chatDiaryExpanded ? "收起" : `展开 (${diaries.length || 1})`}</button>` : ""}
        </div>
        ${
          state.chatDiaryExpanded && hasContent
            ? `<div class="chat-diary-panel">
                ${
                  diaries.length
                    ? diaries
                        .slice()
                        .reverse()
                        .map(
                          (item) => `<div class="chat-diary-entry">
                            <div class="row-between"><strong>${esc(item.time_range_label || item.diary_id)}</strong><small>${item.source_count}条 · ${item.original_tokens}→${item.diary_tokens} tok</small></div>
                            <div class="md-prose" style="margin-top:6px;font-size:12.5px">${renderMarkdown(item.diary_text || "")}</div>
                          </div>`,
                        )
                        .join("")
                    : `<div class="chat-diary-entry md-prose">${renderMarkdown(st.vibe_summary || "")}</div>`
                }
              </div>`
            : ""
        }
      `;
      if ($("chat-diary-toggle")) {
        $("chat-diary-toggle").onclick = () => {
          state.chatDiaryExpanded = !state.chatDiaryExpanded;
          renderDiaryBar();
        };
      }
    };
    renderDiaryBar();

    const tl = $("chat-timeline");
    tl.innerHTML = (d.messages || []).length
      ? d.messages
          .map((m) => {
            let meta = {};
            try {
              meta = m.raw_meta_json ? JSON.parse(m.raw_meta_json) : {};
            } catch {}
            const parsed = parseBubbleContent(m.content_text, imageMeta, Boolean(m.is_self));
            const delBtnHtml = m.msg_id
              ? `<button type="button" class="msg-del-btn" data-del-msg="${esc(m.msg_id)}" title="彻底删除此条消息（同步清理记忆引用与缓存图）">✕</button>`
              : "";
            if (parsed.isNotice) {
              return `<div class="bubble notice">
                <div class="md-prose">${parsed.bodyHtml}</div>
                <small class="notice-time">${fmtTime(m.created_at)} ${delBtnHtml}</small>
              </div>`;
            }
            const isRecalled = String(m.content_text || "").trim() === "[已撤回]";
            const outMemeHtml = meta.media_url ? `<img class="meme-bubble-img" src="${esc(meta.media_url)}" alt="meme" />` : "";
            const focusedImgs = m.is_self && Array.isArray(meta.focused_imgs) ? meta.focused_imgs.filter(Boolean) : [];
            const focusedHtml = focusedImgs.length
              ? `<div class="focus-img-chips">${focusedImgs
                  .map((fid) => {
                    const fUrl = `/api/images/${encodeURIComponent(fid)}/raw`;
                    const fCap = (imageMeta[fid] && imageMeta[fid].summary) || fid;
                    return `<button type="button" class="focus-img-chip" data-zoom-img="${fUrl}" data-zoom-cap="本轮聚焦图 · ${esc(fCap)}" title="点击查看本轮主脑聚焦的原图">👁 聚焦 #${esc(fid.slice(-6))}</button>`;
                  })
                  .join("")}</div>`
              : "";
            const authorHtml = m.is_self
              ? `<span class="bubble-author"><span class="bubble-mini-av">${miniAvHtml}</span>${esc(curBotName)} (我)</span>`
              : `<span class="bubble-author">${esc(m.sender_name || m.person_id)}</span>`;
            return `<div class="bubble ${m.is_self ? "self" : "other"}${isRecalled ? " recalled" : ""}">
              <div class="bubble-meta"><span>${authorHtml} · ${fmtTime(m.created_at)}</span>${delBtnHtml}</div>
              ${parsed.quoteHtml}
              ${isRecalled ? `<div class="bubble-recalled">已撤回</div>` : parsed.bodyHtml ? `<div class="md-prose">${parsed.bodyHtml}</div>` : ""}
              ${parsed.mediaHtml}
              ${outMemeHtml}
              ${focusedHtml}
            </div>`;
          })
          .join("")
      : `<div class="empty-state" style="margin:auto">当前窗口还没有消息记录</div>`;
    tl.scrollTop = tl.scrollHeight;

    tl.querySelectorAll("[data-zoom-img]").forEach((img) => {
      img.onclick = () => openImageLightbox(img.dataset.zoomImg, img.dataset.zoomCap || "", "入站原图预览");
    });

    tl.querySelectorAll("[data-del-msg]").forEach((btn) => {
      btn.onclick = async (ev) => {
        ev.stopPropagation();
        const mid = btn.dataset.delMsg;
        if (!mid) return;
        if (!confirm(`确定彻底删除消息 ${mid} 吗？\n会同时清理关联的记忆溯源与缓存图片，且无法恢复。`)) return;
        try {
          const res = await api(`/api/messages/${encodeURIComponent(mid)}`, { method: "DELETE" });
          const extra = [];
          if (res.scrubbed_memories) extra.push(`清理 ${res.scrubbed_memories} 条记忆引用`);
          if (res.removed_images) extra.push(`清理 ${res.removed_images} 张缓存图`);
          toast(`已删除消息${extra.length ? `（${extra.join("、")}）` : ""}`);
          await loadActiveTimeline();
        } catch (err) {
          toast(`删除失败: ${err.message}`, true);
        }
      };
    });

    const tb = $("chat-traces");
    const traces = d.traces || [];
    const formatTrace = (tr) => {
      let toolsHtml = "";
      try {
        const tarr = JSON.parse(tr.tool_calls_json || "[]");
        if (Array.isArray(tarr) && tarr.length) {
          toolsHtml = `<div class="row" style="margin-top:4px;gap:5px">${tarr
            .map((t) => {
              const name = typeof t === "string" ? t : t.tool || t.name || "tool";
              const ok = typeof t === "object" ? t.ok !== false : true;
              const argsStr = typeof t === "object" && t.args ? JSON.stringify(t.args).slice(0, 60) : "";
              return `<span class="tool-pill ${ok ? "" : "err"}" title="${esc(argsStr)}">${ok ? "✓" : "✗"} ${esc(name)}${argsStr ? ` · ${esc(argsStr)}` : ""}</span>`;
            })
            .join("")}</div>`;
        }
      } catch {}
      let thoughtTxt = "";
      let planBubbles = "";
      let moodTxt = "";
      if (tr.planner_out) {
        try {
          const po = JSON.parse(tr.planner_out);
          if (po && typeof po === "object") {
            thoughtTxt = po.thought || po.reason || "";
            // 新版扁平协议：reply / replies；旧版 speech_plan.bubbles 继续兼容
            if (typeof po.reply === "string") {
              planBubbles = po.reply;
            } else if (Array.isArray(po.reply)) {
              planBubbles = po.reply.join(" / ");
            } else if (Array.isArray(po.replies)) {
              planBubbles = po.replies
                .map((r) => (Array.isArray(r && r.reply) ? r.reply.join(" / ") : (r && r.reply) || ""))
                .filter(Boolean)
                .join(" / ");
            } else if (po.speech_plan && typeof po.speech_plan === "object" && Array.isArray(po.speech_plan.bubbles)) {
              planBubbles = po.speech_plan.bubbles.join(" / ");
            }
            if (typeof po.mood === "string" && po.mood.trim()) {
              moodTxt = po.mood.trim();
            } else if (po.mood_delta && typeof po.mood_delta === "object" && po.mood_delta.label) {
              moodTxt = String(po.mood_delta.label);
            }
          }
        } catch {}
        if (!thoughtTxt && !planBubbles) thoughtTxt = String(tr.planner_out);
      }
      let outTxt = "";
      if (tr.expressor_out) {
        try {
          const eo = JSON.parse(tr.expressor_out);
          outTxt = Array.isArray(eo) ? eo.join(" / ") : String(tr.expressor_out);
        } catch {
          outTxt = String(tr.expressor_out);
        }
      }
      let refsHtml = "";
      try {
        const rr = typeof tr.recalled_refs === "string" ? JSON.parse(tr.recalled_refs || "[]") : tr.recalled_refs || [];
        const ur = typeof tr.used_refs === "string" ? JSON.parse(tr.used_refs || "[]") : tr.used_refs || [];
        const used = Array.isArray(ur) ? ur.filter(Boolean) : [];
        if (Array.isArray(rr) && rr.length) {
          refsHtml =
            `<div class="trace-line"><small><strong>注入记忆：</strong>${rr.map((x) => `<span class="rc-chip">${esc(x)}</span>`).join(" ")}` +
            (used.length
              ? `　<strong>真被引用：</strong>${used.map((x) => `<span class="rc-chip accent">${esc(x)}</span>`).join(" ")}`
              : `　<strong>真被引用：</strong><span class="rc-chip">无</span>`) +
            `</small></div>`;
        }
      } catch {}
      return `<div class="trace-chip">
        <div class="row-between">
          <div><span class="badge ${tr.decision === "spoke" ? "green" : tr.decision === "silent" ? "accent" : "red"}">${esc(tr.decision)}</span> <strong>${esc(triggerLabel(tr.trigger_type))}</strong>${tr.trigger_reason ? ` <small>${esc(tr.trigger_reason)}</small>` : ""}</div>
          <small>${fmtTime(tr.created_at)}</small>
        </div>
        ${thoughtTxt ? `<div class="trace-line"><small><strong>内心：</strong>${renderInlineMarkdown(thoughtTxt)}</small></div>` : ""}
        ${moodTxt ? `<div class="trace-line"><small><span class="badge amber" title="模型自报的自然词心境">心境 ${esc(moodTxt)}</span></small></div>` : ""}
        ${toolsHtml}
        ${refsHtml}
        ${outTxt || planBubbles ? `<div class="trace-line"><small><strong>发出：</strong>${renderInlineMarkdown(outTxt || planBubbles)}</small></div>` : ""}
      </div>`;
    };

    const renderTraceDrawer = () => {
      const latest = traces.length ? traces[traces.length - 1] : null;
      const latestHint = latest
        ? `<span class="badge ${latest.decision === "spoke" ? "green" : latest.decision === "silent" ? "accent" : "red"}">${esc(latest.decision)}</span> ${esc(triggerLabel(latest.trigger_type))}`
        : "暂无";
      tb.innerHTML = `
        <div class="trace-bar">
          <span class="trace-bar-summary">本轮思考、回执 &amp; 工具 (${traces.length})：${latestHint}</span>
          ${traces.length ? `<button class="btn small" id="chat-trace-toggle">${state.chatTracesExpanded ? "收起详情" : "展开详情"}</button>` : ""}
        </div>
        ${state.chatTracesExpanded && traces.length ? `<div class="trace-list">${traces.slice(-10).reverse().map(formatTrace).join("")}</div>` : ""}
      `;
      if ($("chat-trace-toggle")) {
        $("chat-trace-toggle").onclick = () => {
          state.chatTracesExpanded = !state.chatTracesExpanded;
          renderTraceDrawer();
        };
      }
    };
    renderTraceDrawer();
  }

  $("chat-thread-view-btn").onclick = () => {
    const lines = (latestTimelineData && latestTimelineData.thread_lines) || [];
    showModal(`<div class="panel-header">
        <div><h2>主脑看到的对话视角（#序号 + 引用还原）</h2><small>${esc(state.activeStreamId)}</small></div>
        <button class="btn small" id="modal-thread-close">关闭</button>
      </div>
      <div class="panel-body">
        <div class="list-stack" style="max-height:62vh">
          ${lines.length ? lines.map((ln) => `<div class="thread-line">${esc(ln)}</div>`).join("") : `<div class="empty-state">暂无对话流</div>`}
        </div>
      </div>`);
    $("modal-thread-close").onclick = closeModal;
  };

  // 新消息事件（app.js 的 WS 分发）→ 只刷新聊天时间线，不整页重绘
  if (ctx && ctx.onBus) {
    ctx.onBus("chat:message", async () => {
      if (state.page !== "chat") return;
      await ctx.syncTopBar();
      drawStreamList();
      await loadActiveTimeline();
    });
  }

  const inp = $("chat-input");
  async function sendMessage() {
    const text = inp.value.trim();
    if (!text) return;
    const mode = $("chat-mode").value;
    $("chat-send").disabled = true;
    inp.value = "";
    inp.style.height = "auto";
    try {
      await api(`/api/streams/${encodeURIComponent(state.activeStreamId)}/intervene`, {
        method: "POST",
        body: JSON.stringify({ mode, text }),
      });
      await loadActiveTimeline();
    } catch (e) {
      toast("发送失败: " + e.message, true);
      inp.value = text;
    } finally {
      $("chat-send").disabled = false;
      inp.focus();
    }
  }

  $("chat-stream-filter").oninput = (e) => {
    state.streamFilter = e.target.value;
    drawStreamList();
  };
  root.querySelectorAll("[data-stype]").forEach((btn) => {
    btn.onclick = () => {
      state.streamTypeFilter = btn.dataset.stype;
      root.querySelectorAll("[data-stype]").forEach((x) => x.classList.toggle("active", x === btn));
      drawStreamList();
    };
  });
  $("chat-send").onclick = sendMessage;
  inp.oninput = () => {
    inp.style.height = "auto";
    inp.style.height = Math.min(120, inp.scrollHeight) + "px";
  };
  inp.onkeydown = (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  };
  $("chat-refresh").onclick = async () => {
    await ctx.syncTopBar();
    drawStreamList();
    await loadActiveTimeline();
  };

  drawStreamList();
  await loadActiveTimeline();
}
