"""学习方法库 —— 「这个单元该怎么学」的确定性匹配。

## 为什么是「匹配」不是「生成」

推荐里写「建议你多做练习」这种话没有信息量，而且不可核对。方法库是
**有限、可枚举**的若干条方法，每条有明确的适用条件（章节、难度、规模、标签）。
匹配过程是打分排序，可解释：学生能看见「为什么给你推这条」。

## 数据从哪来

``data/methods/*.yaml``，**一个文件一个类别**（文件顶层的 ``kind`` 就是整份
文件的类别，条目里不必重复写）::

    version: 1
    kind: memory            # 必须是 VALID_KINDS 之一
    label: 记忆与复习        # 给人看的类别名（可选）
    methods:
      - id: recall_then_check
        name: 先回忆再核对
        summary: 一句话说明
        steps: [做法一, 做法二]
        applies_when: {needs_memory: true, difficulty_min: 2}
        why: 为什么这个单元适合它
        tags: [记忆, 概念]    # 可选，仅用于展示

## 两条纪律

1. **必要条件 vs 加分项**：``applies_when`` 里的 ``chapters`` / 难度区间 /
   ``needs_*`` / 规模下限 都是**必要条件**，不满足就排除；``tags_any`` 只是
   加分项，不命中不排除（标签是"恰好很贴"，不是"必须"）。
2. **拼错的字段名必须报错**：把 ``needs_memory`` 写成 ``need_memory`` 会让那条
   条件永远不生效 —— 不报错、不影响运行，只是这条方法再也匹配不上。
   这是本项目明令禁止的「静默失效」，所以未知字段直接抛
   :class:`MethodLibraryError`。

## 宁缺毋滥

``applies_when`` 为空的方法**不会被推荐** —— 一条条件都没写，就说不出
「为什么推荐你这条」，那就不该占位置。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import yaml
from loguru import logger

from src.config import settings

__all__ = [
    "VALID_KINDS",
    "VALID_CONDITION_FIELDS",
    "METHODS_DIR",
    "Method",
    "MethodMatch",
    "MethodLibraryError",
    "load_methods",
    "describe_methods",
    "match",
]

#: 方法类别（文件顶层 ``kind`` 必须是其中之一）
VALID_KINDS: set[str] = {"memory", "understanding", "practice", "structure", "planning"}

#: ``needs_*`` 这类布尔必要条件 —— 值必须是布尔
_NEED_FIELDS = {"needs_memory", "needs_practice", "needs_understanding"}
#: 必要条件里除了 ``needs_*`` 的其它字段
_OTHER_HARD_FIELDS = {
    "difficulty_min",
    "difficulty_max",
    "chapters",
    "node_count_min",
    "total_minutes_min",
}
#: 加分项（不命中不排除）
_BONUS_FIELDS = {"tags_any"}

#: ``applies_when`` 允许出现的全部字段 —— 白名单，拼错即报错
VALID_CONDITION_FIELDS: set[str] = _NEED_FIELDS | _OTHER_HARD_FIELDS | _BONUS_FIELDS

#: ``needs_x`` 从单元特征的哪个信号判定（None 表示直接读 ``features["needs_x"]``）
_NEED_SIGNALS: dict[str, tuple[str, ...]] = {
    "needs_memory": ("has_decaying",),
    "needs_practice": ("has_practice",),
    "needs_understanding": ("has_understanding",),
}

#: 方法库目录（一个文件一个 kind）
METHODS_DIR = Path(settings.project_root) / "data" / "methods"


class MethodLibraryError(RuntimeError):
    """方法库数据非法（未知条件字段、类别不对、缺字段、id 重复…）。"""


@dataclass
class Method:
    """一条学习方法（只描述"是什么"，不承载匹配结果）。"""

    id: str
    name: str
    kind: str
    steps: list[str] = field(default_factory=list)
    applies_when: dict[str, Any] = field(default_factory=dict)
    why: str = ""
    summary: str = ""
    tags: list[str] = field(default_factory=list)
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "kind_label": self.label,
            "summary": self.summary,
            "steps": list(self.steps),
            "applies_when": dict(self.applies_when),
            "why": self.why,
            "tags": list(self.tags),
        }


@dataclass
class MethodMatch:
    """一条方法匹配结果（"为什么推它"必须能逐条列出来）。"""

    method: Method
    score: float = 0.0
    #: 命中的具体条件（人话），界面直接逐条显示
    matched: list[str] = field(default_factory=list)
    reason: str = ""

    # ── 兼容旧字段访问（recommender / 模板沿用 method_id、name、why…） ──

    @property
    def method_id(self) -> str:
        return self.method.id

    @property
    def name(self) -> str:
        return self.method.name

    @property
    def why(self) -> str:
        return self.method.why

    @property
    def steps(self) -> list[str]:
        return list(self.method.steps)

    @property
    def tags(self) -> list[str]:
        return list(self.method.tags)

    def to_dict(self) -> dict[str, Any]:
        return {
            "method_id": self.method.id,
            "name": self.method.name,
            "kind": self.method.kind,
            "kind_label": self.method.label,
            "summary": self.method.summary,
            "why": self.method.why,
            "score": self.score,
            "tags": list(self.method.tags),
            "steps": list(self.method.steps),
            "matched": list(self.matched),
            "reason": self.reason,
        }


#: 内置最小方法库（目录缺失时的兜底；结构与真实库完全一致）
_BUILTIN: list[dict[str, Any]] = [
    {
        "version": 1,
        "kind": "memory",
        "label": "记忆与复习",
        "methods": [
            {
                "id": "recall_then_check",
                "name": "先回忆再核对",
                "summary": "闭卷回忆 → 对照 → 记下差异",
                "steps": ["合上资料写出定义与典型操作", "对照教材补差异", "把差异记成一条自测题"],
                "applies_when": {"needs_memory": True},
                "why": "这个单元有「学过但没过线」的知识点，先闭卷回忆再对照答案，比直接重读更能暴露断点。",
                "tags": ["记忆", "概念"],
            }
        ],
    },
    {
        "version": 1,
        "kind": "understanding",
        "label": "理解与表达",
        "methods": [
            {
                "id": "trace_by_hand",
                "name": "手写过程推演",
                "summary": "小规模输入手推每一轮状态",
                "steps": ["取一个小规模输入", "逐步手写每轮的状态变化", "换一个边界输入再走一遍"],
                "applies_when": {"difficulty_min": 3.5},
                "why": "该单元平均难度偏高，只读讲解容易「看懂了但写不出」。",
                "tags": ["算法", "过程"],
            }
        ],
    },
    {
        "version": 1,
        "kind": "practice",
        "label": "练习与巩固",
        "methods": [
            {
                "id": "interleave_practice",
                "name": "交替练习",
                "summary": "打散题型，每 20 分钟换一类",
                "steps": ["把本单元题目按类型打散", "每 20 分钟换一类", "记录混淆点"],
                "applies_when": {"node_count_min": 3},
                "why": "单元内知识点多且相近，集中刷同一类会造成「会做但分不清」。",
                "tags": ["算法", "辨析"],
            }
        ],
    },
]


# ═══════════════════════════════════════
# 加载与校验
# ═══════════════════════════════════════


def _resolve_files(target: Path) -> list[Path]:
    """把「目录或单文件」解析成待读文件列表（稳定顺序）。"""
    if target.is_file():
        return [target]
    if not target.is_dir():
        return []
    files = {p.resolve(): p for p in target.glob("*.yaml")}
    files.update({p.resolve(): p for p in target.glob("*.yml")})
    return [files[key] for key in sorted(files)]


def _validate_conditions(
    conditions: Any, *, method_id: str, source: str
) -> dict[str, Any]:
    """校验 ``applies_when`` —— 未知字段、类型不对、难度区间反了一律报错。"""
    if conditions is None:
        return {}
    if not isinstance(conditions, dict):
        raise MethodLibraryError(
            f"方法 {method_id}（{source}）的 applies_when 必须是映射"
        )

    for key, value in conditions.items():
        if key not in VALID_CONDITION_FIELDS:
            raise MethodLibraryError(
                f"方法 {method_id}（{source}）的 applies_when 出现未知字段：{key!r}；"
                f"允许的字段：{'、'.join(sorted(VALID_CONDITION_FIELDS))}"
            )
        if key in _NEED_FIELDS and not isinstance(value, bool):
            raise MethodLibraryError(
                f"方法 {method_id}（{source}）的 {key} 必须是 true/false，实际是 {value!r}"
            )
        if key == "chapters":
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise MethodLibraryError(
                    f"方法 {method_id}（{source}）的 chapters 必须是字符串列表"
                )
        if key == "tags_any":
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise MethodLibraryError(
                    f"方法 {method_id}（{source}）的 tags_any 必须是字符串列表"
                )
        if key in {"difficulty_min", "difficulty_max", "node_count_min", "total_minutes_min"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise MethodLibraryError(
                    f"方法 {method_id}（{source}）的 {key} 必须是数字，实际是 {value!r}"
                )

    low = conditions.get("difficulty_min")
    high = conditions.get("difficulty_max")
    if low is not None and high is not None and float(low) > float(high):
        raise MethodLibraryError(
            f"方法 {method_id}（{source}）的难度区间反了："
            f"difficulty_min={low} > difficulty_max={high}"
        )
    return dict(conditions)


def _parse_method(
    raw: Any, *, kind: str, label: str, source: str
) -> Method:
    if not isinstance(raw, dict):
        raise MethodLibraryError(f"方法库 {source} 里的条目必须是映射：{raw!r}")

    method_id = str(raw.get("id") or "").strip()
    if not method_id:
        raise MethodLibraryError(f"方法库 {source} 里有缺少必填字段 id 的条目")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise MethodLibraryError(f"方法 {method_id}（{source}）缺少必填字段：name")
    summary = str(raw.get("summary") or "").strip()
    if not summary:
        raise MethodLibraryError(f"方法 {method_id}（{source}）缺少必填字段：summary")
    why = str(raw.get("why") or "").strip()
    if not why:
        raise MethodLibraryError(f"方法 {method_id}（{source}）缺少必填字段：why")

    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise MethodLibraryError(
            f"方法 {method_id}（{source}）的 steps 必须是非空列表（空步骤等于没方法）"
        )
    steps = [str(s).strip() for s in steps_raw if str(s).strip()]
    if not steps:
        raise MethodLibraryError(f"方法 {method_id}（{source}）的 steps 全为空字符串")

    tags_raw = raw.get("tags") or []
    if not isinstance(tags_raw, list):
        raise MethodLibraryError(f"方法 {method_id}（{source}）的 tags 必须是列表")

    return Method(
        id=method_id,
        name=name,
        kind=kind,
        steps=steps,
        applies_when=_validate_conditions(
            raw.get("applies_when"), method_id=method_id, source=source
        ),
        why=why,
        summary=summary,
        tags=[str(t) for t in tags_raw],
        label=label,
    )


def _load_file(path: Path) -> tuple[str, str, list[Method]]:
    """读一个文件 → ``(kind, label, methods)``；数据不合法直接抛错。"""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise MethodLibraryError(f"方法库文件无法解析：{path.name}（{exc}）") from exc
    if not isinstance(data, dict):
        raise MethodLibraryError(f"方法库文件顶层必须是映射：{path.name}")

    kind = str(data.get("kind") or "").strip()
    if not kind:
        raise MethodLibraryError(f"方法库文件缺少必填字段 kind：{path.name}")
    if kind not in VALID_KINDS:
        raise MethodLibraryError(
            f"方法库文件 {path.name} 的 kind 不合法：{kind!r}；"
            f"允许的类别：{'、'.join(sorted(VALID_KINDS))}"
        )
    label = str(data.get("label") or "").strip()

    rows = data.get("methods")
    if not isinstance(rows, list) or not rows:
        raise MethodLibraryError(f"方法库文件 {path.name} 的 methods 必须是非空列表")

    methods = [
        _parse_method(row, kind=kind, label=label, source=path.name) for row in rows
    ]
    return kind, label, methods


def load_methods(path: Optional[Path] = None) -> list[Method]:
    """读取方法库（目录或单文件）。

    目录缺失 / 没有任何方法文件时使用**内置最小库**并记日志 —— 不静默返回空
    （空推荐看起来像"没有方法可用"，与"库坏了"分不清）。
    """
    target = Path(path) if path is not None else Path(METHODS_DIR)
    files = _resolve_files(target)
    if not files:
        logger.info(f"方法库目录缺失或为空，使用内置最小库：{target}")
        files = []
        methods: list[Method] = []
        for entry in _BUILTIN:
            for row in entry["methods"]:
                methods.append(
                    _parse_method(
                        row,
                        kind=str(entry["kind"]),
                        label=str(entry.get("label") or ""),
                        source="<builtin>",
                    )
                )
        return methods

    out: list[Method] = []
    seen: dict[str, str] = {}
    for file_path in files:
        _, _, rows = _load_file(file_path)
        for method in rows:
            if method.id in seen:
                raise MethodLibraryError(
                    f"方法 id 重复：{method.id}（{seen[method.id]} 与 {file_path.name}）"
                )
            seen[method.id] = file_path.name
            out.append(method)
    return out


def describe_methods(path: Optional[Path] = None) -> dict[str, Any]:
    """方法库概览：条数、各类别条数、各类别名（诊断与「方法库」页用）。"""
    methods = load_methods(path)
    kinds: dict[str, int] = {}
    labels: dict[str, str] = {}
    for method in methods:
        kinds[method.kind] = kinds.get(method.kind, 0) + 1
        if method.label:
            labels[method.kind] = method.label
    return {
        "count": len(methods),
        "kinds": kinds,
        "labels": labels,
        "ids": [m.id for m in methods],
    }


# ═══════════════════════════════════════
# 匹配
# ═══════════════════════════════════════


def _need_value(features: dict[str, Any], field_name: str) -> bool:
    """``needs_memory`` 之类的布尔信号：直接给或从别名信号推。"""
    if field_name in features:
        return bool(features[field_name])
    for signal in _NEED_SIGNALS.get(field_name, ()):
        if signal in features:
            return bool(features[signal])
    return False


def _check_conditions(
    features: dict[str, Any], conditions: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """返回 ``(命中的必要条件说明, 未满足的条件说明)``。

    加分项（``tags_any``）不在这里判 —— 它不参与排除。
    """
    hits: list[str] = []
    misses: list[str] = []

    for key, expected in conditions.items():
        if key in _BONUS_FIELDS:
            continue
        if key in _NEED_FIELDS:
            actual = _need_value(features, key)
            if actual == bool(expected):
                hits.append(f"{key}={expected}")
            else:
                misses.append(f"{key} 要求 {expected}，实际 {actual}")
            continue
        if key == "difficulty_min":
            actual = float(features.get("avg_difficulty") or 0)
            if actual >= float(expected):
                hits.append(f"难度 {actual} ≥ {expected}")
            else:
                misses.append(f"难度 {actual} < 下限 {expected}")
            continue
        if key == "difficulty_max":
            actual = float(features.get("avg_difficulty") or 0)
            if actual <= float(expected):
                hits.append(f"难度 {actual} ≤ {expected}")
            else:
                misses.append(f"难度 {actual} > 上限 {expected}")
            continue
        if key == "node_count_min":
            actual = int(features.get("node_count") or 0)
            if actual >= int(expected):
                hits.append(f"知识点 {actual} 个 ≥ {expected}")
            else:
                misses.append(f"知识点 {actual} 个 < {expected}")
            continue
        if key == "total_minutes_min":
            actual = float(features.get("total_minutes") or 0)
            if actual >= float(expected):
                hits.append(f"总时长 {int(actual)} 分钟 ≥ {expected}")
            else:
                misses.append(f"总时长 {int(actual)} 分钟 < {expected}")
            continue
        if key == "chapters":
            chapter = str(features.get("chapter") or "")
            if chapter in {str(c) for c in expected}:
                hits.append(f"章节命中：{chapter}")
            else:
                misses.append(f"章节 {chapter} 不在 {expected}")
            continue

    return hits, misses


def match(
    features: dict[str, Any],
    methods: Optional[list[Method]] = None,
    limit: int = 3,
) -> list[MethodMatch]:
    """按单元特征给方法打分，返回前 ``limit`` 条（确定性排序）。

    打分 = 必要条件命中数 + (标签命中 ? 1 : 0)；同分按 ``method.id`` 升序 ——
    同一单元两次推荐必须是同一顺序，否则学生无法复现。
    """
    library = methods if methods is not None else load_methods()
    unit_tags = {str(t) for t in (features.get("tags") or [])}
    hits: list[MethodMatch] = []

    for method in library:
        conditions = method.applies_when or {}
        if not conditions:
            # 一条条件都没写 → 说不出为什么推荐 → 不出（宁缺毋滥）
            continue

        matched, misses = _check_conditions(features, conditions)
        if misses:
            # 必要条件不满足 → 排除（tags_any 不在 misses 里，它只是加分项）
            continue

        tag_expected = {str(t) for t in (conditions.get("tags_any") or [])}
        tag_hit = sorted(unit_tags & tag_expected)
        if tag_hit:
            matched.append("标签命中：" + "、".join(tag_hit))

        score = float(len(_check_conditions(features, conditions)[0]))
        if tag_hit:
            score += 1.0
        if score <= 0:
            continue

        chapter = str(features.get("chapter") or "")
        reason_bits = list(matched)
        if chapter:
            reason_bits.insert(0, f"单元「{chapter}」")
        hits.append(
            MethodMatch(
                method=method,
                score=round(score, 2),
                matched=matched,
                reason="；".join(reason_bits),
            )
        )

    hits.sort(key=lambda m: (-m.score, m.method.id))
    return hits[: max(0, int(limit))]
