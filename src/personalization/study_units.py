"""学习单元 —— 把「缺口知识点」聚成「可按章推进的单元」。

## 为什么要有这一层

缺口是一串知识点，直接把它们摊给学生没有可执行性（「这 12 个点你都要学」）。
按**章节**聚成单元后，推荐才能落到「这周课上会讲到第 6 章」这种可执行判断上。

## 一条硬纪律：可追溯

每个单元里的知识点必须能指回图谱里真实存在的节点。图谱里没有的 id 一律
**不进单元** —— 否则学生会按一个不存在的知识点去学，扑空还不知道为什么。
同理，映射库（``data/course_topics.yaml``）里写错的章节名**直接报错**：
静默跳过会让推荐引用一个不存在的章节，还不如启动就炸。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml
from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder
from src.knowledge_graph.query import kg_query

__all__ = [
    "MASTERY_THRESHOLD",
    "TOPICS_FILE",
    "StudyUnit",
    "StudyUnitsError",
    "load_course_topics",
    "courses_for_chapter",
    "units_from_gap",
    "group_units",
]

#: 掌握度达标线。≥ 此值视为「已掌握」，不再进缺口（与 study_planner 共用同一口径）
MASTERY_THRESHOLD = 0.7

#: 章节名 → 课表课程名的映射文件（人工维护，不猜）
TOPICS_FILE = Path(settings.project_root) / "data" / "course_topics.yaml"


class StudyUnitsError(RuntimeError):
    """映射库或单元数据非法（引用不存在的章节、结构不对…）。"""


@dataclass
class StudyUnit:
    """一个可推进的学习单元（通常对应图谱的一章）。"""

    chapter: str
    nodes: list[dict[str, Any]] = field(default_factory=list)
    #: 该章在课表里对应的课程行（``{"course_name": ...}``；可能为空 —— 空白是事实，不是缺陷）
    courses: list[dict[str, Any]] = field(default_factory=list)
    #: 课表课程是否已核对过（未核对与"核对后没课"必须区分）
    courses_checked: bool = False
    #: 前置是否就绪
    ready: bool = False
    #: 覆盖的能力项（节点 tag 汇总；图谱没有 tag 时为空）
    abilities: list[str] = field(default_factory=list)
    #: 未就绪的前置个数 / 它们所在章节（推荐里要说清「先补什么」，2026-10-26 补）
    missing_node_count: int = 0
    missing_chapters: list[str] = field(default_factory=list)

    # ── 派生量 ──

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def total_minutes(self) -> int:
        return sum(int(node.get("minutes") or 0) for node in self.nodes)

    @property
    def avg_difficulty(self) -> float:
        values = [float(node.get("difficulty") or 3) for node in self.nodes]
        return round(sum(values) / len(values), 2) if values else 0.0

    @property
    def priority(self) -> float:
        """加权学时 —— Σ(权重 × 分钟数)。

        单位是**分钟·权重**（不是小时）：调用方要显示小时请自行 ``/60``。
        以前这里除了 60，导致「权重 2.0、60 分钟」算出 2.0 而不是 120 ——
        量纲错位会让优先级比较看起来"差不多"，实际差 60 倍。
        """
        total = 0.0
        for node in self.nodes:
            weight = float(node.get("weight") or 1.0)
            total += weight * float(node.get("minutes") or 0)
        return round(total, 2)

    @property
    def reason(self) -> str:
        """一句话说清「为什么能/不能现在开始」（界面直接展示，不加工）。"""
        if self.ready:
            return (
                f"前置已就绪，现在就能开始：{self.node_count} 个知识点 / "
                f"{self.total_minutes} 分钟"
            )
        where = "、".join(self.missing_chapters) or "（章节未知）"
        return (
            f"要先补 {self.missing_node_count} 个前置知识点（在 {where}）"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter": self.chapter,
            "nodes": list(self.nodes),
            "courses": list(self.courses),
            "courses_checked": self.courses_checked,
            "ready": self.ready,
            "reason": self.reason,
            "abilities": list(self.abilities),
            "missing_node_count": self.missing_node_count,
            "missing_chapters": list(self.missing_chapters),
            "node_count": self.node_count,
            "total_minutes": self.total_minutes,
            "avg_difficulty": self.avg_difficulty,
            "priority": self.priority,
        }


def load_course_topics(path: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """读取「课程 → 图谱章节」映射，返回 ``{课程名: {chapters, basis, ...}}``。

    文件里是列表（便于人工维护、能写注释与 ``basis``），读出来按课程名索引
    —— 「某章有哪些课」是唯一的消费方式，索引化省得每个调用方各遍历一遍。

    * 文件缺失 → 返回 ``{}`` 并告警（推荐功能退化为「课程信息空白」，
      不该整个接口 500）；
    * 章节名在图谱里不存在 → 抛 :class:`StudyUnitsError`（**不静默跳过**）。
    """
    target = Path(path) if path is not None else Path(TOPICS_FILE)
    if not target.exists():
        logger.warning(f"课程-章节映射文件缺失：{target}（推荐将不含课程信息）")
        return {}
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise StudyUnitsError(f"课程-章节映射文件无法解析：{target}（{exc}）") from exc
    if not isinstance(data, dict):
        raise StudyUnitsError(f"课程-章节映射文件顶层必须是映射：{target}")

    rows = data.get("courses")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise StudyUnitsError(f"课程-章节映射文件的 courses 必须是列表：{target}")

    known = set(kg_builder.chapter_names())
    topics: dict[str, dict[str, Any]] = {}
    for item in rows:
        if not isinstance(item, dict):
            raise StudyUnitsError(f"课程-章节映射里有非映射条目：{item!r}")
        name = str(item.get("name") or "").strip()
        if not name:
            raise StudyUnitsError("课程-章节映射里有缺少 name 的条目")
        chapters = [str(c) for c in (item.get("chapters") or [])]
        for chapter in chapters:
            if chapter not in known:
                raise StudyUnitsError(
                    f"course_topics 引用了图谱里不存在的章节：{chapter!r}"
                    f"（课程 {name!r}）"
                )
        if not chapters:
            # 没有章节的条目提供不了任何信息，列进来只会让人以为覆盖了
            logger.warning(f"course_topics 里「{name}」没有 chapters，已跳过")
            continue
        if name in topics:
            raise StudyUnitsError(f"course_topics 里课程名重复：{name!r}")
        entry = dict(item)
        entry["chapters"] = chapters
        entry["basis"] = str(item.get("basis") or "")
        topics[name] = entry
    return topics


def courses_for_chapter(
    chapter: str,
    courses: Optional[list[Any]],
    *,
    topics: Optional[dict[str, dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """该章节在**学生课表里真实存在**的课程行。

    映射库只是"哪些课讲这一章"的人工判断；课表里没有这门课就不算命中 ——
    否则会推荐「去上你没选的课」。
    """
    mapping = load_course_topics() if topics is None else topics
    mapped = {
        name for name, meta in mapping.items()
        if chapter in (meta.get("chapters") or [])
    }
    if not mapped:
        return []
    return [row for row in _course_rows(courses) if row["course_name"] in mapped]


def _course_rows(courses: Optional[list[Any]]) -> list[dict[str, Any]]:
    """课表行归一：``str`` → ``{"course_name": s}``；``dict`` 取名字字段后保留原行。

    **保留原行**（而不是只留名字）是因为推荐文案要读 ``course_name``，
    还可能用到学期/教师等字段；只留名字会把下游逼得再猜一次。
    认不出名字的行直接丢掉 —— 它本来就提供不了信息，但要留一条 debug 日志，
    免得"课表明明有几门课，单元却说没课"查不出原因。
    """
    rows: list[dict[str, Any]] = []
    for item in courses or []:
        if isinstance(item, str):
            if item.strip():
                rows.append({"course_name": item.strip()})
            continue
        if isinstance(item, dict):
            name = item.get("course_name") or item.get("name") or item.get("course") or ""
            if str(name).strip():
                row = dict(item)
                row["course_name"] = str(name).strip()
                rows.append(row)
            else:
                logger.debug(f"课表行没有课程名字段，已忽略：{list(item)[:6]}")
            continue
        logger.debug(f"课表项类型不认识（{type(item).__name__}），已忽略")
    return rows


def units_from_gap(
    gap: list[dict[str, Any]],
    *,
    mastery: Optional[dict[str, float]] = None,
    courses: Optional[list[Any]] = None,
    topics: Optional[dict[str, dict[str, Any]]] = None,
) -> list[StudyUnit]:
    """把缺口知识点按章节聚成单元，并按「该先动哪一块」排序。

    Args:
        gap: ``[{node_id, node_name, chapter, difficulty, minutes, weight?}]``
        mastery: 掌握度映射（用于算权重与前置就绪判断）
        courses: 学生课表里的课程 —— **课程名（str）或课表行（dict）都收**。
            调用方 ``recommender`` 拿到的是 ``/api/timetable/courses`` 的原样行
            （dict）。曾经这里直接 ``set(courses)``，dict 不可哈希 →
            ``/api/student/recommendations`` 一旦带目标就 500（2026-10-26 修）。
            ``None`` 表示**没读到课表**，与 ``[]``（读到但为空）含义不同。
        topics: ``load_course_topics()`` 的结果
    """
    mastery = mastery or {}
    course_rows = _course_rows(courses)
    # 只有「真的拿到了课表」才算核对过：None 是没读到，[] 是读到了但没课
    courses_checked = courses is not None

    buckets: dict[str, list[dict[str, Any]]] = {}
    for item in gap or []:
        nid = str(item.get("node_id") or "")
        node = kg_builder.get_node(nid)
        if node is None:
            # 不可追溯的节点不进单元（见模块头「一条硬纪律」）
            logger.warning(f"缺口里的知识点在图谱中不存在，已跳过：{nid!r}")
            continue
        # 权重优先用调用方给的（study_planner 的口径），没给才按掌握度推
        raw_weight = item.get("weight")
        if raw_weight is None:
            weight = round(max(0.1, 1.0 - float(mastery.get(nid, 0.0) or 0.0)), 2)
        else:
            weight = round(float(raw_weight), 2)
        row = {
            "node_id": nid,
            "node_name": node.name,
            "chapter": node.chapter,
            "difficulty": node.difficulty,
            "minutes": int(item.get("minutes") or round(node.estimated_hours * 60)),
            "weight": weight,
        }
        buckets.setdefault(node.chapter or "(未分章)", []).append(row)

    units: list[StudyUnit] = []
    for chapter, rows in buckets.items():
        missing = _missing_prereqs(rows, mastery)
        units.append(
            StudyUnit(
                chapter=chapter,
                nodes=sorted(rows, key=lambda r: (r["difficulty"], r["node_id"])),
                # 只留课表里真实存在的课，且保持课表行原样（推荐文案要读 course_name）
                courses=courses_for_chapter(
                    chapter, course_rows, topics=topics if topics is not None else load_course_topics()
                ) if courses_checked else [],
                courses_checked=courses_checked,
                ready=not missing,
                missing_node_count=len(missing),
                missing_chapters=sorted({p.chapter or "(未分章)" for p in missing}),
                abilities=sorted({
                    t for row in rows
                    for t in (getattr(kg_builder.get_node(row["node_id"]), "tags", None) or [])
                }),
            )
        )

    # 就绪优先，其次加权学时大的优先，最后按章名稳定排序（不随输入顺序变）
    units.sort(key=lambda u: (not u.ready, -u.priority, u.chapter))
    return units


def group_units(units: list[StudyUnit]) -> dict[str, Any]:
    """把单元分成「现在能开始」与「要先补前置」两组（界面要分开显示）。"""
    ready = [u for u in units if u.ready]
    blocked = [u for u in units if not u.ready]
    return {
        "total": len(units),
        "ready_count": len(ready),
        "blocked_count": len(blocked),
        "ready": [u.to_dict() for u in ready],
        "blocked": [u.to_dict() for u in blocked],
    }


def _missing_prereqs(rows: list[dict[str, Any]], mastery: dict[str, float]) -> list[Any]:
    """该单元「还没掌握的**跨章**前置」节点（去重，保持图谱顺序）。

    只算**跨章**前置，理由有两条：

    1. 单元是按章聚合的，章内先后顺序本来就由单元内的节点排序表达
       （先学 ``intro_ds`` 再学 ``intro_algorithm``）—— 若把章内前置也算成阻塞，
       一个原本能推进的单元会被永远判成"不能开始"；
    2. 前置节点**不在缺口里**也可能属于同一章（它已掌握或本轮没排进来），
       这时按 id 判断"在不在单元里"会误伤，按章判断才是学习单元的语义。
    """
    chapters_in_unit = {str(row.get("chapter") or "") for row in rows}
    seen: dict[str, Any] = {}
    for row in rows:
        for prereq in kg_query.get_prerequisites(row["node_id"]):
            if (prereq.chapter or "") in chapters_in_unit:
                continue
            if float(mastery.get(prereq.id, 0.0) or 0.0) < MASTERY_THRESHOLD:
                seen.setdefault(prereq.id, prereq)
    return list(seen.values())


def _chapter_ready(rows: list[dict[str, Any]], mastery: dict[str, float]) -> bool:
    """章内所有节点的前置是否都已掌握。"""
    return not _missing_prereqs(rows, mastery)
