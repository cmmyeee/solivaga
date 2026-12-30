PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS persons (
    person_id       TEXT PRIMARY KEY,
    platform        TEXT NOT NULL,
    platform_uid    TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    relationship    TEXT NOT NULL DEFAULT 'stranger',
    affinity        REAL NOT NULL DEFAULT 0.0,
    short_gist      TEXT NOT NULL DEFAULT '',
    profile_ref     TEXT NOT NULL,
    last_seen_at    INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    -- V2: 规范显示名（不被单次群名片覆盖污染）与历史数据标记
    canonical_name  TEXT NOT NULL DEFAULT '',
    legacy          INTEGER NOT NULL DEFAULT 0,
    -- 按群流保存的群名片（JSON object: stream_id -> card），不覆盖规范名/好友备注
    group_cards_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(platform, platform_uid)
);
CREATE INDEX IF NOT EXISTS idx_persons_last_seen ON persons(last_seen_at DESC);

CREATE TABLE IF NOT EXISTS chat_streams (
    stream_id       TEXT PRIMARY KEY,
    platform        TEXT NOT NULL,
    chat_type       TEXT NOT NULL,
    chat_name       TEXT NOT NULL DEFAULT '',
    enabled         INTEGER NOT NULL DEFAULT 1,
    vibe_summary    TEXT NOT NULL DEFAULT '',
    unread_count    INTEGER NOT NULL DEFAULT 0,
    last_msg_at     INTEGER NOT NULL DEFAULT 0,
    last_spoke_at   INTEGER NOT NULL DEFAULT 0,
    cooldown_until  INTEGER NOT NULL DEFAULT 0,
    config_json     TEXT NOT NULL DEFAULT '{}',
    -- 巡检/回合实际看过的位置（未读窗口游标），避免总是重复取最旧的一批消息
    last_checked_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS raw_messages (
    msg_id          TEXT PRIMARY KEY,
    stream_id       TEXT NOT NULL,
    person_id       TEXT NOT NULL,
    sender_name     TEXT NOT NULL DEFAULT '',
    is_self         INTEGER NOT NULL DEFAULT 0,
    is_at_bot       INTEGER NOT NULL DEFAULT 0,
    content_text    TEXT NOT NULL,
    raw_meta_json   TEXT NOT NULL DEFAULT '{}',
    consolidated    INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    -- 群消息的 message_seq：同一秒内多条时用它还原真实先后（NapCat 补发会把 time 全改成补发时刻）
    message_seq     INTEGER NOT NULL DEFAULT 0,
    -- 非空表示这行的时间不可信：off_<ts> = 断线后一次性补发的一批；proto = 事后向协议端补拉的单条
    batch_id        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_raw_stream_time ON raw_messages(stream_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_raw_consolidated ON raw_messages(consolidated, created_at ASC);

CREATE TABLE IF NOT EXISTS hot_episodes (
    episode_id       TEXT PRIMARY KEY,
    summary          TEXT NOT NULL,
    source_stream    TEXT NOT NULL,
    visibility_scope TEXT NOT NULL DEFAULT 'public_shared',
    participants     TEXT NOT NULL DEFAULT '[]',
    emotion_tag      TEXT NOT NULL DEFAULT 'neutral',
    importance       REAL NOT NULL DEFAULT 0.5,
    archived         INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hot_created ON hot_episodes(archived, created_at DESC);

CREATE TABLE IF NOT EXISTS memory_pointers (
    pointer_id       TEXT PRIMARY KEY,
    fuzzy_label      TEXT NOT NULL,
    keywords         TEXT NOT NULL DEFAULT '',
    file_ref         TEXT NOT NULL,
    source_stream    TEXT NOT NULL,
    visibility_scope TEXT NOT NULL DEFAULT 'public_shared',
    participants     TEXT NOT NULL DEFAULT '[]',
    importance       REAL NOT NULL DEFAULT 0.5,
    strength         REAL NOT NULL DEFAULT 1.0,
    open_count       INTEGER NOT NULL DEFAULT 0,
    event_date       TEXT NOT NULL,
    created_at       INTEGER NOT NULL,
    last_opened_at   INTEGER NOT NULL,
    -- 上一次遗忘衰减的基准时间（增量衰减，避免每轮拿已衰减值复利连乘）
    last_decayed_at  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pointers_strength ON memory_pointers(strength DESC, last_opened_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_pointers_fts USING fts5(
    pointer_id UNINDEXED,
    fuzzy_label,
    keywords,
    search_tokens
);

CREATE TABLE IF NOT EXISTS memory_edges (
    src_key         TEXT NOT NULL,
    dst_pointer_id  TEXT NOT NULL,
    weight          REAL NOT NULL DEFAULT 1.0,
    updated_at      INTEGER NOT NULL,
    PRIMARY KEY (src_key, dst_pointer_id)
);
CREATE INDEX IF NOT EXISTS idx_edges_src ON memory_edges(src_key, weight DESC);

CREATE TABLE IF NOT EXISTS expression_patterns (
    pattern_id      TEXT PRIMARY KEY,
    situation       TEXT NOT NULL,
    style_sample    TEXT NOT NULL,
    scope_stream_id TEXT NOT NULL DEFAULT 'GLOBAL',
    score           REAL NOT NULL DEFAULT 0.5,
    created_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS self_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    mood_valence    REAL NOT NULL DEFAULT 0.2,
    mood_arousal    REAL NOT NULL DEFAULT 0.4,
    energy          REAL NOT NULL DEFAULT 0.8,   -- 遗留列：精力维度已下线，代码不再读写，仅为旧库兼容保留
    mood_label      TEXT NOT NULL DEFAULT '平静',
    current_focus   TEXT NOT NULL DEFAULT '',
    inner_monologue TEXT NOT NULL DEFAULT '',
    paused_speaking INTEGER NOT NULL DEFAULT 0,
    updated_at      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS thought_traces (
    trace_id        TEXT PRIMARY KEY,
    stream_id       TEXT NOT NULL,
    trigger_type    TEXT NOT NULL,
    trigger_msg_id  TEXT NOT NULL DEFAULT '',   -- 真正触发这一轮的那条消息（不落库的话误判只能靠人工翻聊天记录）
    trigger_reason  TEXT NOT NULL DEFAULT '',   -- 判定依据：explicit_at / name_in_text->谁 / followup / poke …
    compressor_out  TEXT NOT NULL DEFAULT '',
    recalled_refs   TEXT NOT NULL DEFAULT '[]',
    used_refs       TEXT NOT NULL DEFAULT '[]',   -- 本轮真正被引用的注入项（recalled 里没用上的不算）
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    planner_out     TEXT NOT NULL DEFAULT '',
    expressor_out   TEXT NOT NULL DEFAULT '',
    decision        TEXT NOT NULL,
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_stream ON thought_traces(stream_id, created_at DESC);

CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    role              TEXT NOT NULL,
    provider_id       TEXT NOT NULL,
    model_name        TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    cached_tokens     INTEGER NOT NULL DEFAULT 0,
    latency_ms        INTEGER NOT NULL DEFAULT 0,
    ok                INTEGER NOT NULL DEFAULT 1,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_role_time ON llm_usage(role, created_at DESC);

-- L4: SelfNote (evolving self-narratives with bounded active pool + archiving)
CREATE TABLE IF NOT EXISTS self_notes (
    note_id         TEXT PRIMARY KEY,
    narrative       TEXT NOT NULL,
    weight          REAL NOT NULL DEFAULT 1.0,
    archived        INTEGER NOT NULL DEFAULT 0,
    source_stream   TEXT NOT NULL DEFAULT '',
    trigger_text    TEXT NOT NULL DEFAULT '',   -- 哪件事/哪个场景让我变了（没有证据的自我叙事等于自嗨）
    evidence_json   TEXT NOT NULL DEFAULT '[]', -- 可回溯的证据消息号
    used_count      INTEGER NOT NULL DEFAULT 0,   -- 被注入后真正在 thought/气泡里用上的次数
    origin_scope    TEXT NOT NULL DEFAULT '',     -- 这条自我认识从哪个窗口来（qq:private:x / qq:group:x / autonomy:），供隐私档位过滤
    last_used_at    INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_self_notes_active ON self_notes(archived, weight DESC, created_at DESC);

-- 模型自己选池的理由与证据：用于审计分池质量，不再把理由只留在一次工具回执里。
CREATE TABLE IF NOT EXISTS memory_routes (
    route_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id        TEXT NOT NULL DEFAULT '',
    pool            TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    content         TEXT NOT NULL DEFAULT '',
    source_stream   TEXT NOT NULL DEFAULT '',
    target_ref      TEXT NOT NULL DEFAULT '',
    evidence_json   TEXT NOT NULL DEFAULT '[]',
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_routes_time ON memory_routes(created_at DESC);

-- Source-bound experience diaries / watermark compaction checkpoints (1M-context rolling compaction)
CREATE TABLE IF NOT EXISTS context_diaries (
    diary_id            TEXT PRIMARY KEY,
    stream_id           TEXT NOT NULL,
    time_range_label    TEXT NOT NULL DEFAULT '',
    start_ts            INTEGER NOT NULL,
    end_ts              INTEGER NOT NULL,
    source_msg_ids_json TEXT NOT NULL DEFAULT '[]',
    source_count        INTEGER NOT NULL DEFAULT 0,
    original_tokens     INTEGER NOT NULL DEFAULT 0,
    diary_tokens        INTEGER NOT NULL DEFAULT 0,
    diary_text          TEXT NOT NULL,
    file_ref            TEXT NOT NULL DEFAULT '',
    model_name          TEXT NOT NULL DEFAULT '',
    created_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_diaries_stream_time ON context_diaries(stream_id, end_ts ASC);

-- ============================================================
-- Memory V2（2+1 正交架构）：身份映射 / 分槽事实 / 统一原子事件 / 线程水位线
-- 详见 docs/MEMORY_V2_SCHEMA_AND_FLOW.md
-- ============================================================

CREATE TABLE IF NOT EXISTS person_identities (
    identity_id     TEXT PRIMARY KEY,
    platform        TEXT NOT NULL,                    -- qq | web | system
    platform_uid    TEXT NOT NULL,                    -- 平台不可变 UID（禁存群名片或占位符）
    person_id       TEXT NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
    latest_nickname TEXT NOT NULL DEFAULT '',
    aliases_json    TEXT NOT NULL DEFAULT '[]',       -- 已清洗历史昵称（过滤纯数字UID/用户_xxxx）
    is_primary      INTEGER NOT NULL DEFAULT 1,
    last_seen_at    INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    UNIQUE(platform, platform_uid)
);
CREATE INDEX IF NOT EXISTS idx_identities_person ON person_identities(person_id);

CREATE TABLE IF NOT EXISTS person_facts (
    fact_id             TEXT PRIMARY KEY,
    person_id           TEXT NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
    category            TEXT NOT NULL
                        CHECK (category IN ('identity', 'preference', 'taboo', 'temporary_state', 'bot_meta', 'personality')),
    slot_key            TEXT NOT NULL,                -- 单值槽 nickname_for_bot；多值槽必须 diet_dislike:香菜
    content             TEXT NOT NULL,                -- 120字内单条清晰事实
    visibility          TEXT NOT NULL
                        CHECK (
                            visibility = 'global'
                            OR visibility = 'owner_only'
                            OR visibility LIKE 'stream:%'
                            OR visibility LIKE 'private:%'
                        ),
    source_stream       TEXT NOT NULL DEFAULT '',
    addressee_scope     TEXT NOT NULL DEFAULT '',     -- SELF | OTHER_BOT | PEER | bot:<pid>
    confidence          REAL NOT NULL DEFAULT 0.6,
    evidence_count      INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'tentative'
                        CHECK (status IN ('tentative', 'confirmed', 'superseded')),
    is_banter           INTEGER NOT NULL DEFAULT 0,   -- 1=起哄/反讽，禁升格或覆盖 confirmed
    valid_from          INTEGER NOT NULL,
    expires_at          INTEGER,                      -- NULL=长期；temporary_state 必须带 TTL
    superseded_by       TEXT,
    source_msg_ids_json TEXT NOT NULL DEFAULT '[]',
    legacy              INTEGER NOT NULL DEFAULT 0,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL
);
-- 同一人同一细粒度槽位 + 可见域最多一条 confirmed 活跃事实
CREATE UNIQUE INDEX IF NOT EXISTS idx_pfacts_confirmed_unique
    ON person_facts(person_id, category, slot_key, visibility)
    WHERE status = 'confirmed' AND legacy = 0;
CREATE INDEX IF NOT EXISTS idx_pfacts_lookup
    ON person_facts(person_id, status, category, visibility, legacy);
CREATE INDEX IF NOT EXISTS idx_pfacts_ttl
    ON person_facts(expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS memories (
    memory_id           TEXT PRIMARY KEY,
    summary             TEXT NOT NULL,                -- 120~180字完整无损摘要（时间+明确实体+因果结果）
    entities_json       TEXT NOT NULL DEFAULT '[]',
    keywords_aliases    TEXT NOT NULL DEFAULT '',     -- 口语同义钩子（秃头 没头发 剃光）
    category            TEXT NOT NULL DEFAULT 'episode'
                        CHECK (category IN ('episode', 'stream_lore', 'knowledge', 'self_reflection')),
    source_scope        TEXT NOT NULL DEFAULT 'chat'
                        CHECK (source_scope IN ('chat', 'private', 'autonomy', 'stream_lore', 'screen')),
    visibility          TEXT NOT NULL
                        CHECK (
                            visibility = 'global'
                            OR visibility = 'owner_only'
                            OR visibility LIKE 'stream:%'
                            OR visibility LIKE 'private:%'
                        ),
    stream_id           TEXT NOT NULL DEFAULT '',
    thread_id           TEXT NOT NULL DEFAULT '',
    parent_memory_id    TEXT,                         -- 硬上限分段落盘后接续的上一条 memory_id
    participants_json   TEXT NOT NULL DEFAULT '[]',
    addressee_ids_json  TEXT NOT NULL DEFAULT '[]',
    source_msg_ids_json TEXT NOT NULL DEFAULT '[]',
    raw_ref             TEXT NOT NULL DEFAULT '',
    importance          REAL NOT NULL DEFAULT 0.5,
    strength            REAL NOT NULL DEFAULT 1.0,
    recall_count        INTEGER NOT NULL DEFAULT 0,
    cited_count         INTEGER NOT NULL DEFAULT 0,   -- 真正被回复引用的次数（反馈强化信号）
    last_cited_at       INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'superseded', 'archived')),
    superseded_by       TEXT,
    legacy              INTEGER NOT NULL DEFAULT 0,
    event_ts            INTEGER NOT NULL,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    last_recalled_at    INTEGER NOT NULL,
    last_decayed_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_active_time
    ON memories(status, legacy, source_scope, event_ts DESC);
CREATE INDEX IF NOT EXISTS idx_memories_thread
    ON memories(stream_id, thread_id, status, event_ts DESC);
CREATE INDEX IF NOT EXISTS idx_memories_scope_vis
    ON memories(status, legacy, visibility, created_at DESC);

-- V3: 可选向量索引。单文件 SQLite 内保存 float16 归一化向量；模型切换按 model_id 区分。
-- memory_id 不是强外键：允许软归档先清向量、审计恢复时再重建，同时避免旧库 foreign_keys 设置差异。
CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id   TEXT PRIMARY KEY,
    model_id    TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mem_emb_model ON memory_embeddings(model_id);

-- 检索索引 A：预分词 + 三列权重 BM25（长摘要不会把别名截断掉）
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    memory_id UNINDEXED,
    search_tokens,
    entity_tokens,
    alias_tokens,
    tokenize = 'unicode61'
);

-- 检索索引 B：trigram 子串精确兜底
CREATE VIRTUAL TABLE IF NOT EXISTS memories_trigram_fts USING fts5(
    memory_id UNINDEXED,
    summary,
    keywords_aliases,
    tokenize = 'trigram'
);

CREATE TABLE IF NOT EXISTS consolidation_checkpoints (
    stream_id               TEXT PRIMARY KEY,
    last_consolidated_ts    INTEGER NOT NULL DEFAULT 0,
    last_consolidated_id    TEXT NOT NULL DEFAULT '',
    updated_at              INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS thread_watermarks (
    stream_id               TEXT NOT NULL,
    thread_id               TEXT NOT NULL,
    root_msg_id             TEXT NOT NULL,
    last_msg_id             TEXT NOT NULL,
    last_memory_id          TEXT,
    first_msg_ts            INTEGER NOT NULL,
    last_msg_ts             INTEGER NOT NULL,
    pending_count           INTEGER NOT NULL DEFAULT 0,
    pending_msg_ids_json    TEXT NOT NULL DEFAULT '[]',
    state                   TEXT NOT NULL DEFAULT 'open'
                            CHECK (state IN ('open', 'closed')),
    updated_at              INTEGER NOT NULL,
    PRIMARY KEY (stream_id, thread_id)
);
CREATE INDEX IF NOT EXISTS idx_tw_open ON thread_watermarks(state, last_msg_ts ASC);

-- 社交预测误差闭环：我每说一句话，3 分钟后由真实人类的后续消息给它打分（零 LLM、确定性）。
-- 这张表是「我以为说得好 / 实际翻车了」的客观证据来源，喂给睡眠复盘优先挑高误差回合。
CREATE TABLE IF NOT EXISTS turn_outcomes (
    trace_id         TEXT PRIMARY KEY,
    stream_id        TEXT NOT NULL,
    target_person_id TEXT NOT NULL DEFAULT '',
    trigger_type     TEXT NOT NULL DEFAULT '',
    outcome_score    REAL NOT NULL DEFAULT 0.0,
    outcome_label    TEXT NOT NULL DEFAULT 'neutral',
    signals_json     TEXT NOT NULL DEFAULT '[]',
    followup_count   INTEGER NOT NULL DEFAULT 0,
    used_refs_json   TEXT NOT NULL DEFAULT '[]',
    evaluated_at     INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_turn_outcomes_stream_ts ON turn_outcomes(stream_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_turn_outcomes_person_ts ON turn_outcomes(target_person_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_turn_outcomes_score ON turn_outcomes(outcome_score, created_at DESC);

-- 轻量关系态：每个人的「当前窗口」亲疏/摩擦，喂给 <context> 里的【认得的人】行尾。
-- 严格按 (person_id, stream_id) 隔离：私聊里积累的 warmth 绝不跨进群聊窗口，
-- 所以主键必须是这两列的组合，查询也必须两边都带上。
CREATE TABLE IF NOT EXISTS person_rel_state (
    person_id            TEXT NOT NULL,
    stream_id            TEXT NOT NULL,
    warmth               REAL NOT NULL DEFAULT 0.0,
    friction             REAL NOT NULL DEFAULT 0.0,
    stance_hint          TEXT NOT NULL DEFAULT '',
    recent_turns         INTEGER NOT NULL DEFAULT 0,
    last_outcome_label   TEXT NOT NULL DEFAULT 'neutral',
    last_interaction_at  INTEGER NOT NULL DEFAULT 0,
    updated_at           INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (person_id, stream_id)
);
CREATE INDEX IF NOT EXISTS idx_person_rel_stream ON person_rel_state(stream_id, updated_at DESC);

-- ============================================================
-- Multi-Platform Channels (Solivaga v1): 外发审阅箱 & 通道游标/限流状态
-- ============================================================

CREATE TABLE IF NOT EXISTS channel_outbox (
    draft_id         TEXT PRIMARY KEY,
    platform         TEXT NOT NULL,
    stream_id        TEXT NOT NULL,
    chat_type        TEXT NOT NULL DEFAULT 'public_thread',
    target_meta_json TEXT NOT NULL DEFAULT '{}',
    draft_text       TEXT NOT NULL,
    edited_text      TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'sent', 'discarded', 'failed')),
    error            TEXT NOT NULL DEFAULT '',
    external_msg_id  TEXT NOT NULL DEFAULT '',
    trace_id         TEXT NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    sent_at          INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outbox_status_ts ON channel_outbox(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_outbox_platform_ts ON channel_outbox(platform, created_at DESC);

CREATE TABLE IF NOT EXISTS channel_kv_state (
    platform         TEXT NOT NULL,
    state_key        TEXT NOT NULL,
    state_value      TEXT NOT NULL DEFAULT '',
    updated_at       INTEGER NOT NULL,
    PRIMARY KEY (platform, state_key)
);

-- ============================================================
-- Phase 2 (Solivaga v1.2): 受控 PR 成长提案箱 & SKILL.md 软技能效果追踪
-- ============================================================

CREATE TABLE IF NOT EXISTS growth_proposals (
    proposal_id      TEXT PRIMARY KEY,
    kind             TEXT NOT NULL
                     CHECK (kind IN ('self_belief', 'skill_create', 'skill_update')),
    title            TEXT NOT NULL,
    summary          TEXT NOT NULL DEFAULT '',
    payload_json     TEXT NOT NULL DEFAULT '{}',
    evidence_json    TEXT NOT NULL DEFAULT '[]',
    evidence_count   INTEGER NOT NULL DEFAULT 0,
    evidence_days    INTEGER NOT NULL DEFAULT 0,
    critic_verdict   TEXT NOT NULL DEFAULT 'skipped'
                     CHECK (critic_verdict IN ('passed', 'rejected', 'skipped')),
    critic_notes     TEXT NOT NULL DEFAULT '',
    critic_risk      TEXT NOT NULL DEFAULT 'low',
    source           TEXT NOT NULL DEFAULT 'sleep_curator',
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'rejected', 'auto_rejected')),
    reject_reason    TEXT NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    decided_at       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_growth_proposals_status ON growth_proposals(status, created_at DESC);

CREATE TABLE IF NOT EXISTS skill_stats (
    skill_id         TEXT PRIMARY KEY,
    load_count       INTEGER NOT NULL DEFAULT 0,
    helpful_count    INTEGER NOT NULL DEFAULT 0,
    correction_count INTEGER NOT NULL DEFAULT 0,
    last_used_at     INTEGER NOT NULL DEFAULT 0,
    updated_at       INTEGER NOT NULL DEFAULT 0
);
