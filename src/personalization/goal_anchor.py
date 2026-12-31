"""目标锚定 —— 把「我想学到什么程度」锚到一个确定的知识点集合。

## 为什么要有这一层

学生说「还有两周，来得及吗」时，系统必须先回答「你要学到哪里」。
没有锚点就没法算缺口、算学时、算风险 —— 只能给一句"看情况"。

## 匹配是确定性的

``match_goal`` 只做关键词匹配（长关键词优先），**不调大模型**。
理由与意图解析一致：目标画像只有三五个，关键词命中足以判定；
让模型来选会让「同一句话两次算出不同的目标」，而目标一变，
后面的缺口、学时、周次全都跟着变。

## 数据从哪来

``data/goals/`` 目录下的 YAML。两种写法都认：

* **单文件画像**（新，能力项结构）：一个文件一个画像，
  ``abilities`` 里用 ``chapters`` / ``tags`` / ``nodes`` 声明覆盖范围，
  每项可带 ``weight``；
* **聚合文件**（``profiles.yaml``，现有数据）：一个文件装多个画像，
  画像下直接平铺 ``chapters`` —— 加载时**按章合成能力项**（每章一项、
  权重 1.0），语义与"每章一个能力"一致，不需要改数据。

## 不杜撰（A1）

画像引用了图谱里不存在的章节 / 标签 / 节点、或某能力项解析不出任何节点，
**必须抛 :class:`GoalAnchorError`**，不能静默少排 —— 静默少排是最坏的结果：
学生会以为自己学完了。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml
from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder

__all__ = [
    "Ability",
    "GoalProfile",
    "GoalMatch",
    "GoalAnchorError",
    "goal_dir",
    "load_profiles",
    "list_profiles",
    "get_profile",
    "match_goal",
]

#: 能力项缺省权重
DEFAULT_ABILITY_WEIGHT = 1.0


class GoalAnchorError(RuntimeError):
    """目标画像数据非法（引用不存在的章节/标签/节点、缺字段、id 重复…）。"""


def goal_dir() -> Path:
    """画像目录（相对项目根解析，与启动目录无关）。"""
    return Path(settings.project_root) / "data" / "goals"


# ═══════════════════════════════════════
# 数据结构
# ═══════════════════════════════════════


@dataclass
class Ability:
    """能力项 —— 画像里的一块能力，覆盖一组知识点。

    ``node_ids`` 在**加载时**就解析好（而不是访问时才算），这样"引用了
    不存在的节点"能在 ``load_profiles()`` 当场报出来。
    """

    id: str
    name: str = ""
    weight: float = DEFAULT_ABILITY_WEIGHT
    node_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name or self.id,
            "weight": self.weight,
            "node_count": len(self.node_ids),
            "node_ids": list(self.node_ids),
        }


@dataclass
class GoalProfile:
    """一个学习目标画像。"""

    id: str
    name: str
    description: str = ""
    keywords: list[str] = field(default_factory=list)
    abilities: list[Ability] = field(default_factory=list)
    confidence: str = ""
    node_count_expected: int = 0
    total_hours_expected: float = 0.0

    @property
    def node_ids(self) -> list[str]:
        """画像覆盖的知识点（各能力项并集，稳定排序）。"""
        return sorted({nid for ability in self.abilities for nid in ability.node_ids})

    @property
    def chapters(self) -> list[str]:
        """画像涉及的章节（按图谱顺序，去重）。

        兼容旧字段：旧调用方用 ``profile.chapters`` 判断覆盖范围。
        """
        chapters = []
        for ability in self.abilities:
            for nid in ability.node_ids:
                node = kg_builder.get_node(nid)
                chapter = getattr(node, "chapter", "") or ""
                if chapter and chapter not in chapters:
                    chapters.append(chapter)
        return chapters

    @property
    def total_hours(self) -> float:
        hours = 0.0
        for nid in self.node_ids:
            node = kg_builder.get_node(nid)
            try:
                hours += float(getattr(node, "estimated_hours", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
        return round(hours, 2)

    def ability_of(self, node_id: str) -> Optional[Ability]:
        """该知识点归属的能力项：权重最高的那项，平局按 id 字典序。

        确定性来自显式的 ``(‑weight, id)`` 排序键 —— 不依赖 dict/set 的
        迭代顺序，换解释器、换哈希种子都给出同一答案。
        """
        covering = [a for a in self.abilities if node_id in a.node_ids]
        if not covering:
            return None
        return min(covering, key=lambda a: (-a.weight, a.id))

    def weight_of(self, node_id: str) -> float:
        """该知识点在本画像里的权重 —— 覆盖它的能力项里取**最大**值。

        取最大而不是求和：求和会把「同一节点被多个能力项提及」变成加分，
        实际含义是"被提及次数"，和重要程度无关。
        """
        covering = [a.weight for a in self.abilities if node_id in a.node_ids]
        return max(covering) if covering else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "keywords": list(self.keywords),
            "chapters": self.chapters,
            "node_count": len(self.node_ids),
            "total_hours": self.total_hours,
            "confidence": self.confidence,
            "abilities": [a.to_dict() for a in self.abilities],
        }


@dataclass
class GoalMatch:
    """匹配结果。"""

    ok: bool
    profile: Optional[GoalProfile] = None
    matched_by: str = "none"
    matched_keyword: str = ""
    #: 未命中时的可读说明（学习方案 summary 直接引用；命中时为空串）
    note: str = ""
    #: 关键词命中并列的其他画像 id（确定性选了第一个，但歧义要如实说）
    ambiguous_with: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """序列化（学习方案报告里原样透出，前端据此显示「命中了哪个目标」）。"""
        return {
            "ok": self.ok,
            "matched_by": self.matched_by,
            "matched_keyword": self.matched_keyword,
            "note": self.note,
            "ambiguous_with": list(self.ambiguous_with),
            "goal": self.profile.to_dict() if self.profile else None,
            "candidates": list(self.candidates),
        }


# ═══════════════════════════════════════
# 加载与校验
# ═══════════════════════════════════════


def _resolve_files(target: Path) -> list[Path]:
    """把「文件或目录」解析成待读文件列表（稳定顺序）。"""
    if target.is_file():
        return [target]
    if not target.is_dir():
        return []
    files = {p.resolve(): p for p in target.glob("*.yaml")}
    files.update({p.resolve(): p for p in target.glob("*.yml")})
    return [files[key] for key in sorted(files)]


def _expand_rows(path: Path, data: Any) -> list[dict[str, Any]]:
    """一个文件可能装多行（``profiles:`` 聚合格式）或单行（单文件画像）。"""
    if not isinstance(data, dict):
        raise GoalAnchorError(f"画像文件顶层必须是映射：{path.name}")
    rows = data.get("profiles")
    if rows is None:
        return [data]
    if not isinstance(rows, list):
        raise GoalAnchorError(f"画像文件 profiles 必须是列表：{path.name}")
    return [row for row in rows if isinstance(row, dict)]


def _chapter_index() -> dict[str, list[str]]:
    """章节 → 该章全部节点 id（校验与按章合成共用）。"""
    index: dict[str, list[str]] = {}
    for node in kg_builder.get_all_nodes():
        index.setdefault(node.chapter or "", []).append(node.id)
    return index


def _parse_ability(
    raw: dict[str, Any], *, profile_id: str, chapters: dict[str, list[str]]
) -> Ability:
    """解析一个能力项，并把 chapters/tags/nodes 展开成节点 id。

    三种写法可以混用（并集）；任何一种引用了图谱里不存在的东西都直接报错。
    """
    if not isinstance(raw, dict):
        raise GoalAnchorError(f"画像 {profile_id} 的能力项必须是映射")
    ability_id = str(raw.get("id") or "").strip()
    if not ability_id:
        raise GoalAnchorError(f"画像 {profile_id} 的能力项缺少必填字段：id")

    nodes: set[str] = set()

    raw_nodes = raw.get("nodes") or []
    if not isinstance(raw_nodes, list):
        raise GoalAnchorError(f"画像 {profile_id} / 能力项 {ability_id} 的 nodes 必须是列表")
    for nid in raw_nodes:
        node = kg_builder.get_node(str(nid))
        if node is None:
            raise GoalAnchorError(
                f"画像 {profile_id} / 能力项 {ability_id} 引用了不存在的节点：{nid}"
            )
        nodes.add(node.id)

    raw_chapters = raw.get("chapters") or []
    if not isinstance(raw_chapters, list):
        raise GoalAnchorError(
            f"画像 {profile_id} / 能力项 {ability_id} 的 chapters 必须是列表"
        )
    for chapter in raw_chapters:
        name = str(chapter)
        if name not in chapters:
            raise GoalAnchorError(
                f"画像 {profile_id} / 能力项 {ability_id} 引用了不存在的章节：{name}"
            )
        nodes.update(chapters[name])

    raw_tags = raw.get("tags") or []
    if not isinstance(raw_tags, list):
        raise GoalAnchorError(f"画像 {profile_id} / 能力项 {ability_id} 的 tags 必须是列表")
    for tag in raw_tags:
        name = str(tag)
        hit = [n.id for n in kg_builder.get_all_nodes() if name in (n.tags or [])]
        if not hit:
            raise GoalAnchorError(
                f"画像 {profile_id} / 能力项 {ability_id} 引用了不存在的标签：{name}"
            )
        nodes.update(hit)

    if not nodes:
        raise GoalAnchorError(
            f"画像 {profile_id} / 能力项 {ability_id} 没有解析出任何节点"
            "（chapters/tags/nodes 都是空的）"
        )

    try:
        weight = float(raw.get("weight", DEFAULT_ABILITY_WEIGHT))
    except (TypeError, ValueError):
        raise GoalAnchorError(
            f"画像 {profile_id} / 能力项 {ability_id} 的 weight 不是数字：{raw.get('weight')!r}"
        ) from None

    return Ability(
        id=ability_id,
        name=str(raw.get("name") or ability_id),
        weight=weight,
        node_ids=sorted(nodes),
    )


def _parse_profile(
    raw: dict[str, Any], *, source: str, chapters: dict[str, list[str]]
) -> GoalProfile:
    """解析一个画像；坏数据一律抛 :class:`GoalAnchorError`。"""
    profile_id = str(raw.get("id") or "").strip()
    if not profile_id:
        raise GoalAnchorError(f"缺少必填字段：id（{source}）")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise GoalAnchorError(f"缺少必填字段：name（画像 {profile_id}，{source}）")

    abilities: list[Ability] = []
    raw_abilities = raw.get("abilities")

    if raw_abilities is not None:
        if not isinstance(raw_abilities, list):
            raise GoalAnchorError(f"画像 {profile_id} 的 abilities 必须是列表")
        seen: set[str] = set()
        for item in raw_abilities:
            ability = _parse_ability(item, profile_id=profile_id, chapters=chapters)
            if ability.id in seen:
                raise GoalAnchorError(f"画像 {profile_id} 的能力项 id 重复：{ability.id}")
            seen.add(ability.id)
            abilities.append(ability)
        if not abilities:
            raise GoalAnchorError(f"画像 {profile_id} 的 abilities 为空，没有解析出任何节点")
    else:
        # 聚合格式：画像下平铺 chapters → 每章合成一个能力项（权重等权）
        flat = raw.get("chapters")
        if flat is None:
            raise GoalAnchorError(f"画像 {profile_id} 既没有 abilities 也没有 chapters")
        if not isinstance(flat, list):
            raise GoalAnchorError(f"画像 {profile_id} 的 chapters 必须是列表")
        for chapter in flat:
            chapter_name = str(chapter)
            if chapter_name not in chapters:
                raise GoalAnchorError(f"画像 {profile_id} 引用了不存在的章节：{chapter_name}")
            abilities.append(
                Ability(
                    id=chapter_name,
                    name=chapter_name,
                    weight=DEFAULT_ABILITY_WEIGHT,
                    node_ids=sorted(chapters[chapter_name]),
                )
            )
        if not abilities:
            raise GoalAnchorError(
                f"画像 {profile_id} 没有解析出任何节点（chapters 为空）"
            )

    def _num(key: str, cast):
        value = raw.get(key)
        if value is None:
            return cast(0)
        try:
            return cast(value)
        except (TypeError, ValueError):
            return cast(0)

    return GoalProfile(
        id=profile_id,
        name=name,
        description=str(raw.get("description") or ""),
        keywords=[str(k) for k in (raw.get("keywords") or []) if str(k).strip()],
        abilities=abilities,
        confidence=str(raw.get("confidence") or ""),
        node_count_expected=_num("node_count_expected", int),
        total_hours_expected=_num("total_hours_expected", float),
    )


def load_profiles(
    path: Optional[Path] = None, *, strict: bool = True
) -> list[GoalProfile]:
    """加载全部目标画像。

    * ``path`` 可指向目录（默认 ``data/goals``）或单个文件；
    * ``strict=True``（默认）：任何一条坏画像都抛 :class:`GoalAnchorError`
      —— A1「不杜撰」的强制面；
    * ``strict=False``：用于诊断模式，跳过坏的但**逐条记 warning**，不隐瞒。
    * 目录不存在 → 返回空列表（不是错误：全新部署还没画像属于正常状态）。
    """
    target = Path(path) if path is not None else goal_dir()
    files = _resolve_files(target)
    if not files:
        if not target.exists():
            logger.warning(f"目标画像目录缺失：{target}（学习方案将提示先选目标）")
        return []

    chapters = _chapter_index()
    profiles: list[GoalProfile] = []
    by_id: dict[str, Path] = {}

    for file_path in files:
        try:
            data = yaml.safe_load(file_path.read_text(encoding="utf-8"))
            rows = _expand_rows(file_path, data)
        except (OSError, yaml.YAMLError, GoalAnchorError) as exc:
            if strict:
                raise GoalAnchorError(f"画像文件无法解析：{file_path.name}（{exc}）") from exc
            logger.warning(f"跳过无法解析的画像文件 {file_path.name}：{exc}")
            continue

        for row in rows:
            try:
                profile = _parse_profile(row, source=file_path.name, chapters=chapters)
            except GoalAnchorError as exc:
                if strict:
                    raise
                logger.warning(f"跳过非法画像 {file_path.name}：{exc}")
                continue
            if profile.id in by_id:
                message = (
                    f"画像 id 重复：{profile.id}"
                    f"（{by_id[profile.id].name} 与 {file_path.name}）"
                )
                if strict:
                    raise GoalAnchorError(message)
                logger.warning(f"{message}，保留先读到的那个")
                continue
            by_id[profile.id] = file_path
            profiles.append(profile)

    return profiles


#: 旧名（``main.py`` 等处沿用）
list_profiles = load_profiles


def get_profile(profile_id: str, path: Optional[Path] = None) -> Optional[GoalProfile]:
    """按 id 取单个画像；没有就返回 ``None``（不编一个默认目标）。"""
    for profile in load_profiles(path):
        if profile.id == profile_id:
            return profile
    return None


# ═══════════════════════════════════════
# 匹配
# ═══════════════════════════════════════


def match_goal(goal_text: str = "", goal_id: str = "") -> GoalMatch:
    """按 id 或关键词锚定目标。

    优先级：显式 ``goal_id`` → 关键词命中（**最长关键词优先**）→ 未命中。
    平局（多个画像命中同一长度的关键词）按画像 id 字典序取第一个，并把
    其余并列者写进 ``ambiguous_with`` —— 确定性不能靠"假装没有歧义"。
    未命中时把候选清单一并返回，界面据此让用户点选（而不是让模型猜）。
    """
    profiles = load_profiles()
    candidates = [p.to_dict() for p in profiles]

    if goal_id:
        for profile in profiles:
            if profile.id == goal_id:
                return GoalMatch(
                    ok=True,
                    profile=profile,
                    matched_by="exact_id",
                    matched_keyword=goal_id,
                    candidates=candidates,
                )

    text = (goal_text or "").strip()
    if text and profiles:
        hits: list[tuple[int, GoalProfile, str]] = []
        for profile in profiles:
            best_keyword = ""
            for keyword in profile.keywords:
                if keyword and keyword in text and len(keyword) > len(best_keyword):
                    best_keyword = keyword
            if best_keyword:
                hits.append((len(best_keyword), profile, best_keyword))

        if hits:
            longest = max(item[0] for item in hits)
            top = [item for item in hits if item[0] == longest]
            top.sort(key=lambda item: item[1].id)
            _, winner, keyword = top[0]
            losers = [item[1].id for item in top[1:]]
            note = ""
            if losers:
                note = (
                    f"「{keyword}」同时指向多个目标（{winner.id}、{'、'.join(losers)}），"
                    f"已按画像 id 字典序取 {winner.id}；这就是歧义，需要时可以显式指定 goal_id"
                )
            return GoalMatch(
                ok=True,
                profile=winner,
                matched_by="keyword",
                matched_keyword=keyword,
                note=note,
                ambiguous_with=losers,
                candidates=candidates,
            )

    return GoalMatch(
        ok=False,
        profile=None,
        matched_by="none",
        note=(
            f"没有命中任何预设学习目标（可选目标 {len(candidates)} 个，"
            "请指明 goal_id 或换个说法）"
        ),
        candidates=candidates,
    )
