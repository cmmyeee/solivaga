"""视觉角色图鉴：外貌速查表 + dHash 近重复匹配 + 自动学新角色。

以图搜图四条无 Key 通道全灭（见 A010 结论），所以"认脸"只能靠两件事：
1) 本地速查表：把已知角色的外貌特征写成一句话，首轮读图时直接注入；
2) 外貌词反搜：未知角色只写"形状+颜色+特征"，交给 web_search 去查，别写背景场景。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

_OLD_NADONG_APPEARANCE = "黄色圆滚滚身体、白色大肚皮、绿色凸起小眼睛、短手短脚、常张大嘴笑；3D 卡通小恐龙"

_DEFAULT_SEEDS: list[dict[str, Any]] = [
    {
        "entity_id": "nadong",
        "name": "奶龙",
        "appearance": (
            "原版为明黄色圆滚滚3D卡通小恐龙、白色大肚皮、绿色凸起眼睛、短手短脚、常张大嘴笑；"
            "【变种/魔改特征】群聊高频二创（如P成黄色绿眼大笑虫子、大头贴脸、拟人/涂鸦/换色变体），"
            "只要保留明黄身体或黄脸 + 标志性绿瞳大眼 + 夸张咧嘴大笑，优先识别为奶龙或其魔改变种"
        ),
        "meme": "国产网红卡通形象，群里高频刷原版与各种魔改变种奶龙；与豆包脸合体P图常叫「豆奶之恋」",
        "search_query": "黄色 圆滚滚 白色肚皮 绿色眼睛 卡通 恐龙 奶龙 变种 表情包",
    },
    {
        "entity_id": "cornhead",
        "name": "玉米头",
        "appearance": "头部是一根黄色玉米棒的西装人形、黑西装黑领带",
        "meme": "穿西装的玉米人，配玉米地背景的整活图",
        "search_query": "头部是玉米 黑西装 人形 表情包 出处",
    },
    {
        "entity_id": "haixing_rabbit",
        "name": "还行兔",
        "appearance": "浅色兔子表情包、竖大拇指或举「还行」牌子",
        "meme": "用来敷衍表态「还行」的兔子图",
        "search_query": "兔子 竖大拇指 还行 表情包 出处",
    },
    {
        "entity_id": "doubao",
        "name": "豆包",
        "appearance": (
            "豆包AI助手默认二次元少女头像：棕色短发、大眼睛、常带淡淡委屈或无辜神情的女孩脸；"
            "【魔改特征】群聊常把这张棕色短发大眼少女脸单独抠出来P到虫子、玩偶、食物或各种抽象躯体上，"
            "与黄色绿眼奶龙同框/P成一对虫子时常见梗名叫「豆奶之恋」"
        ),
        "meme": "字节豆包AI头像被网友拿来做抽象P图/魔改表情包，常与奶龙组CP称「豆奶之恋」",
        "search_query": "豆包 头像 棕色短发 委屈脸 豆奶之恋 表情包",
    },
    {
        "entity_id": "chillet",
        "name": "疾旋鼬",
        "appearance": "《幻兽帕鲁》(Palworld) 里的浅蓝白色长条毛绒雪貂/鼬鼠形帕鲁，浅蓝背部、白色大肚皮与长尾巴、头顶竖耳，常以呆萌或被揉脸/蹭脸的Q版动图出现",
        "meme": "幻兽帕鲁人气角色，又称蓝皮耗子/疾旋鼬，群里常当卖萌或抽象擦边动图表情包发",
        "search_query": "幻兽帕鲁 疾旋鼬 蓝色 鼬鼠 表情包",
    },
]


def _hamming(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except Exception:
        return 64


def dhash(image_bytes: bytes, *, size: int = 8) -> str:
    """差分散列：缩放成灰度 (size+1)x size，比较相邻像素，得到 64 bit。"""
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(image_bytes)) as im:
            g = im.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
            px = list(g.tobytes())
    except Exception:
        return ""
    bits = []
    for row in range(size):
        base = row * (size + 1)
        for col in range(size):
            bits.append("1" if px[base + col] > px[base + col + 1] else "0")
    return f"{int(''.join(bits), 2):016x}"


class VisualEntityStore:
    """data/visual_entities/entities.json —— 认得出谁、靠什么认、查什么词。"""

    def __init__(self, root_dir: Path | str, config: Any = None) -> None:
        self.root_dir = Path(root_dir).resolve()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.root_dir / "entities.json"
        self.config = config
        self._items: dict[str, dict[str, Any]] = {}
        self._load()
        self._seed()

    # ---------------- 存取 ----------------
    def _load(self) -> None:
        if not self.path.exists():
            self._items = {}
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            for it in items or []:
                if isinstance(it, dict) and it.get("entity_id"):
                    self._items[str(it["entity_id"])] = it
        except Exception:
            self._items = {}

    def _save(self) -> None:
        payload = {"version": 1, "items": list(self._items.values())}
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _seed(self) -> None:
        changed = False
        for seed in _DEFAULT_SEEDS:
            eid = seed["entity_id"]
            if eid not in self._items:
                self._items[eid] = {**seed, "hashes": [], "examples": 0}
                changed = True
            elif eid == "nadong" and str(self._items[eid].get("appearance") or "").strip() == _OLD_NADONG_APPEARANCE:
                # 仅升级未手动改过的旧版默认奶龙种子，补充变种/P图魔改特征
                self._items[eid]["appearance"] = seed["appearance"]
                self._items[eid]["meme"] = seed["meme"]
                changed = True
        if changed:
            self._save()

    # ---------------- 查询 ----------------
    def lookup(self, name_or_id: str) -> dict[str, Any] | None:
        key = str(name_or_id or "").strip().lower()
        if not key:
            return None
        if key in self._items:
            return self._items[key]
        for it in self._items.values():
            if key in {str(it.get("name") or "").lower(), str(it.get("entity_id") or "").lower()}:
                return it
            if key and key in str(it.get("appearance") or "").lower():
                return it
        return None

    def lookup_by_hash(self, image_bytes: bytes, *, max_distance: int = 6) -> dict[str, Any] | None:
        probe = dhash(image_bytes)
        if not probe:
            return None
        best: tuple[int, dict[str, Any]] | None = None
        for it in self._items.values():
            for h in it.get("hashes") or []:
                dist = _hamming(probe, str(h))
                if best is None or dist < best[0]:
                    best = (dist, it)
        if best and best[0] <= max_distance:
            return {**best[1], "distance": best[0]}
        return None

    def render_cheatsheet(self, *, limit: int = 16) -> str:
        lines: list[str] = []
        for it in list(self._items.values())[:limit]:
            meme_note = str(it.get("meme") or "").strip()
            suffix = f"（{meme_note[:48]}）" if meme_note else ""
            lines.append(f"- {it.get('name')}：{it.get('appearance')}{suffix}")
        return "\n".join(lines)

    # ---------------- 学新角色 ----------------
    def learn(
        self,
        name: str,
        *,
        appearance: str = "",
        meme: str = "",
        search_query: str = "",
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", str(name or "")).strip()[:24]
        if not clean:
            return {"ok": False, "error": "角色名不能为空"}
        entity_id = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "_", clean.lower())[:32] or hashlib.md5(clean.encode()).hexdigest()[:8]
        cur = self._items.get(entity_id) or {"entity_id": entity_id, "name": clean, "hashes": [], "examples": 0}
        if appearance.strip():
            cur["appearance"] = re.sub(r"\s+", " ", appearance).strip()[:120]
        if meme.strip():
            cur["meme"] = re.sub(r"\s+", " ", meme).strip()[:120]
        if search_query.strip():
            cur["search_query"] = search_query.strip()[:120]
        elif not cur.get("search_query"):
            cur["search_query"] = cur.get("appearance", "")
        if image_bytes:
            h = dhash(image_bytes)
            if h and h not in (cur.get("hashes") or []):
                cur.setdefault("hashes", []).append(h)
                cur["examples"] = int(cur.get("examples") or 0) + 1
        self._items[entity_id] = cur
        self._save()
        return {"ok": True, "entity": cur}
