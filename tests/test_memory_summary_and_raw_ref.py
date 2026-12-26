from __future__ import annotations

import asyncio
from pathlib import Path

from app.config import ConfigManager
from app.db.sqlite import Database
from app.memory.indexer import MAX_MEMORY_SUMMARY_CHARS, MemoryIndexer, clip_memory_summary
from app.memory.person_store import PersonStore
from app.memory.vault import MemoryVault
from app.plugins.memory_tools import register_memory_tools
from app.plugins.registry import ToolContext, ToolRegistry


def test_clip_memory_summary_preserves_full_text_and_respects_boundaries() -> None:
    sample = (
        "DeepSeek V4.1-Flash-1214 发布：DeepSeek 于 2026-12-14 将 V4.1 Flash 更新到 V4.1-Flash-1214 版本："
        "通过英伟达 GPU 和昇腾 950DT 联合训练，重点强化 Agent 长程任务与操作电脑能力（授权后可后台操作电脑、读取屏幕执行任务），"
        "靠并行工具调用减少等待；官方称整体性能媲美数倍参数规模的开源模型，但承认与海外顶尖模型仍有差距；"
        "API 调用方式与价格不变，仍用 deepseek-flash 即可访问最新版本。"
    )
    assert len(sample) > 220
    assert clip_memory_summary(sample, MAX_MEMORY_SUMMARY_CHARS) == sample

    # Over-limit Chinese text prefers clipping at a sentence boundary rather than mid-sentence.
    multi_sent = "第一句交代背景事实。" + ("第二句展开核心细节与数据支撑。" * 5) + "最后一句尾巴被截掉。"
    clipped = clip_memory_summary(multi_sent, 60)
    assert len(clipped) <= 60
    assert clipped.endswith("。")

    # Over-limit ASCII text without punctuation must not chop mid-word ("Gemini" -> never "Gemi…").
    ascii_text = "benchmark score surpasses GeminiProUltraModelVersionFour on terminal suites"
    clipped_ascii = clip_memory_summary(ascii_text, 34)
    assert len(clipped_ascii) <= 34
    assert "Gemi…" not in clipped_ascii
    assert clipped_ascii.endswith("…")


def test_verified_fact_save_keeps_long_summary_and_links_raw_ref(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = ConfigManager(tmp_path / "config")
        db = Database(tmp_path / "brain.sqlite")
        await db.connect()
        try:
            vault = MemoryVault(tmp_path / "memory")
            indexer = MemoryIndexer(db)
            persons = PersonStore(db, vault)
            registry = ToolRegistry()
            register_memory_tools(
                registry,
                config=cfg,
                vault=vault,
                indexer=indexer,
                persons=persons,
            )

            fact = (
                "DeepSeek 于 2026-12-14 将 V4.1 Flash 更新到 V4.1-Flash-1214 版本："
                "通过英伟达 GPU 和昇腾 950DT 联合训练，重点强化 Agent 长程任务与操作电脑能力"
                "（授权后可后台操作电脑、读取屏幕执行任务），靠并行工具调用减少等待；"
                "官方称整体性能媲美数倍参数规模的开源模型，但承认与海外顶尖模型仍有差距；"
                "API 调用方式与价格不变，仍用 deepseek-flash 即可访问最新版本。"
            )
            ctx = ToolContext(
                stream_id="autonomy:self",
                platform="system",
                chat_type="autonomy",
                sender_uid="self",
                person_id="",
                is_owner=True,
            )
            res = await registry.execute(
                "verified_fact_save",
                {
                    "topic": "DeepSeek V4.1-Flash-1214 发布",
                    "fact": fact,
                    "source": "DeepSeek API Docs 2026-12-14 / 新京报贝壳财经 / 财联社",
                    "keywords": "DeepSeek,V4.1-Flash-1214,昇腾950DT",
                    "category": "news",
                },
                ctx,
            )
            assert res["ok"] is True
            assert res["memory_id"]
            assert res["ref"].startswith("archive/kb/")

            unit = await indexer.get_memory(res["memory_id"])
            assert unit is not None
            assert unit.summary.endswith("仍用 deepseek-flash 即可访问最新版本。")
            assert len(unit.summary) > 220
            assert unit.raw_ref == res["ref"]
            assert "新京报贝壳财经" in unit.keywords_aliases

            # Updating status preserves raw_ref unless explicitly overridden.
            assert await indexer.update_memory_status(unit.memory_id, "active", summary=unit.summary)
            reloaded = await indexer.get_memory(unit.memory_id)
            assert reloaded is not None
            assert reloaded.raw_ref == res["ref"]
        finally:
            await db.close()

    asyncio.run(_run())
