"""复习调度（艾宾浩斯离散间隔）—— 「什么时候提醒我」的唯一来源。

## 与保留率 R(t) 的分工（retention.py，2026-09-21 起）

* 本模块负责**产品行为**：按 ``[1, 2, 4, 7, 15, 30]`` 天的间隔调度复习提醒，
  按得分升降档；
* ``retention.py`` 负责**度量**：连续保留率 ``R(t) = exp(−Δt/S)``。
  两者读同一份数据、各自计算、**互不改写** —— 引入新模型不许悄悄改变
  学生的复习节奏（那会让人以为系统出问题了）。

## 两个曾经漏掉、现在被测试锁死的口径

1. **零 emoji**：``urgency``/``advice`` 是模板直接渲染的文本，历史上出现过
   ``'🔴 严重逾期'`` → 页面真的显示 emoji。现在 level（给前端上色）与
   urgency/advice（纯文字）拆开，两者都不允许带 emoji。
2. **单例不许缓存旧数据**（2026-09-21 踩坑）：脚本重置数据文件后，常驻服务
   的单例仍显示旧内容，看起来像「重置没生效」。现在每次读取都比对文件
   ``mtime``，外部改动下一次读取就能看到；自己写入后同步 mtime，不做无谓重载。

## 存储格式

``data/ebbinghaus_memory.json``：``{node_id: {node_id, node_name,
first_learned_at, last_reviewed_at, next_review_at, mastery_start,
mastery_estimate, review_count, review_history: [{date, score, interval_idx}]}}``。
磁盘上仍是纯字典；内存里包装成 :class:`MemoryEntry` 对象，方便调用方直接改
字段后 ``_save()``。旧文件（无 ``mastery_start``）读入时补默认值，不需要迁移。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from src.config import settings
from src.knowledge_graph.builder import kg_builder

__all__ = [
    "EBBINGHAUS_INTERVALS",
    "REVIEW_INTERVALS_DAYS",
    "MemoryEntry",
    "EbbinghausScheduler",
    "ebbinghaus",
]

#: 第 n 次复习距上次的天数
EBBINGHAUS_INTERVALS: tuple[int, ...] = (1, 2, 4, 7, 15, 30)
#: 旧名（项目早期文档与部分调用方沿用），与 :data:`EBBINGHAUS_INTERVALS` 同一来源
REVIEW_INTERVALS_DAYS = EBBINGHAUS_INTERVALS

#: 复习得分 ≥ 此值 → 间隔升档
_ADVANCE_SCORE = 0.8
#: 复习得分 < 此值 → 间隔降档
_FAIL_SCORE = 0.6


def _store_path() -> Path:
    return Path(settings.data_dir) / "ebbinghaus_memory.json"


def _parse(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class MemoryEntry:
    """单条复习记忆。**可变对象**：调度器与调用方直接改字段后 ``_save()``。"""

    def __init__(
        self,
        node_id: str,
        *,
        node_name: str = "",
        first_learned_at: str = "",
        last_reviewed_at: Optional[str] = None,
        next_review_at: str = "",
        mastery_start: float = 0.5,
        mastery_estimate: float = 0.0,
        review_count: int = 0,
        review_history: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.node_id = node_id
        self.node_name = node_name or node_id
        self.first_learned_at = first_learned_at
        self.last_reviewed_at = last_reviewed_at
        self.next_review_at = next_review_at
        self.mastery_start = float(mastery_start)
        self.mastery_estimate = float(mastery_estimate)
        self.review_count = int(review_count)
        self.review_history = list(review_history or [])

    @classmethod
    def from_dict(cls, data: dict[str, Any], node_id: str = "") -> "MemoryEntry":
        node_id = str(data.get("node_id") or node_id)
        return cls(
            node_id,
            node_name=str(data.get("node_name") or ""),
            first_learned_at=str(data.get("first_learned_at") or ""),
            last_reviewed_at=data.get("last_reviewed_at"),
            next_review_at=str(data.get("next_review_at") or ""),
            mastery_start=float(data.get("mastery_start", 0.5) or 0.5),
            mastery_estimate=float(data.get("mastery_estimate") or 0.0),
            review_count=int(data.get("review_count") or 0),
            review_history=[h for h in (data.get("review_history") or []) if isinstance(h, dict)],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_name": self.node_name,
            "first_learned_at": self.first_learned_at,
            "last_reviewed_at": self.last_reviewed_at,
            "next_review_at": self.next_review_at,
            "mastery_start": self.mastery_start,
            "mastery_estimate": self.mastery_estimate,
            "review_count": self.review_count,
            "review_history": self.review_history,
        }


class EbbinghausScheduler:
    """复习调度（读改写 ``data/ebbinghaus_memory.json``）。

    **mtime 感知**：文件被外部（脚本、另一个进程）改过 → 下一次读取自动重载；
    自己写入后同步 mtime，不做无谓重载。
    """

    #: 数据文件路径。**类属性**：测试 monkeypatch 它来隔离真实数据。
    DATA_FILE = _store_path()

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path is not None else Path(self.DATA_FILE)
        self._memories: Optional[dict[str, MemoryEntry]] = None
        self._loaded_mtime: float = 0.0
        # 急加载：实例一建好就能读 _memories；外部后续改动仍靠 mtime 感知重载
        self._ensure_loaded()

    # ── 存取（mtime 感知）──

    def _ensure_loaded(self) -> None:
        """按需加载；外部改过文件（mtime 变化）就重载。"""
        if not self._path.exists():
            self._memories = {}
            self._loaded_mtime = 0.0
            return
        mtime = self._path.stat().st_mtime
        if self._memories is not None and mtime == self._loaded_mtime:
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # 损坏必须报错：静默清空等于抹掉学生的复习进度
            raise RuntimeError(f"复习记忆文件损坏：{self._path}（{exc}）") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"复习记忆文件结构不对：{self._path}")
        self._memories = {
            str(k): MemoryEntry.from_dict(v, node_id=str(k))
            for k, v in data.items()
            if isinstance(v, dict)
        }
        self._loaded_mtime = mtime

    def _save(self) -> None:
        """把内存里的 ``_memories`` 写回文件，并同步 mtime（否则下次读白跑重载）。"""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v.to_dict() for k, v in (self._memories or {}).items()}
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)
        self._loaded_mtime = self._path.stat().st_mtime

    def _snapshot_data(self) -> dict[str, dict[str, Any]]:
        self._ensure_loaded()
        return {k: v.to_dict() for k, v in (self._memories or {}).items()}

    # ── 写入 ──

    def record_learning(
        self,
        node_id: str,
        node_name: str = "",
        mastery: float = 0.5,
        at: Optional[datetime] = None,
    ) -> MemoryEntry:
        """首次学习：建条目；下一次复习就是**今天**（学完当天巩固一遍）。
        已存在则只补缺失字段，不覆盖历史。
        """
        self._ensure_loaded()
        moment = at or datetime.now()
        node = kg_builder.get_node(node_id)
        entry = self._memories.get(node_id)
        if entry is None:
            entry = MemoryEntry(node_id)
            self._memories[node_id] = entry
        if not entry.node_name or entry.node_name == node_id:
            entry.node_name = node_name or (node.name if node else node_id)
        if not entry.first_learned_at:
            entry.first_learned_at = moment.isoformat(timespec="seconds")
        entry.mastery_start = float(mastery)
        entry.next_review_at = moment.isoformat(timespec="seconds")
        self._save()
        logger.info(f"复习记忆：记录学习 {node_id}")
        return entry

    def record_review(
        self, node_id: str, score: float = 0.8, at: Optional[datetime] = None
    ) -> dict[str, Any]:
        """记录一次复习：按得分升降间隔档位，返回结果与纯文字建议。

        得分 ≥ 0.8 升档、< 0.6 降档、其余保持。没有学过的节点**如实报**
        ``not_found``，不假装有历史。
        """
        self._ensure_loaded()
        entry = (self._memories or {}).get(node_id)
        if entry is None:
            return {
                "status": "not_found",
                "node_id": node_id,
                "interval_days": None,
                "advice": "这个知识点还没有学习记录，先记录学习再来复习",
            }

        moment = at or datetime.now()
        score = max(0.0, min(1.0, float(score)))
        history = entry.review_history
        current_idx = int(history[-1].get("interval_idx", 0)) if history else 0
        if score >= _ADVANCE_SCORE:
            step, status = 1, "advanced"
        elif score < _FAIL_SCORE:
            step, status = -1, "retreated"
        else:
            step, status = 0, "held"
        next_idx = max(0, min(current_idx + step, len(EBBINGHAUS_INTERVALS) - 1))
        interval_days = EBBINGHAUS_INTERVALS[next_idx]

        history.append({
            "date": moment.isoformat(timespec="seconds"),
            "score": round(score, 2),
            "interval_idx": next_idx,
        })
        entry.review_count += 1
        entry.last_reviewed_at = moment.isoformat(timespec="seconds")
        entry.next_review_at = (
            moment + timedelta(days=interval_days)
        ).isoformat(timespec="seconds")
        entry.mastery_estimate = round(score, 2)
        self._save()

        if status == "advanced":
            advice = f"记得不错，下次复习间隔拉长到 {interval_days} 天"
        elif status == "retreated":
            advice = f"这次没记住，间隔缩回 {interval_days} 天，先把这个知识点补上"
        else:
            advice = f"基本记住，保持节奏，{interval_days} 天后再来"
        return {
            "status": status,
            "node_id": node_id,
            "interval_days": interval_days,
            "advice": advice,
            "next_review_at": entry.next_review_at,
        }

    # ── 查询 ──

    @staticmethod
    def _review_level(delta_days: float) -> str:
        """逾期程度三档：``today``（今天到期）/ ``due`` / ``critical``。

        阈值只跟逾期天数走，前端按 level 上色，不靠猜文本。
        """
        if delta_days < 1:
            return "today"
        if delta_days < 4:
            return "due"
        return "critical"

    def get_today_reviews(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """今天该复习的条目（逾期越久越靠前）。

        ``urgency`` 是**纯文字**（零 emoji 硬约束）；上色用 ``level``。
        """
        moment = now or datetime.now()
        out: list[dict[str, Any]] = []
        self._ensure_loaded()
        for node_id, entry in (self._memories or {}).items():
            due = _parse(entry.next_review_at)
            if due is None or due > moment:
                continue
            delta_days = max(0.0, (moment - due).total_seconds() / 86400.0)
            level = self._review_level(delta_days)
            whole_days = int(delta_days)
            if level == "today":
                urgency = "今天该复习了"
            elif level == "due":
                urgency = f"已逾期 {whole_days} 天，尽快安排"
            else:
                urgency = f"严重逾期 {whole_days} 天，优先补上"
            out.append({
                "node_id": node_id,
                "node_name": entry.node_name,
                "due_at": due.isoformat(timespec="seconds"),
                "overdue_days": whole_days,
                "level": level,
                "urgency": urgency,
                "review_count": entry.review_count,
                "mastery_estimate": entry.mastery_estimate,
            })
        out.sort(key=lambda row: (-row["overdue_days"], row["node_id"]))
        return out

    def due_reviews(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """``get_today_reviews`` 的别名（既有调用方沿用旧名）。"""
        return self.get_today_reviews(now)

    def next_review_at(self, node_id: str) -> Optional[datetime]:
        self._ensure_loaded()
        entry = (self._memories or {}).get(node_id)
        return _parse(entry.next_review_at) if entry else None

    def all_review_events(self) -> list[dict[str, Any]]:
        """全部复习事件（``[{node_id, node_name, score, at}]``）。

        掌握度回写（``mastery_update.evidence_from_reviews``）的原料：
        复习得分是真实行为数据，权重最高。
        """
        self._ensure_loaded()
        out: list[dict[str, Any]] = []
        for node_id, entry in (self._memories or {}).items():
            for item in entry.review_history:
                out.append({
                    "node_id": node_id,
                    "node_name": entry.node_name,
                    "score": float(item.get("score", 0.5)),
                    "at": item.get("date") or "",
                })
        out.sort(key=lambda row: row["at"])
        return out

    def all_learning_timestamps(self) -> list[datetime]:
        """所有学习/复习时间点（风险预测用它估「有没有在学」）。

        只给时间点、不带时长 —— 真实时长来自 ``study_session``（服务端计时），
        两者不混用，否则「复习一次」会被当成「学了 30 分钟」。
        """
        self._ensure_loaded()
        stamps: list[datetime] = []
        for entry in (self._memories or {}).values():
            for value in (entry.first_learned_at, entry.last_reviewed_at):
                parsed = _parse(value)
                if parsed:
                    stamps.append(parsed)
            for row in entry.review_history:
                parsed = _parse(row.get("date"))
                if parsed:
                    stamps.append(parsed)
        return sorted(stamps)

    def get_stats(self) -> dict[str, Any]:
        """概览（学情页与 pace_tracker 用）。"""
        self._ensure_loaded()
        entries = list((self._memories or {}).values())
        total = len(entries)
        mastered = sum(1 for e in entries if e.mastery_estimate >= _ADVANCE_SCORE)
        today = self.get_today_reviews()
        return {
            "total_knowledge_points": total,
            "mastered": mastered,
            "mastery_rate": round(mastered / total, 3) if total else 0.0,
            "today_reviews": len(today),
            "at_risk": sum(1 for row in today if row["level"] == "critical"),
        }

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """原始快照（学情页直接读，不做二次加工）。"""
        return self._snapshot_data()


#: 全局单例
ebbinghaus = EbbinghausScheduler()
