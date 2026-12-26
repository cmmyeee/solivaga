import { esc } from "../md.js";
import { $, api, closeModal, showModal, toast } from "./api.js";
import { getBotName, openBrandingStudioModal } from "./branding.js";
import { state } from "./state.js";

const ONBOARDING_VERSION = 1;
const LS_KEY = "sf_onboarding_prefs_v1";
const SESSION_CLOSED_KEY = "sf_onboarding_closed_session_v1";

function readLocalPrefs() {
  try {
    const raw = localStorage.getItem(LS_KEY);
    if (!raw) return null;
    const obj = JSON.parse(raw);
    if (!obj || typeof obj !== "object") return null;
    return {
      dismissed: Boolean(obj.dismissed),
      version: Number(obj.version || 0),
      lastStep: Math.max(0, Math.min(5, Number(obj.lastStep || 0))),
    };
  } catch {
    return null;
  }
}

function writeLocalPrefs(prefs) {
  try {
    localStorage.setItem(
      LS_KEY,
      JSON.stringify({
        dismissed: Boolean(prefs.dismissed),
        version: Number(prefs.version || ONBOARDING_VERSION),
        lastStep: Math.max(0, Math.min(5, Number(prefs.lastStep || 0))),
      }),
    );
  } catch {}
}

export async function loadOnboardingPrefs() {
  const local = readLocalPrefs();
  try {
    const srv = await api("/api/ui/prefs");
    if (srv && srv.ok) {
      const srvVer = Number(srv.onboarding_version || 0);
      const srvDismissed = Boolean(srv.onboarding_dismissed);
      const srvStep = Math.max(0, Math.min(5, Number(srv.onboarding_last_step || 0)));
      // 若服务端已有明确记录（version > 0 或已关闭），以 user_data/ui_prefs.json 为准；
      // 这样桌面端换端口或重装/热更新代码槽位后，都不会丢失「不再显示」偏好。
      if (srvVer > 0 || srvDismissed) {
        const merged = { dismissed: srvDismissed, version: Math.max(srvVer, ONBOARDING_VERSION), lastStep: srvStep };
        writeLocalPrefs(merged);
        return merged;
      }
      if (local && local.dismissed) {
        return local;
      }
      return { dismissed: false, version: 0, lastStep: srvStep || (local ? local.lastStep : 0) };
    }
  } catch {
    // 兼容旧版后端（无 /api/ui/prefs 路由时优雅退回 localStorage，不报错）
  }
  return local || { dismissed: false, version: 0, lastStep: 0 };
}

