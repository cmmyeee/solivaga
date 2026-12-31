from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

logger = logging.getLogger(__name__)


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[a-zA-Z0-9_+#.-]{2,32}")
# 高频虚词/代词/口语泛词单字：收录进 unigram 只会给 BM25 灌噪声（如"这说的什么话"按单字"什"误命中群友"什"）
_STOP_CJK_CHARS = set(
    "的是在了我和你他她它这那有也就都不说去来看着过吗呢吧啊嘛呀么把被给让对从到为与及很太真更还"
    "什话事情种用样啥咋搞弄干做要会能想得哪怎哦嗯哈"
)
# FTS5 语法字符：留在词里会让 MATCH 直接抛 syntax error（如 C++ / AI:test / http://）
_FTS_UNSAFE_RE = re.compile(r'["\:\*\^\(\)\-\+/\\\?\|\{\}\[\]<>~]+')
MAX_SEARCH_TOKENS = 160


def to_search_tokens(text: str) -> str:
    """Zero-dependency CJK+ASCII tokenizer for FTS5 (unicode61) storage and query building.

    Granularity (all of them are stored in the same column, BM25 IDF does the weighting):
      1. ASCII identifiers / numbers  (`praxis-1`, `5070`, `botname`);
      2. contiguous CJK 2-gram sliding windows (`猪脚饭店` -> `猪脚`/`脚饭`/`饭店`);
      3. the whole CJK run when it is 2~6 chars (`猪脚饭店` itself);
      4. informative single CJK chars, minus the stop-char set — this is what rescues
         one-character colloquial recall (`秃`, `抠`).
    """
    if not text:
        return ""
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        if t and t not in seen:
            seen.add(t)
            tokens.append(t)

    for w in _ASCII_WORD_RE.findall(text):
        _add(w)
    for run in _CJK_RUN_RE.findall(text):
        if 2 <= len(run) <= 6:
            _add(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                _add(run[i : i + 2])
        for ch in run:
            if ch not in _STOP_CJK_CHARS:
                _add(ch)
    return " ".join(tokens[:MAX_SEARCH_TOKENS])


def escape_fts_token(tok: str) -> str:
    """Strip FTS5 syntax characters and wrap in double quotes. Empty string means "skip me"."""
    clean = _FTS_UNSAFE_RE.sub("", str(tok or "")).strip()
    if not clean:
        return ""
    return '"' + clean.replace('"', '""') + '"'


def build_fts_queries(text: str) -> tuple[str, str]:
    """Return `(and_query, or_query)`, both safely escaped for `MATCH ?`.

    AND is the precision track (all >=2-char terms must appear), OR is the recall track
    (any term, including the single-char ones). Callers run AND first with a bigger boost.
    """
    raw_toks = [t for t in to_search_tokens(text).split() if t]
    multi = [escape_fts_token(t) for t in raw_toks if len(t) >= 2]
    all_esc = [escape_fts_token(t) for t in raw_toks]
    multi = [x for x in multi if x][:6]
    all_esc = [x for x in all_esc if x][:16]
    and_q = " AND ".join(multi) if len(multi) >= 2 else (multi[0] if multi else "")
    or_q = " OR ".join(all_esc)
    return and_q, or_q


def to_fts_query(query: str) -> str:
    """Safely convert user/context text into an OR-joined FTS5 MATCH query."""
    toks = to_search_tokens(query).split()
    if not toks:
        return ""
    escaped = [escape_fts_token(t) for t in toks[:16]]
    escaped = [e for e in escaped if e]
    if not escaped:
        return ""
    return " OR ".join(escaped)


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        # 事务持有者：只有持有 BEGIN IMMEDIATE 的那个 task 能绕过写锁直接写，
        # 其他 task 仍然排队，绝不会把语句混进别人的事务里。
        self._tx_owner: asyncio.Task[Any] | None = None
        self._tx_depth = 0
        self._tx_failed = False
        # Async callbacks registered inside a write transaction (e.g. best-effort
        # vector index sync). They run only after COMMIT and after the write lock
        # is released; rollback discards them.
        self._after_commit: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []

    @property
    def in_transaction(self) -> bool:
        return self._tx_owner is not None

    def queue_after_commit(self, callback: Any, *args: Any, **kwargs: Any) -> None:
        self._after_commit.append((callback, args, kwargs))

    async def connect(self) -> None:
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path, timeout=30.0)
        conn.row_factory = aiosqlite.Row
        # WAL + busy_timeout: the console, the background loops and ad-hoc maintenance scripts
        # (e.g. a DSH task, or a manual sqlite3 session) all touch this file at the same time.
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA busy_timeout=15000")
        await conn.execute("PRAGMA synchronous=NORMAL")
        schema_sql = (Path(__file__).resolve().parent / "schema.sql").read_text(encoding="utf-8")
        await conn.executescript(schema_sql)
        # Source-review cursor per consumer/scope/trace (idempotent for live DBs).
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS reflection_cursors (
                   consumer TEXT NOT NULL,
                   scope TEXT NOT NULL,
                   trace_id TEXT NOT NULL,
                   outcome_label TEXT NOT NULL DEFAULT '',
                   evidence_watermark INTEGER NOT NULL DEFAULT 0,
                   reviewed_at INTEGER NOT NULL DEFAULT 0,
                   PRIMARY KEY (consumer, scope, trace_id)
               )"""
        )
        cur = await conn.execute("PRAGMA table_info(llm_usage)")
        usage_cols = {str(r[1]) for r in await cur.fetchall()}
        if "cached_tokens" not in usage_cols:
            await conn.execute("ALTER TABLE llm_usage ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")

        # Incremental forgetting baseline (fixes the compound-decay bug that crushed pointers to 0.05).
        cur = await conn.execute("PRAGMA table_info(memory_pointers)")
        ptr_cols = {str(r[1]) for r in await cur.fetchall()}
        if "last_decayed_at" not in ptr_cols:
            await conn.execute("ALTER TABLE memory_pointers ADD COLUMN last_decayed_at INTEGER NOT NULL DEFAULT 0")
        # Legacy rows: treat last_opened_at as the decay baseline so no double-counted history is applied.
        await conn.execute(
            "UPDATE memory_pointers SET last_decayed_at = last_opened_at WHERE last_decayed_at = 0"
        )

        # Unread-window cursor (fixes periodic checks re-reading the oldest batch forever).
        cur = await conn.execute("PRAGMA table_info(chat_streams)")
        stream_cols = {str(r[1]) for r in await cur.fetchall()}
        if "last_checked_at" not in stream_cols:
            await conn.execute(
                "ALTER TABLE chat_streams ADD COLUMN last_checked_at INTEGER NOT NULL DEFAULT 0"
            )
        cols_sn = [str(r[1]) for r in await (await conn.execute("PRAGMA table_info(self_notes)")).fetchall()]
        if "trigger_text" not in cols_sn:
            await conn.execute("ALTER TABLE self_notes ADD COLUMN trigger_text TEXT NOT NULL DEFAULT ''")
        if "evidence_json" not in cols_sn:
            await conn.execute("ALTER TABLE self_notes ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '[]'")
        if "used_count" not in cols_sn:
            await conn.execute("ALTER TABLE self_notes ADD COLUMN used_count INTEGER NOT NULL DEFAULT 0")
        if "origin_scope" not in cols_sn:
            await conn.execute("ALTER TABLE self_notes ADD COLUMN origin_scope TEXT NOT NULL DEFAULT ''")
        if "last_used_at" not in cols_sn:
            await conn.execute("ALTER TABLE self_notes ADD COLUMN last_used_at INTEGER NOT NULL DEFAULT 0")
        # 反馈强化：被真正引用过的事件单独计数，用于放缓衰减与淘汰判断。
        mem_cols = [str(r[1]) for r in await (await conn.execute("PRAGMA table_info(memories)")).fetchall()]
        if "cited_count" not in mem_cols:
            await conn.execute("ALTER TABLE memories ADD COLUMN cited_count INTEGER NOT NULL DEFAULT 0")
        if "last_cited_at" not in mem_cols:
            await conn.execute("ALTER TABLE memories ADD COLUMN last_cited_at INTEGER NOT NULL DEFAULT 0")
        # 回执要与注入分离：recalled_refs 是给了哪些，used_refs 是真用了哪些。
        tr_cols = [str(r[1]) for r in await (await conn.execute("PRAGMA table_info(thought_traces)")).fetchall()]
        if tr_cols and "used_refs" not in tr_cols:
            await conn.execute("ALTER TABLE thought_traces ADD COLUMN used_refs TEXT NOT NULL DEFAULT '[]'")
        # 触发来源要能回查：哪条消息、凭什么判成「在叫我」——否则误判永远只能靠人工翻聊天记录。
        if tr_cols and "trigger_msg_id" not in tr_cols:
            await conn.execute("ALTER TABLE thought_traces ADD COLUMN trigger_msg_id TEXT NOT NULL DEFAULT ''")
        if tr_cols and "trigger_reason" not in tr_cols:
            await conn.execute("ALTER TABLE thought_traces ADD COLUMN trigger_reason TEXT NOT NULL DEFAULT ''")

        # 断线补发的时间修正：NapCat 重连会把离线期间的消息一次性推上来，并把每条 time 全改成
        # 补发那一刻——于是"一整个上午的对话"在库里变成"同一秒的 27 条"。原始时间只存在于 QQ
        # 本地库里（SQLCipher 加密，不可读），协议侧 get_msg / get_*_msg_history 也只会返回
        # 查询时刻（已实测），所以时间还原不了；能做的是把这一批显式标出来，别让它冒充"刚刚"。
        raw_cols = [str(r[1]) for r in await (await conn.execute("PRAGMA table_info(raw_messages)")).fetchall()]
        if raw_cols and "message_seq" not in raw_cols:
            await conn.execute("ALTER TABLE raw_messages ADD COLUMN message_seq INTEGER NOT NULL DEFAULT 0")
            # 老行从原始 payload 里回填，同一秒内排序才有真依据
            await conn.execute(
                "UPDATE raw_messages SET message_seq = "
                "COALESCE(CAST(json_extract(raw_meta_json, '$.message_seq') AS INTEGER), 0)"
            )
        if raw_cols and "batch_id" not in raw_cols:
            await conn.execute("ALTER TABLE raw_messages ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_stream_seq "
            "ON raw_messages(stream_id, created_at DESC, message_seq DESC)"
        )
        await self._migrate_offline_bursts(conn)
        await self._migrate_memory_v2(conn)
        await self._migrate_person_facts_personality(conn)
        await conn.commit()
        self._conn = conn

    async def _migrate_person_facts_personality(self, conn: aiosqlite.Connection) -> None:
        """给 person_facts.category 的 CHECK 加上 personality（老库用重建表的方式，数据一条不丢）。"""
        # 上次重建如果中断在 RENAME 与 INSERT 之间，现场是「_v1_tmp 有数据、正式表根本不存在」：
        # 必须**先**把残局收拾掉，否则下面的 ddl 检查会因为"表不存在"直接 return，
        # 结果是所有人物事实看起来凭空消失（线上真出过一次这种形态）。
        tmp_row = await (await conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='person_facts_v1_tmp'"
        )).fetchone()
        if tmp_row:
            main_row = await (await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='person_facts'"
            )).fetchone()
            n_new = 0
            if main_row:
                n_new = int((await (await conn.execute("SELECT COUNT(*) FROM person_facts")).fetchone())[0] or 0)
            n_tmp = int((await (await conn.execute("SELECT COUNT(*) FROM person_facts_v1_tmp")).fetchone())[0] or 0)
            if n_tmp and n_new < n_tmp:
                if main_row:
                    await conn.execute("DROP TABLE person_facts")
                await conn.execute("ALTER TABLE person_facts_v1_tmp RENAME TO person_facts")
            else:
                await conn.execute("DROP TABLE person_facts_v1_tmp")
        row = await (await conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='person_facts'"
        )).fetchone()
        ddl = str(row[0] if row else "")
        if not ddl or "personality" in ddl:
            return
        cols = [str(r[1]) for r in await (await conn.execute("PRAGMA table_info(person_facts)")).fetchall()]
        # 先记下这张表现有的索引：RENAME 会把索引跟着挪到 *_v1_tmp 上，名字被占用后
        # schema.sql 里的 CREATE ... IF NOT EXISTS 就成了空操作，DROP TABLE 时索引一起消失。
        idx_rows = await (
            await conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='person_facts' AND sql IS NOT NULL"
            )
        ).fetchall()
        idx_ddl = [str(r[1]) for r in idx_rows if str(r[0])]
        for r in idx_rows:
            await conn.execute(f'DROP INDEX IF EXISTS "{str(r[0])}"')
        await conn.execute("ALTER TABLE person_facts RENAME TO person_facts_v1_tmp")
        await conn.execute(
            """
            CREATE TABLE person_facts (
                fact_id             TEXT PRIMARY KEY,
                person_id           TEXT NOT NULL REFERENCES persons(person_id) ON DELETE CASCADE,
                category            TEXT NOT NULL
                                    CHECK (category IN ('identity', 'preference', 'taboo', 'temporary_state', 'bot_meta', 'personality')),
                slot_key            TEXT NOT NULL,
                content             TEXT NOT NULL,
                visibility          TEXT NOT NULL
                                    CHECK (
                                        visibility = 'global'
                                        OR visibility = 'owner_only'
                                        OR visibility LIKE 'stream:%'
                                        OR visibility LIKE 'private:%'
                                    ),
                source_stream       TEXT NOT NULL DEFAULT '',
                addressee_scope     TEXT NOT NULL DEFAULT '',
                confidence          REAL NOT NULL DEFAULT 0.6,
                evidence_count      INTEGER NOT NULL DEFAULT 1,
                status              TEXT NOT NULL DEFAULT 'tentative'
                                    CHECK (status IN ('tentative', 'confirmed', 'superseded')),
                is_banter           INTEGER NOT NULL DEFAULT 0,
                valid_from          INTEGER NOT NULL,
                expires_at          INTEGER,
                superseded_by       TEXT,
                source_msg_ids_json TEXT NOT NULL DEFAULT '[]',
                legacy              INTEGER NOT NULL DEFAULT 0,
                created_at          INTEGER NOT NULL,
                updated_at          INTEGER NOT NULL
            )
            """
        )
        col_list = ", ".join(cols)
        await conn.execute(f"INSERT INTO person_facts ({col_list}) SELECT {col_list} FROM person_facts_v1_tmp")
        await conn.execute("DROP TABLE person_facts_v1_tmp")
        await conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_pfacts_confirmed_unique "
            "ON person_facts(person_id, category, slot_key, visibility) "
            "WHERE status = 'confirmed' AND legacy = 0"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pfacts_lookup "
            "ON person_facts(person_id, status, category, visibility, legacy)"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pfacts_ttl "
            "ON person_facts(expires_at) WHERE expires_at IS NOT NULL"
        )
        await conn.commit()
        # 兜底：schema.sql 已重建过一次索引，这里再确认一遍（老库的索引可能带别的名字/条件）
        for ddl in idx_ddl:
            try:
                await conn.execute(ddl)
            except Exception:
                pass

    async def _migrate_offline_bursts(
        self, conn: aiosqlite.Connection, *, min_count: int = 5, gap_ms: int = 60_000
    ) -> int:
        """把历史上「同一秒成簇、且之前安静了 ≥1 分钟」的消息标成断线补发（幂等）。

        真实打字不可能一秒 5 条，而断线补发必然是同一秒一簇；再用"前面安静了至少 60 秒"
        排除群里真在抢刷的场景。标错的代价只是提示词里多一句说明，标漏的代价是模型把
        昨天的事当成刚刚发生，所以宁可宽松一点。
        """
        rows = await (
            await conn.execute(
                "SELECT stream_id, created_at, COUNT(*) c FROM raw_messages "
                "WHERE batch_id = '' GROUP BY stream_id, created_at HAVING c >= ?",
                (max(2, int(min_count)),),
            )
        ).fetchall()
        tagged = 0
        for r in rows:
            sid, ts, cnt = str(r[0]), int(r[1]), int(r[2])
            prev = await (
                await conn.execute(
                    "SELECT MAX(created_at) FROM raw_messages WHERE stream_id = ? AND created_at < ?",
                    (sid, ts),
                )
            ).fetchone()
            prev_ts = int((prev or [0])[0] or 0)
            if prev_ts and ts - prev_ts < gap_ms:
                continue
            await conn.execute(
                "UPDATE raw_messages SET batch_id = ? WHERE stream_id = ? AND created_at = ? AND batch_id = ''",
                (f"off_{ts}", sid, ts),
            )
            tagged += 1
        return tagged

    async def _migrate_memory_v2(self, conn: aiosqlite.Connection) -> None:
        """Idempotent V1 -> V2 migration. Never promotes legacy rows into the active pool."""
        # persons gains the V2 canonical-name / legacy marker columns without losing the V1
        # (platform, platform_uid, display_name) contract that every existing caller relies on.
        cur = await conn.execute("PRAGMA table_info(persons)")
        person_cols = {str(r[1]) for r in await cur.fetchall()}
        if "canonical_name" not in person_cols:
            await conn.execute("ALTER TABLE persons ADD COLUMN canonical_name TEXT NOT NULL DEFAULT ''")
        if "legacy" not in person_cols:
            await conn.execute("ALTER TABLE persons ADD COLUMN legacy INTEGER NOT NULL DEFAULT 0")
        if "group_cards_json" not in person_cols:
            await conn.execute("ALTER TABLE persons ADD COLUMN group_cards_json TEXT NOT NULL DEFAULT '{}'")
        await conn.execute(
            "UPDATE persons SET canonical_name = display_name WHERE canonical_name = ''"
        )

        # personas -> identities backfill (same person must never split again on a nickname change)
        cur = await conn.execute("SELECT COUNT(*) FROM persons")
        persons_count = int((await cur.fetchone())[0] or 0)
        cur = await conn.execute("SELECT COUNT(*) FROM person_identities")
        identities_count = int((await cur.fetchone())[0] or 0)
        if persons_count and not identities_count:
            rows = await (await conn.execute("SELECT * FROM persons")).fetchall()
            await conn.executemany(
                """
                INSERT OR IGNORE INTO person_identities (
                    identity_id, platform, platform_uid, person_id, latest_nickname,
                    aliases_json, is_primary, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                [
                    (
                        f"id_{r['person_id']}",
                        str(r["platform"] or "qq"),
                        str(r["platform_uid"] or ""),
                        str(r["person_id"]),
                        str(r["display_name"] or ""),
                        str(r["aliases_json"] or "[]"),
                        int(r["last_seen_at"] or 0),
                        int(r["updated_at"] or 0),
                    )
                    for r in rows
                ],
            )

        # V1 hot_episodes / memory_pointers -> `memories` as audit-only archive rows.
        # `legacy=1, status='archived'` keeps them out of every active recall path and out of FTS5.
        now = int(time.time() * 1000)
        hot_rows = await (
            await conn.execute(
                "SELECT episode_id, summary, source_stream, visibility_scope, participants, importance, created_at FROM hot_episodes"
            )
        ).fetchall()
        await conn.executemany(
            """
            INSERT OR IGNORE INTO memories (
                memory_id, summary, entities_json, keywords_aliases, category, source_scope,
                visibility, stream_id, thread_id, parent_memory_id, participants_json,
                addressee_ids_json, source_msg_ids_json, raw_ref, importance, strength,
                recall_count, status, superseded_by, legacy, event_ts, created_at,
                updated_at, last_recalled_at, last_decayed_at
            ) VALUES (?, ?, '[]', '', 'episode', 'chat', ?, ?, 'legacy_v1', NULL, ?, '[]', '[]',
                      '', ?, 1.0, 0, 'archived', NULL, 1, ?, ?, ?, ?, ?)
            """,
            [
                (
                    str(r["episode_id"]),
                    str(r["summary"] or "")[:500],
                    _legacy_visibility(str(r["visibility_scope"] or ""), str(r["source_stream"] or "")),
                    str(r["source_stream"] or ""),
                    str(r["participants"] or "[]"),
                    max(0.0, min(1.0, float(r["importance"] or 0.5))),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                )
                for r in hot_rows
            ],
        )
        ptr_rows = await (
            await conn.execute(
                "SELECT pointer_id, fuzzy_label, keywords, source_stream, visibility_scope, participants, importance, created_at FROM memory_pointers"
            )
        ).fetchall()
        await conn.executemany(
            """
            INSERT OR IGNORE INTO memories (
                memory_id, summary, entities_json, keywords_aliases, category, source_scope,
                visibility, stream_id, thread_id, parent_memory_id, participants_json,
                addressee_ids_json, source_msg_ids_json, raw_ref, importance, strength,
                recall_count, status, superseded_by, legacy, event_ts, created_at,
                updated_at, last_recalled_at, last_decayed_at
            ) VALUES (?, ?, '[]', ?, 'episode', 'chat', ?, ?, 'legacy_v1', NULL, ?, '[]', '[]',
                      '', ?, 1.0, 0, 'archived', NULL, 1, ?, ?, ?, ?, ?)
            """,
            [
                (
                    str(r["pointer_id"]),
                    str(r["fuzzy_label"] or "")[:500],
                    str(r["keywords"] or ""),
                    _legacy_visibility(str(r["visibility_scope"] or ""), str(r["source_stream"] or "")),
                    str(r["source_stream"] or ""),
                    str(r["participants"] or "[]"),
                    max(0.0, min(1.0, float(r["importance"] or 0.5))),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                    int(r["created_at"] or now),
                )
                for r in ptr_rows
            ],
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    def _owns_transaction(self) -> bool:
        return self._tx_owner is not None and self._tx_owner is asyncio.current_task()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """`BEGIN IMMEDIATE ... COMMIT/ROLLBACK` under the write lock.

        Inside the block the owning task may keep calling `execute()`/`executemany()`/
        `fetchall()`; those calls run on the same connection without re-taking the lock and
        without committing, so the whole block is one atomic unit. Other tasks block on the
        lock, which is exactly what we want for watermark + memory + consolidated-flag writes.
        """
        if self._owns_transaction():
            # Nested use by the same task: just widen the scope, the outer block commits.
            self._tx_depth += 1
            try:
                yield self.conn
            except BaseException:
                # 内层失败哪怕被外层 try/except 吞掉，也要让最外层拒绝 COMMIT
                self._tx_failed = True
                raise
            finally:
                self._tx_depth -= 1
            return
        async with self._write_lock:
            self._tx_owner = asyncio.current_task()
            self._tx_depth = 1
            self._tx_failed = False
            try:
                await self.conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                self._tx_owner = None
                self._tx_depth = 0
                raise
            try:
                yield self.conn
            except BaseException:
                self._tx_owner = None
                self._tx_depth = 0
                self._after_commit.clear()
                try:
                    await self.conn.rollback()
                except Exception:
                    pass
                raise
            else:
                self._tx_owner = None
                self._tx_depth = 0
                if self._tx_failed:
                    # 内层事务失败了但异常被外层吞了：绝不能把半截写入提交上去
                    self._tx_failed = False
                    self._after_commit.clear()
                    try:
                        await self.conn.rollback()
                    except Exception:
                        pass
                    raise RuntimeError("事务内有嵌套事务失败且异常被吞掉，已整体回滚")
                await self.conn.commit()
                callbacks = self._after_commit
                self._after_commit = []
        for callback, args, kwargs in callbacks:
            try:
                result = callback(*args, **kwargs)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.debug("after-commit callback failed", exc_info=True)

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Cursor:
        if self._owns_transaction():
            return await self.conn.execute(sql, params)
        async with self._write_lock:
            cur = await self.conn.execute(sql, params)
            await self.conn.commit()
            return cur

    async def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> None:
        if not seq:
            return
        if self._owns_transaction():
            await self.conn.executemany(sql, seq)
            return
        async with self._write_lock:
            await self.conn.executemany(sql, seq)
            await self.conn.commit()

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if self._owns_transaction():
            cur = await self.conn.execute(sql, params)
            row = await cur.fetchone()
            return dict(row) if row is not None else None
        async with self._write_lock:
            cur = await self.conn.execute(sql, params)
            row = await cur.fetchone()
            return dict(row) if row is not None else None

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self._owns_transaction():
            cur = await self.conn.execute(sql, params)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]
        async with self._write_lock:
            cur = await self.conn.execute(sql, params)
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def _wait_for_open_tx(self) -> None:
        """别人开着事务时等它提交再读，避免读到会被回滚的中间态。

        同一条 connection 上 WAL 不提供快照隔离，`fetchall` 会看见其他 task 尚未 COMMIT 的行。
        事务本身只包住 SQL 写（LLM 调用都在事务外），所以这里的等待是毫秒级的。
        """
        if self._tx_owner is None or self._owns_transaction():
            return
        async with self._write_lock:
            return


def _legacy_visibility(scope: str, source_stream: str) -> str:
    """Map a V1 visibility_scope onto the V2 explicit enum (archive rows only)."""
    sid = (source_stream or "").strip()
    if scope == "private_confidential":
        return f"stream:{sid}" if sid else "owner_only"
    if scope == "group_context":
        return f"stream:{sid}" if sid else "global"
    return "global"
