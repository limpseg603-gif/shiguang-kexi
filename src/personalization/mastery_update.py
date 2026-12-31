"""掌握度回写 —— 把成绩变成图谱节点的掌握度（2026-09-21，P4-6 / 亮点二）。

## 它闭合了哪个环

亮点二是一个闭环：**学习结果 → 掌握度 → 反哺下一次计划**。本模块是中间那一环。

没有它，``study_planner`` 的 ``mastery`` 入参只能靠人手工填 —— 那「个性化」就成了一次性的：
计划排完就固化了，学生学得怎么样不会再影响下一次排程。

反哺的三处（都是既有能力，本模块只负责把数据准备好）：
  1. 学习方案的**路径剪枝**（已掌握的节点不再排）；
  2. **学时预算**（缺口变小 → 能排的东西变多）；
  3. **复习队列优先级**（配合 ``retention.py`` 的权重）。

## 三条不肯让步的规则

1. **不杜撰节点**（对应断言 A1）。成绩要落到图谱**真实节点**上，靠名称匹配；
   匹配不上或**歧义**（同时命中多个）就如实进 ``unmapped``，绝不硬塞。
   塞错的代价是学生的掌握度凭空变化 —— 比不更新更糟。
2. **一次成绩不能定生死**。用**加权融合**而不是覆盖：新证据与既有估计按权重合并。
   单次满分不该把掌握度推到 1.0 —— 那会让学习方案把这一块整个剪掉，
   而它其实只是「这次考得好」。
3. **回写要有据可查**。每次更新记下「来源 / 权重 / 改前 / 改后 / 依据的原始名称」，
   否则学生只看到掌握度变了，不知道凭什么。

## 权重怎么来

``w = 来源可信度 × 时间衰减``，再与既有估计的「证据强度」融合：

* 来源：复习得分（真实行为）> 自测成绩 > 手工录入；
* 时间：半衰期 30 天 —— 两个月前的成绩不该和昨天的一样重；
* 证据量：既有估计的强度随历史条数增长，避免「一条新成绩推翻全部历史」。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder

#: 掌握度存储（节点 → 掌握度 + 已应用的证据 id + 变更历史）
STORE_FILE = settings.data_dir / "mastery.json"

#: 不同来源的可信度。
#: ``study_session`` 排在最末**是刻意的** —— 学习时长只说明「投入」，
#: 不说明「学会了」，它不该比学生自填的判断更可信，更不该比测评得分可信。
SOURCE_WEIGHT = {
    "review": 1.0,
    "practice": 0.8,
    "manual": 0.6,
    "study_session": 0.45,
}
DEFAULT_SOURCE_WEIGHT = 0.5
#: 既有估计相当于多少条证据 —— 越大越「不容易被单条新成绩带跑」
PRIOR_STRENGTH = 3.0
#: 先验强度随历史证据数增长，但**必须有上界**。
#: 无上界时，积了 50 条证据的节点会把既有估计权重推到 150+，此后任何新成绩的
#: 影响都不到 1% —— 掌握度等于被冻结在旧值上。这比「更新得太快」更糟：
#: 学生会觉得「怎么学都不动」，而系统看起来一切正常（2026-09-21 实测发现，
#: 一次 92 分的作业只让掌握度从 0.6 涨到 0.6376）。
PRIOR_HISTORY_CAP = 6
#: 成绩时间衰减的半衰期（天）
HALF_LIFE_DAYS = 30.0
#: 掌握度的上限。留一点余量：**掌握度 1.0 会让路径剪枝把这块整块切掉**，
#: 而一次满分只说明「这次考得好」，不说明「不用再看了」。
MASTERY_CEIL = 0.98
MASTERY_FLOOR = 0.05


class MasteryUpdateError(RuntimeError):
    """掌握度回写失败（存储损坏等）。"""


# ═══════════════════════════════════════
# 证据
# ═══════════════════════════════════════


@dataclass
class Evidence:
    """一条成绩证据。"""

    label: str                 # 原始名称（作业标题 / 知识点名 / 自测主题）
    score: float               # 0~1
    source: str = "manual"     # review | practice | manual
    at: str = ""               # ISO 时间
    node_id: str = ""          # 已知节点时可直填；否则靠 label 匹配
    evidence_id: str = ""      # 幂等键：同一份作业重复导入不叠加

    def __post_init__(self) -> None:
        self.score = max(0.0, min(1.0, float(self.score)))
        if self.source not in SOURCE_WEIGHT:
            self.source = "manual"
        if not self.at:
            self.at = datetime.now().isoformat(timespec="seconds")
        if not self.evidence_id:
            self.evidence_id = f"{self.source}:{self.label}:{self.at[:10]}"


def match_node(name: str) -> Optional[str]:
    """把名称匹配到图谱节点 id。

    **匹配不上、或歧义（同时命中多个）时返回 ``None``** —— 调用方据此把它放进
    ``unmapped`` 如实呈现。绝不「挑一个差不多的」：掌握度是会被下游当成
    「已掌握」而剪掉整块内容的，塞错比不更新更糟。
    """
    text = (name or "").strip()
    if not text:
        return None

    # ① 本身是节点 id
    if kg_builder.get_node(text):
        return text

    nodes = kg_builder.get_all_nodes()

    # ② 名称完全一致
    exact = [n.id for n in nodes if n.name == text]
    if len(exact) == 1:
        return exact[0]

    # ③ 单向包含 —— 只有唯一命中才算，多个命中说明有歧义
    contains = [n.id for n in nodes if text in n.name or n.name in text]
    if len(contains) == 1:
        return contains[0]

    return None


def time_decay(at: str, *, now: Optional[datetime] = None) -> float:
    """成绩的时间衰减系数：半衰期 30 天。解析不了就按「不衰减」处理并留痕。"""
    try:
        moment = datetime.fromisoformat(str(at))
    except ValueError:
        return 1.0
    now = now or datetime.now()
    age_days = max(0.0, (now - moment).total_seconds() / 86400.0)
    return 0.5 ** (age_days / HALF_LIFE_DAYS)


def evidence_weight(ev: Evidence, *, now: Optional[datetime] = None) -> float:
    base = SOURCE_WEIGHT.get(ev.source, DEFAULT_SOURCE_WEIGHT)
    return round(base * time_decay(ev.at, now=now), 6)


# ═══════════════════════════════════════
# 融合
# ═══════════════════════════════════════


@dataclass
class MasteryUpdate:
    mastery: dict[str, float] = field(default_factory=dict)
    changes: list[dict[str, Any]] = field(default_factory=list)
    unmapped: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "mastery": {k: round(v, 4) for k, v in sorted(self.mastery.items())},
            "changes": self.changes,
            "unmapped": self.unmapped,
            "skipped": self.skipped,
            "summary": self.summary,
        }


def _clamp(value: float) -> float:
    return max(MASTERY_FLOOR, min(MASTERY_CEIL, value))


def fuse(
    base: dict[str, float],
    evidence: Iterable[Evidence],
    *,
    applied_ids: Optional[set[str]] = None,
    history_count: Optional[dict[str, int]] = None,
    now: Optional[datetime] = None,
) -> MasteryUpdate:
    """把证据融合进既有掌握度（不落盘，纯计算）。

    融合公式（按节点分组后）：

        new = (old × w_prior + Σ(score_i × w_i)) / (w_prior + Σ w_i)

    其中 ``w_prior`` 随该节点的历史证据条数增长 —— 学得越久、证据越多，
    越不容易被一条新成绩带跑。没有既有估计时 ``w_prior = 0``（完全由证据决定）。
    """
    now = now or datetime.now()
    applied_ids = applied_ids or set()
    history_count = history_count or {}

    result = MasteryUpdate(mastery={k: float(v) for k, v in (base or {}).items()})
    buckets: dict[str, list[Evidence]] = {}

    for ev in evidence:
        if ev.evidence_id in applied_ids:
            result.skipped.append(ev.evidence_id)
            continue
        node_id = ev.node_id or match_node(ev.label)
        if not node_id:
            result.unmapped.append({
                "label": ev.label,
                "score": round(ev.score, 3),
                "source": ev.source,
                "reason": "图谱里找不到对应知识点（或名称有歧义）—— 未回写",
            })
            continue
        buckets.setdefault(node_id, []).append(ev)

    for node_id in sorted(buckets):
        node = kg_builder.get_node(node_id)
        node_name = node.name if node else node_id
        old = result.mastery.get(node_id)
        weighted_sum = 0.0
        weight_total = 0.0
        used: list[dict[str, Any]] = []
        for ev in buckets[node_id]:
            w = evidence_weight(ev, now=now)
            weighted_sum += ev.score * w
            weight_total += w
            used.append({
                "label": ev.label,
                "score": round(ev.score, 3),
                "source": ev.source,
                "weight": round(w, 4),
                "evidence_id": ev.evidence_id,
            })

        if weight_total <= 0:
            continue

        if old is None:
            # 没有既有估计 → 权重全给证据
            w_prior = 0.0
            new_value = weighted_sum / weight_total
        else:
            # 既有估计的强度随该节点的历史证据条数增长：学得越久、证据越多，
            # 越不容易被一条新成绩带跑。但增长**有上界**（见 PRIOR_HISTORY_CAP）——
            # 否则长期使用的节点会把新成绩完全淹没。
            w_prior = PRIOR_STRENGTH * (
                1.0 + min(history_count.get(node_id, 0), PRIOR_HISTORY_CAP)
            )
            new_value = (old * w_prior + weighted_sum) / (w_prior + weight_total)
        new_value = _clamp(new_value)

        result.mastery[node_id] = round(new_value, 4)
        result.changes.append({
            "node_id": node_id,
            "node_name": node_name,
            "old": None if old is None else round(old, 4),
            "new": round(new_value, 4),
            "delta": None if old is None else round(new_value - old, 4),
            "prior_weight": round(w_prior, 3),
            "evidence": used,
            "reason": (
                f"{len(used)} 条证据按权重融合"
                + (f"，既有估计权重 {round(w_prior, 2)}" if w_prior else "（无既有估计）")
            ),
        })

    applied = len(result.changes)
    result.summary = (
        f"回写 {applied} 个知识点（共 {sum(len(v) for v in buckets.values())} 条证据）；"
        f"跳过重复 {len(result.skipped)} 条；"
        f"{len(result.unmapped)} 条无法对应到图谱知识点"
    )
    return result


# ═══════════════════════════════════════
# 持久化
# ═══════════════════════════════════════


class MasteryStore:
    """掌握度存储：``data/mastery.json``。

    存三样东西：当前掌握度、已应用的证据 id（幂等键）、以及变更历史（可追溯）。

    ⚠️ 2026-11-09：**幂等键改用独立字段 `applied_ids`，不再复用 `applied`**。
       事故：同一个文件里还有另一个入口 ``mastery_store.py``（它自称「唯一读写入口」），
       把 ``applied`` 定义成**记录字典列表** ``[{"node_id":…, "at":…}]``；
       而这里曾是 ``applied_ids=set(doc["applied"])`` —— 于是只要用户用过
       ``/api/student/mastery/apply-evidence``（写入 dict），
       学习计时结束时的掌握度回写就会抛 ``TypeError: unhashable type: 'dict'``，
       并被 ``study_session._apply_mastery`` 的兜底吞成一条 WARNING。
       实测：``data/mastery.json`` 的 ``applied`` 就是 27 个 dict，回写 100% 失败。
       现在两边各管各的键：``applied`` 归 ``mastery_store``（留痕，人看），
       ``applied_ids`` 归本类（幂等键，程序用）。``load()`` 会从旧 dict 行里
       尽量回收 ``evidence_id``，缺这个字段的老记录只能放弃幂等（不能凭空编一个 id）。
    """

    DATA_FILE = STORE_FILE

    def load(self) -> dict[str, Any]:
        if not self.DATA_FILE.exists():
            return {"mastery": {}, "applied": [], "applied_ids": [], "history": []}
        try:
            doc = json.loads(self.DATA_FILE.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise MasteryUpdateError(f"掌握度存储损坏：{exc}") from exc
        doc.setdefault("mastery", {})
        doc.setdefault("applied", [])
        doc.setdefault("history", [])
        doc["applied_ids"] = self._ids_from(doc)
        return doc

    @staticmethod
    def _ids_from(doc: dict[str, Any]) -> list[str]:
        """幂等键列表 —— 只认 ``applied_ids``；老文件从 ``applied`` 的 dict 行里回收。

        容忍三种历史形状（都是在真文件里见过的）：
          ① 新版：``applied_ids`` 是字符串列表 → 原样使用
          ② 旧版：``applied`` 是 dict 行且带 ``evidence_id`` → 回收成 id
          ③ 更旧：``applied`` 是字符串列表（本类早期写过） → 直接当 id
        其它形状（缺 ``evidence_id`` 的 dict、数字等）一律跳过，不编造 id。
        """
        out: list[str] = []
        raw_ids = doc.get("applied_ids")
        if isinstance(raw_ids, list):
            out.extend(str(x) for x in raw_ids if isinstance(x, (str, int, float)))
        raw = doc.get("applied")
        if isinstance(raw, list):
            for row in raw:
                if isinstance(row, str):
                    out.append(row)
                elif isinstance(row, dict):
                    eid = row.get("evidence_id")
                    if isinstance(eid, str) and eid:
                        out.append(eid)
        # 去重但保序：证据 id 是幂等键，顺序只影响可读性
        seen: set[str] = set()
        return [x for x in out if not (x in seen or seen.add(x))]

    def save(self, doc: dict[str, Any]) -> None:
        self.DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        self.DATA_FILE.write_text(
            json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def current(self) -> dict[str, float]:
        """当前掌握度 —— 直接喂给 ``study_planner.plan(mastery=...)``。"""
        return {k: float(v) for k, v in self.load()["mastery"].items()}

    def history_counts(self) -> dict[str, int]:
        """每个知识点累计应用过多少条证据（决定先验强度）。"""
        return self._counts_from_history(self.load())

    def apply(
        self, evidence: Iterable[Evidence], *, now: Optional[datetime] = None
    ) -> MasteryUpdate:
        """应用证据：融合 → 持久化 → 返回可追溯的变更。

        幂等：``evidence_id`` 已应用过的会被跳过（同一份作业重复导入不叠加）。
        """
        doc = self.load()
        result = fuse(
            doc["mastery"], evidence,
            # 幂等键只认 applied_ids（见类文档里的事故记录）；
            # `applied` 是 mastery_store 的留痕字段，这里既不读也不写。
            applied_ids=set(doc["applied_ids"]),
            history_count=self._counts_from_history(doc),
            now=now,
        )

        doc["mastery"] = {k: round(v, 4) for k, v in result.mastery.items()}
        applied_new = [
            eid
            for row in result.changes
            for eid in (item["evidence_id"] for item in row["evidence"])
        ]
        doc["applied_ids"] = sorted(set(doc["applied_ids"]) | set(applied_new))
        if result.changes:
            doc["history"].append({
                "at": (now or datetime.now()).isoformat(timespec="seconds"),
                "changes": result.changes,
                "unmapped": result.unmapped,
            })
        self.save(doc)
        logger.info(f"📈 掌握度回写：{result.summary}")
        return result

    @staticmethod
    def _counts_from_history(doc: dict[str, Any]) -> dict[str, int]:
        """每个知识点累计应用过多少条证据。

        ⚠️ 落盘结构是 ``history: [{at, changes: [{node_id, evidence: [...]}], unmapped}]``
        —— 证据挂在 ``changes[i]["evidence"]`` 上，**不在 history 行上**。
        这里写错过一次（从 ``row["evidence"]`` 读），后果不只是数字不对：
        「先验强度」永远不增长，等于**「一次成绩定生死」的防护静默失效**。
        """
        counts: dict[str, int] = {}
        for row in doc.get("history", []):
            for change in row.get("changes") or []:
                node_id = change.get("node_id")
                if not node_id:
                    continue
                counts[node_id] = counts.get(node_id, 0) + len(change.get("evidence") or [])
        return counts


store = MasteryStore()


def evidence_from_reviews(at: Optional[datetime] = None) -> list[Evidence]:
    """把复习记录转成证据（A 类来源，已有真实数据）。

    复习得分是**真实行为数据**，在 ``SOURCE_WEIGHT`` 里权重最高。
    """
    try:
        from src.personalization.memory_scheduler import ebbinghaus
    except Exception:  # noqa: BLE001
        return []

    out: list[Evidence] = []
    for row in ebbinghaus.all_review_events():
        out.append(Evidence(
            label=row["node_name"],
            node_id=row["node_id"],
            score=float(row["score"]),
            source="review",
            at=row["at"] or (at or datetime.now()).isoformat(),
            evidence_id=f"review:{row['node_id']}:{str(row['at'])[:19]}",
        ))
    return out