export async function saveOnboardingPrefs({ dismissed, lastStep }) {
  const payload = {
    onboarding_dismissed: Boolean(dismissed),
    onboarding_version: ONBOARDING_VERSION,
    onboarding_last_step: Math.max(0, Math.min(5, Number(lastStep || 0))),
  };
  writeLocalPrefs({
    dismissed: payload.onboarding_dismissed,
    version: payload.onboarding_version,
    lastStep: payload.onboarding_last_step,
  });
  try {
    await api("/api/ui/prefs", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
  } catch {
    // 忽略旧版侧车 404，至少本机缓存已记住
  }
}

async function fetchSetupSnapshot() {
  const [models, appCfg, guardStat] = await Promise.all([
    api("/api/config/models").catch(() => state.modelsCfg || null),
    api("/api/config/app").catch(() => state.appCfg || null),
    api("/api/guard/status").catch(() => null),
  ]);

  const providers = (models && Array.isArray(models.providers) ? models.providers : []) || [];
  const roles = (models && models.roles) || {};
  const plannerId = String(roles.planner || "").trim();
  const plannerProv = providers.find((p) => p.id === plannerId) || providers[0] || null;
  const hasPlannerKey = Boolean(plannerProv && plannerProv.has_api_key);
  const anyKey = providers.some((p) => p && p.has_api_key);

  const persona = (appCfg && appCfg.persona) || {};
  const botName = String(persona.name || getBotName() || "SoulBot").trim();
  const ownerName = String(persona.owner_name || "主人").trim();
  const isDefaultName = botName === "SoulBot";

  const ob = (appCfg && appCfg.onebot) || {};
  const obStat = (guardStat && guardStat.onebot) || (state.brain && state.brain.onebot) || {};
  const privList = Array.isArray(ob.allowed_private_users) ? ob.allowed_private_users : [];
  const hasPlaceholderPriv = privList.some((x) => /请先|填写|placeholder/i.test(String(x || "")));
  const hasOwners = Array.isArray(ob.owner_ids) && ob.owner_ids.length > 0;

  let qqState = { level: "info", badge: "未启用", detail: "可先在「01 对话现场」网页直聊验证" };
  if (obStat.online) {
    qqState = {
      level: "ok",
      badge: "已在线",
      detail: hasPlaceholderPriv
        ? "QQ 已连线，但私聊白名单仍为占位符，请改成你的 QQ 号"
        : `QQ 已连线${hasOwners ? "" : "（建议补充主人 QQ）"}`,
    };
  } else if (ob.enabled) {
    qqState = {
      level: "warn",
      badge: hasPlaceholderPriv ? "待填白名单" : "未连线",
      detail: hasPlaceholderPriv
        ? "默认安全占位符已拦住所有私聊；请先改白名单再选择 QQ 协议端（Napuketto / 外部 OneBot v11）"
        : "前往 QQ 页选择并启动协议端（Napuketto 开源托管或自备 OneBot v11），或先关闭 QQ 仅用网页直聊",
    };
  }

  return {
    hasPlannerKey,
    anyKey,
    plannerModel: plannerProv ? `${plannerProv.name || plannerProv.id} (${plannerProv.model || "-"})` : "尚未绑定主脑模型",
    botName,
    ownerName,
    isDefaultName,
    qqState,
    groupEnabled: Boolean(ob.group_enabled),
    allowedGroupsCount: Array.isArray(ob.allowed_groups) ? ob.allowed_groups.length : 0,
  };
}

const STEPS = [
  { id: "welcome", code: "01", short: "总览体检", title: "欢迎使用 Solivaga // 新手快速上手" },
  { id: "models", code: "02", short: "大脑模型", title: "第一步：配置大脑 API Key 与脑区路由" },
  { id: "persona", code: "03", short: "塑造角色", title: "第二步：定制人设、称呼别名与活体自我" },
  { id: "tuning", code: "04", short: "调教参数", title: "第三步：调整说话风格、心流节奏与隐私" },
  { id: "channels", code: "05", short: "QQ 与扩展", title: "第四步：安全接入 QQ、多平台与 MCP 工具" },
  { id: "ops", code: "06", short: "观测更新", title: "第五步：排错透视、快捷键与无损热更新" },
];

function renderStepBody(stepIdx, snap) {
  if (stepIdx === 0) {
    return `
      <div class="ob-lead">
        <strong>花 2 分钟认识你的数字生命控制台：</strong>
        Solivaga 将「感知聊天、分层记忆、自主成长、多平台通道」统一在同一个本地主脑里。下面先自动检查当前就绪状态：
      </div>

      <div class="ob-check-grid">
        <div class="ob-check-card ${snap.hasPlannerKey ? "is-ok" : "is-warn"}">
          <div class="ob-check-top">
            <strong>1. 主脑模型 API Key</strong>
            <span class="badge ${snap.hasPlannerKey ? "green" : "amber"}">${snap.hasPlannerKey ? "已就绪" : "必填待配置"}</span>
          </div>
          <small>${snap.hasPlannerKey ? `当前主脑：${esc(snap.plannerModel)}` : "尚未填入可用的 API Key，填好后立刻能在网页直聊"}</small>
          <button type="button" class="btn xs primary" data-ob-jump="brain:models">前往填写 Key →</button>
        </div>

        <div class="ob-check-card ${snap.isDefaultName ? "is-info" : "is-ok"}">
          <div class="ob-check-top">
            <strong>2. 角色人设与称呼</strong>
            <span class="badge ${snap.isDefaultName ? "accent" : "green"}">${snap.isDefaultName ? "默认模板" : "已自定义"}</span>
          </div>
          <small>当前角色：<b>${esc(snap.botName)}</b> · 对你的称呼：<b>${esc(snap.ownerName)}</b></small>
          <button type="button" class="btn xs tonal" data-ob-jump="memory:identity">编辑人设与名字 →</button>
        </div>

        <div class="ob-check-card ${snap.qqState.level === "ok" ? "is-ok" : snap.qqState.level === "warn" ? "is-warn" : "is-info"}">
          <div class="ob-check-top">
            <strong>3. QQ 协议与安全白名单</strong>
            <span class="badge ${snap.qqState.level === "ok" ? "green" : snap.qqState.level === "warn" ? "amber" : ""}">${esc(snap.qqState.badge)}</span>
          </div>
          <small>${esc(snap.qqState.detail)}</small>
          <button type="button" class="btn xs tonal" data-ob-jump="channels:qq">检查 QQ 与白名单 →</button>
        </div>

        <div class="ob-check-card is-ok">
          <div class="ob-check-top">
            <strong>4. 数据隔离与热更新护栏</strong>
            <span class="badge green">已开启</span>
          </div>
          <small>人设、记忆库与聊天记录独立保存在 <code>user_data/</code>，软件更新只替换代码槽位并自动备份数据库。</small>
          <button type="button" class="btn xs" data-ob-step="5">了解更新安全 →</button>
        </div>
      </div>

      <div class="ob-section-title">左侧 6 大工作台速查地图</div>
      <div class="ob-map-grid">
        <div class="ob-map-item"><span class="ak-mono-code">00</span><div><strong>指挥中枢</strong><small>全局健康态、待审提案、一键暂停/整理记忆</small></div></div>
        <div class="ob-map-item"><span class="ak-mono-code">01</span><div><strong>对话现场</strong><small>零风控网页直聊验货、查看各群聊实时流</small></div></div>
        <div class="ob-map-item"><span class="ak-mono-code">02</span><div><strong>角色与记忆</strong><small>写人设、管 SELF.md、审阅 PR 成长提案与人物印象</small></div></div>
        <div class="ob-map-item"><span class="ak-mono-code">03</span><div><strong>通道与扩展</strong><small>QQ 协议端与白名单、B站草稿箱、MCP 外部工具</small></div></div>
        <div class="ob-map-item"><span class="ak-mono-code">04</span><div><strong>核心配置</strong><small>模型 API Key、脑区路由、提示词工作室、心流与参数</small></div></div>
        <div class="ob-map-item"><span class="ak-mono-code">05</span><div><strong>观测与日志</strong><small>逐轮透视 LLM Prompt/思考链/工具调用与排错日志</small></div></div>
      </div>
    `;
  }

  if (stepIdx === 1) {
    return `
      <div class="ob-lead">
        先给智能体接上大脑。支持 <strong>DeepSeek</strong>、<strong>OpenAI 兼容接口</strong>、<strong>阿里云百炼</strong> 及本地中转模型；API Key 仅保存在本机 <code>user_data/config/models.yaml</code>。
      </div>

      <div class="ob-card-grid">
        <div class="ob-info-card">
          <div class="ob-card-kicker">STEP 2.1 · 填入服务商与 Key</div>
          <h4>模型网关管理</h4>
          <p>在 <code>04 核心配置 → 模型与路由 → 模型网关管理</code> 点击已有的 <code>main-deepseek</code> 点「编辑」，填入你的 <b>API Key</b> 并保存；也可以用顶部模板新增其他模型。</p>
          <button type="button" class="btn small primary" data-ob-jump="brain:models">前往模型网关管理 →</button>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">STEP 2.2 · 分配 3 个脑区角色</div>
          <h4>脑区路由与连通测试</h4>
          <ul class="ob-list">
            <li><b>主脑 Planner（必填）</b>：负责理解对话、调工具与直接回复，直接决定智商与活人感。</li>
            <li><b>记忆整理 Consolidator</b>：后台提炼事件记忆与人物槽位，可绑同模型或更省钱的模型。</li>
            <li><b>视觉 Vision（可选）</b>：看懂群图/动图/长截图；不配也能靠本机 OCR 或主脑兜底。</li>
          </ul>
          <p class="ob-tip">填完后务必点每个脑区右侧的「<b>测试</b>」按钮，确认延迟与返回正常。</p>
          <button type="button" class="btn small tonal" data-ob-jump="brain:routing">前往脑区路由测试 →</button>
        </div>
      </div>

      <div class="ob-callout info">
        <strong>💡 省钱小贴士：</strong>系统已对静态提示词前缀做缓存锁定，在「脑区路由」页可以看到近 24 小时 <b>KV-Cache 命中率</b>（正常连续聊天常在 60%~90%+）。
      </div>
    `;
  }

  if (stepIdx === 2) {
    return `
      <div class="ob-lead">
        智能体的灵魂由「<b>固定宪法底盘</b>」和「<b>可演化活体自我</b>」两层组成——既能长期成长，又不会被群友带偏或乱改自己。
      </div>

      <div class="ob-card-grid">
        <div class="ob-info-card">
          <div class="ob-card-kicker">宪法底盘 · 核心主干</div>
          <h4>persona.md 与身份称呼</h4>
          <p>在 <code>02 角色与记忆 → 人设与自我 → 核心主干</code> 中可随时修改：</p>
          <ul class="ob-list">
            <li><b>自我称呼 / 机器人别名</b>：比如叫「小星」、别名填「星星」，群友喊昵称也能唤醒。</li>
            <li><b>主人称呼</b>：决定它在自我认知里怎么称呼你。</li>
            <li><b>其他机器人称呼</b>：填群里别的 Bot 名字，避免它把别人和别的 Bot 的约定记错到自己头上。</li>
            <li><b>persona.md 正文</b>：写清性格底色、说话长短偏好、边界禁忌（如不代写代码/不泄密）。</li>
          </ul>
          <button type="button" class="btn small primary" data-ob-jump="memory:identity">编辑核心人格与称呼 →</button>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">长期成长 · PR 审阅护栏</div>
          <h4>活体自我 SELF.md 与成长提案箱</h4>
          <ul class="ob-list">
            <li><b>SELF.md</b>：记录它在互动中形成的近期关注与自我体会，支持章节加锁与历史版本一键回滚。</li>
            <li><b>PR 成长提案箱（默认开启）</b>：模型提出自我信念更新或 <code>SKILL.md</code> 软技能时，<b>不会直接生效</b>，而是经过多日多证据门槛与 Critic 审校后，等你一键批准或驳回。</li>
            <li><b>外观与形象</b>：可上传专属头像、封面壁纸并切换 PRTS 主题强调色。</li>
          </ul>
          <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:8px">
            <button type="button" class="btn small tonal" data-ob-jump="memory:growth">查看成长提案与技能 →</button>
            <button type="button" class="btn small" data-ob-branding="1">自定义头像与外观 →</button>
          </div>
        </div>
      </div>
    `;
  }

  if (stepIdx === 3) {
    return `
      <div class="ob-lead">
        觉得它「太话痨 / 太高冷 / 太像 AI / 抢答太快」？不需要改代码，这 4 组开关可以精细调出你最舒服的手感：
      </div>

      <div class="ob-param-grid">
        <div class="ob-info-card">
          <div class="ob-card-kicker">说话标尺 · 语气手感</div>
          <h4>提示词工作室</h4>
          <p>在 <code>04 核心配置 → 提示词工作室</code> 重点看 <b>① 主脑 Planner (planner_rules)</b>。支持查看默认差异与随时「恢复默认」，放心调不怕改坏。</p>
          <button type="button" class="btn xs tonal" data-ob-jump="brain:prompts">打开提示词工作室 →</button>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">响应节奏 · 防打断/防抢答</div>
          <h4>心流调度参数</h4>
          <ul class="ob-list">
            <li><b>私聊 / 群聊防抖窗</b>：等对方把连发几条说完再合并思考回复。</li>
            <li><b>专注跟聊窗 & 追问冷却</b>：控制刚聊完后多久内继续跟话，防止连环抢答。</li>
            <li><b>叫名字立即关注</b>：群里不 @ 但提到名字也能自然接茬。</li>
          </ul>
          <button type="button" class="btn xs tonal" data-ob-jump="brain:routing">调整心流节奏 →</button>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">记忆 · 隐私 · 表情包</div>
          <h4>运行时高级参数</h4>
          <ul class="ob-list">
            <li><b>私域素材进全局自我策略</b>：默认<code>脱敏（推荐）</code>；最严选<code>完全隔离</code>，防止私聊话题串进群里。</li>
            <li><b>短期热窗口 (HotSession)</b>：活跃时保多轮思路与高缓存命中。</li>
            <li><b>自动偷图 / 视觉思考强度 / 打字拆气泡延迟</b>：拟真手感全在这里调。</li>
          </ul>
          <button type="button" class="btn xs tonal" data-ob-jump="brain:knobs">查看高级参数 →</button>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">24h 生活感 · 定时复盘</div>
          <h4>自主探索与睡眠整合</h4>
          <p>控制它冷场时是否自己看点东西、是否允许 QQ 主动发话（默认关闭），以及每天定时（如凌晨 03:30）或按间隔自动整理 <code>SELF.md</code>。</p>
          <button type="button" class="btn xs tonal" data-ob-jump="brain:autonomy">前往自主与意图 →</button>
        </div>
      </div>
    `;
  }

  if (stepIdx === 4) {
    return `
      <div class="ob-lead">
        建议先在 <strong>01 对话现场</strong> 用网页直聊测试人设与模型；效果满意后，再按下面的安全步骤接入 QQ 或扩展能力。
      </div>

      <div class="ob-callout warn">
        <strong>⚠️ QQ 接入 3 条必读安全提醒：</strong>
        <ul class="ob-list" style="margin-top:6px">
          <li><b>白名单先填再开</b>：默认私聊白名单放了安全占位符（会拦截全部私聊），请先在「主人 QQ」与「私聊白名单」填入你自己的 QQ 号。</li>
          <li><b>群聊白名单特别注意</b>：「允许群号」<b>留空表示不限制（全部群放行）</b>！务必先填好具体测试群号，再打开「允许群聊互动」。</li>
          <li><b>同号互斥</b>：同一个 QQ 号不能同时在桌面 QQ 和协议端在线；建议使用小号，或勾选「启动时顺便关闭桌面 QQ」。</li>
        </ul>
      </div>

      <div class="ob-card-grid" style="margin-top:12px">
        <div class="ob-info-card">
          <div class="ob-card-kicker">QQ 协议端 · 反风控护栏</div>
          <h4>开源托管 Napuketto / 自备 OneBot v11</h4>
          <p>在 <code>03 通道与扩展 → QQ 与风控</code> 可自由切换 <b>Napuketto (MIT 开源托管)</b> 或 <b>外部自备 OneBot v11</b>（兼容 NapCat / Lagrange / LLOneBot）；右侧可配置<b>夜间作息静默</b>、<b>每小时回复上限</b>、<b>单群冷却</b>与<b>全局暂停发言</b>，触发风控告警会自动熔断保护账号。</p>
          <div class="row" style="gap:8px;flex-wrap:wrap">
            <button type="button" class="btn small primary" data-ob-jump="chat">先去网页对话现场测试 →</button>
            <button type="button" class="btn small tonal" data-ob-jump="channels:qq">前往 QQ 与风控 →</button>
          </div>
        </div>

        <div class="ob-info-card">
          <div class="ob-card-kicker">多平台 · 工具生态</div>
          <h4>B 站、MCP 扩展与内置插件</h4>
          <ul class="ob-list">
            <li><b>B 站通道（默认关闭）</b>：公开评论默认先入「草稿箱」由你审阅一键放行。</li>
            <li><b>标准 MCP 扩展</b>：可挂载本地/远端外部工具，默认仅限<b>主人私聊</b>可用。</li>
            <li><b>本地热插拔插件 & 联网/梗库</b>：把自定义 Python 放到 <code>user_data/plugins/</code> 即可注册新工具、定时任务、WebUI 面板或新平台通道（升级不覆盖，详见目录内 <code>README_PLUGINS.md</code>）。</li>
          </ul>
          <button type="button" class="btn small" data-ob-jump="channels:mcp">管理 MCP 与扩展 →</button>
        </div>
      </div>
    `;
  }

  return `
    <div class="ob-lead">
      当你想知道「它为什么这么回复 / 为什么选择沉默」，或者准备升级新版本时，下面这些工具能让你完全掌控全局。
    </div>

    <div class="ob-card-grid">
      <div class="ob-info-card">
        <div class="ob-card-kicker">白盒可观测 · 常用快捷键</div>
        <h4>透视大脑与快速排错</h4>
        <ul class="ob-list">
          <li><b>LLM 调用流</b>（<code>05 观测与日志 → LLM 调用流</code>）：逐轮查看完整提示词、思考链、调用了哪些工具以及最终输出。</li>
          <li><b>人物关系与记忆档案</b>（<code>02 角色与记忆</code>）：它记错了某个人的信息？随时手动编辑或标记失效。</li>
          <li><kbd>Alt+D</kbd>：任意页面滑出右侧<b>快捷调试抽屉</b>；<kbd>Ctrl+K</kbd>：打开<b>全局命令面板</b>；<kbd>[</kbd>：折叠侧边栏。</li>
        </ul>
        <button type="button" class="btn small tonal" data-ob-jump="debug:flow">查看 LLM 调用流 →</button>
      </div>

      <div class="ob-info-card">
        <div class="ob-card-kicker">升级不丢记忆 · 数据隔离架构</div>
        <h4>无损热更新与自动回滚</h4>
        <ul class="ob-list">
          <li><b>代码与数据彻底分离</b>：程序在 <code>versions/</code>，你的记忆库 (<code>brain.sqlite</code>)、人设、配置与本教程偏好都在 <code>user_data/</code>。</li>
          <li><b>更新前自动在线备份</b>：在左下角「桌面版 → 从更新包热更新 (.zip)」升级时，会自动备份数据库至 <code>user_data/backups/</code>，若新版启动异常将自动回滚上一槽位。</li>
          <li><b>随时重看本教程</b>：点击顶部工具栏「<b>新人教程</b>」按钮，或在 <kbd>Ctrl+K</kbd> 中搜「新人教程」即可再次打开。</li>
        </ul>
        <button type="button" class="btn small primary" data-ob-jump="chat">打开对话现场，开始体验 →</button>
      </div>
    </div>
  `;
}

export async function openOnboardingModal(ctx, opts = {}) {
  const dlg = $("modal-dialog");
  const body = $("modal-body");
  if (!dlg || !body) return;

  const prefs = opts.prefs || (await loadOnboardingPrefs());
  const snap = await fetchSetupSnapshot();

  let stepIdx = Math.max(
    0,
    Math.min(
      STEPS.length - 1,
      Number(opts.initialStep ?? state.onboardingStep ?? prefs.lastStep ?? 0),
    ),
  );
  // 若之前已选「不再自动显示」，打开时勾选框如实反映当前状态；用户也可取消勾选来重新启用自动弹出。
  let dontShowAgain = Boolean(prefs.dismissed);

  let closing = false;
  const persistAndClose = async (overrideDismissed = null, silent = false) => {
    if (closing) return;
    closing = true;
    dlg.onclick = null;
    dlg.oncancel = null;
    const finalDismissed = overrideDismissed !== null ? Boolean(overrideDismissed) : dontShowAgain;
    state.onboardingStep = stepIdx;
    try {
      sessionStorage.setItem(SESSION_CLOSED_KEY, "1");
    } catch {}
    await saveOnboardingPrefs({ dismissed: finalDismissed, lastStep: stepIdx });
    closeModal();
    if (!silent) {
      toast(
        finalDismissed
          ? "已设为不再自动显示，随时可从顶栏「新人教程」重新打开"
          : "已收起新人教程，随时可从顶栏「新人教程」继续阅读",
      );
    }
  };

  const render = () => {
    state.onboardingStep = stepIdx;
    const step = STEPS[stepIdx];
    const pct = Math.round(((stepIdx + 1) / STEPS.length) * 100);
    const isLast = stepIdx === STEPS.length - 1;

    body.innerHTML = `
      <div class="ob-shell">
        <div class="modal-head ob-head">
          <div style="min-width:0">
            <div class="row" style="gap:8px;align-items:center">
              <span class="ak-code-tag accent">PRTS.GUIDE // ${step.code}/${String(STEPS.length).padStart(2, "0")}</span>
              <strong class="ob-title">${esc(step.title)}</strong>
            </div>
            <div class="ob-progress-track" aria-hidden="true"><i style="width:${pct}%"></i></div>
          </div>
          <button type="button" class="icon-btn" id="ob-close-x" title="关闭教程" aria-label="关闭教程">✕</button>
        </div>

        <nav class="ob-stepper" aria-label="新手引导步骤">
          ${STEPS.map(
            (s, i) => `<button type="button" class="ob-step-pill ${i === stepIdx ? "active" : i < stepIdx ? "done" : ""}" data-ob-step="${i}">
              <span class="ak-mono-code">${s.code}</span>
              <span>${esc(s.short)}</span>
            </button>`,
          ).join("")}
        </nav>

        <div class="ob-content">
          ${renderStepBody(stepIdx, snap)}
        </div>

        <div class="ob-footer">
          <label class="ob-dismiss-opt">
            <input type="checkbox" id="ob-dismiss-chk" ${dontShowAgain ? "checked" : ""} />
            <span>下次启动不再自动显示（随时可从顶栏「新人教程」重新打开）</span>
          </label>
          <div class="ob-footer-actions">
            ${!isLast ? `<button type="button" class="btn small" id="ob-skip-btn">跳过并不再显示</button>` : ""}
            <button type="button" class="btn small" id="ob-prev-btn" ${stepIdx === 0 ? "disabled" : ""}>← 上一步</button>
            ${
              isLast
                ? `<button type="button" class="btn small primary" id="ob-finish-btn">完成引导（不再自动弹出）</button>`
                : `<button type="button" class="btn small primary" id="ob-next-btn">下一步 →</button>`
            }
          </div>
        </div>
      </div>
    `;

    const chk = $("ob-dismiss-chk");
    if (chk) {
      chk.onchange = () => {
        dontShowAgain = Boolean(chk.checked);
      };
    }

    if ($("ob-close-x")) $("ob-close-x").onclick = () => persistAndClose();
    if ($("ob-skip-btn")) $("ob-skip-btn").onclick = () => persistAndClose(true);
    if ($("ob-prev-btn")) {
      $("ob-prev-btn").onclick = () => {
        if (stepIdx > 0) {
          stepIdx -= 1;
          render();
        }
      };
    }
    if ($("ob-next-btn")) {
      $("ob-next-btn").onclick = () => {
        if (stepIdx < STEPS.length - 1) {
          stepIdx += 1;
          render();
        }
      };
    }
    if ($("ob-finish-btn")) {
      $("ob-finish-btn").onclick = () => persistAndClose(true);
    }

    body.querySelectorAll("[data-ob-step]").forEach((btn) => {
      btn.onclick = () => {
        const nextIdx = Number(btn.dataset.obStep);
        if (Number.isFinite(nextIdx) && nextIdx >= 0 && nextIdx < STEPS.length) {
          stepIdx = nextIdx;
          render();
        }
      };
    });

    body.querySelectorAll("[data-ob-jump]").forEach((btn) => {
      btn.onclick = async () => {
        const [page, sub] = String(btn.dataset.obJump || "").split(":");
        await persistAndClose(dontShowAgain, true);
        if (page && ctx && typeof ctx.navigate === "function") {
          await ctx.navigate(page, sub || "");
          toast("已跳转到对应设置页，点顶栏「新人教程」可随时继续");
        }
      };
    });

    body.querySelectorAll("[data-ob-branding]").forEach((btn) => {
      btn.onclick = async () => {
        await persistAndClose(dontShowAgain, true);
        openBrandingStudioModal(() => {
          if (ctx && typeof ctx.renderPage === "function") ctx.renderPage();
        });
      };
    });
  };

  render();
  if (!dlg.open) dlg.showModal();
  dlg.onclick = (e) => {
    if (e.target === dlg) persistAndClose();
  };
  dlg.oncancel = (e) => {
    e.preventDefault();
    persistAndClose();
  };
}

export async function initOnboarding(ctx) {
  try {
    if (sessionStorage.getItem(SESSION_CLOSED_KEY) === "1") return;
  } catch {}
  const prefs = await loadOnboardingPrefs();
  state.onboardingStep = prefs.lastStep || 0;
  if (prefs.dismissed) return;
  // 若已有其他模态框打开（如用户已点开外观/桌面弹窗），不要抢占焦点
  const dlg = $("modal-dialog");
  if (dlg && dlg.open) return;
  await openOnboardingModal(ctx, { auto: true, prefs, initialStep: prefs.lastStep || 0 });
}
