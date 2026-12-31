"""学习会话 —— 「这次学了多久」的唯一写入端，兼时长真实性闸门。

## 为什么时长不能信客户端

学生会（也可能不是故意）记错时长。若时长由前端上报，A 同学写个 600 分钟，
学习速度估计立刻失真，风险预测跟着给出错误结论。因此本模块的四条硬规则：

1. **服务端计时**：``start`` 时记下服务器时间，``finish`` 时用服务器时间差；
   **接口里根本不存在「我学了多久」这个输入项**。
2. **门槛由内容规模决定**：不是一刀切 10 分钟，而是按知识点的预计学时推出来
   （见 ``session_guard.guard_for``）——「根据学习内容设置不同学习时长」。
3. **没到门槛不落盘**：记了就会稀释速度估计，宁可保留 pending 让学生接着学。
4. **单日/跨度上限**：超出部分截断并如实说明，不静默接受。

## 为什么闸门写在这一层，而不是写在 API 端点里

端点只是 HTTP 壳。把门槛写在端点里，任何其它调用方（脚本、定时任务、
以后的移动端）都会绕过它。「能不能记」这件事必须由唯一的写入端裁决。

## 存储

``data/learning_sessions.json``::

    {"sessions": [...已结束...], "pending": {...进行中...}}

``sessions`` 里每条的 ``at``（结束时刻）与 ``minutes`` 是风险预测读取的契约字段，
改名会让 ``estimate_speed`` 静默读到 0。``pending`` 是**单条**而非列表：
同一时刻只该有一次学习，允许并发只会让「学到哪了」变得没有答案。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from src.config import settings
from src.personalization import session_guard

__all__ = [
    "SESSIONS_FILE",
    "StudySessionError",
    "load_sessions",
    "load_pending",
    "pending_sessions",
    "record_session",
    "start_session",
    "finish_session",
    "cancel_session",
    "minutes_accepted_today",
    "guard_for_node",
    "_apply_mastery",
]

#: 单次学习最长计入分钟数（超过即截断，见 session_guard 的跨度上限）
MAX_SESSION_MINUTES = 180
#: 单日最长计入分钟数（全局，跨知识点的兜底上限）
DAILY_CAP_MINUTES = 480
#: 内容门槛（字符数）：低于此长度视为「没有实质学习产物」
MIN_CONTENT_CHARS = 10
#: 未结束的学习会话超过这个时长视为失效（关掉浏览器忘了点结束）
STALE_HOURS = 6

#: 会话文件路径。**模块级变量**，测试靠 monkeypatch 它来隔离真实数据。
SESSIONS_FILE = Path(settings.data_dir) / "learning_sessions.json"


class StudySessionError(RuntimeError):
    """学习会话操作失败（节点无法确定 / 会话不存在 / 起点不可解析）。"""


# ═══════════════════════════════════════
# 读写
# ═══════════════════════════════════════

def _path() -> Path:
    # 每次现取模块变量：测试 patch 之后要立刻生效，不能在导入时定死
    return Path(SESSIONS_FILE)


def _load_doc() -> dict[str, Any]:
    path = _path()
    if not path.exists():
        return {"sessions": [], "pending": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StudySessionError(f"学习记录文件损坏：{path}（{exc}）") from exc
    if isinstance(data, list):  # 极早期格式：裸列表
        return {"sessions": [r for r in data if isinstance(r, dict)], "pending": None}
    doc = dict(data) if isinstance(data, dict) else {}
    rows = doc.get("sessions") or []
    doc["sessions"] = [row for row in rows if isinstance(row, dict)]
    pending = doc.get("pending")
    doc["pending"] = pending if isinstance(pending, dict) else None
    return doc


def _save_doc(doc: dict[str, Any]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def load_sessions() -> list[dict[str, Any]]:
    """已结束的学习会话（``at`` + ``minutes`` 可直接用于速度估计）。"""
    return list(_load_doc()["sessions"])


def load_pending() -> Optional[dict[str, Any]]:
    """进行中的学习会话；没有则为 ``None``。"""
    return _load_doc()["pending"]


def pending_sessions() -> list[dict[str, Any]]:
    """进行中的会话（列表形态，供只关心「有没有待结束」的调用方）。"""
    row = load_pending()
    return [row] if row else []


def minutes_accepted_today(
    node_key: Optional[str] = None, *, at: Optional[datetime] = None
) -> float:
    """今天已经**入账**的学习分钟数。

    ``node_key`` 给了就只统计该知识点的（别的课的时长不该吃掉本课额度）；
    不给则统计全部。只算结束的会话。
    """
    now = at or datetime.now()
    node_id = _resolve_node(node_key).id if node_key else None
    total = 0.0
    for row in load_sessions():
        if node_id is not None and row.get("node_id") != node_id:
            continue
        try:
            moment = datetime.fromisoformat(str(row.get("at") or ""))
        except ValueError:
            continue
        if moment.date() == now.date():
            total += float(row.get("minutes") or 0)
    return round(total, 1)


def record_session(
    node_id: str,
    minutes: float,
    *,
    at: Optional[datetime] = None,
    note: str = "",
) -> dict[str, Any]:
    """直接写入一条已结束的会话（脚本 / 补录用）。

    正常路径应走 ``start_session`` + ``finish_session``（服务端计时）。
    """
    now = at or datetime.now()
    row = {
        "id": f"ses_{uuid.uuid4().hex[:10]}",
        "node_id": node_id,
        "started_at": (now - timedelta(minutes=float(minutes))).isoformat(timespec="seconds"),
        "at": now.isoformat(timespec="seconds"),
        "minutes": round(float(minutes), 1),
        "elapsed_minutes": round(float(minutes), 1),
        "status": "finished",
        "note": note,
        "source": "manual",
    }
    doc = _load_doc()
    doc["sessions"].append(row)
    _save_doc(doc)
    logger.info(f"学习记录：{node_id} {row['minutes']} 分钟（补录）")
    return row


# ═══════════════════════════════════════
# 节点解析
# ═══════════════════════════════════════

def _resolve_node(key: str):
    """把 id 或名称解析成图谱节点。

    名称有歧义时**报错而不是挑一个**：猜错等于把时长记到别的知识点上，
    掌握度、复习计划、风险预测全跟着失真，而且没人看得出来。
    """
    from src.knowledge_graph.builder import kg_builder

    text = (key or "").strip()
    if not text:
        raise StudySessionError("缺少知识点")

    node = kg_builder.get_node(text) or kg_builder.find_by_name(text)
    if node is not None:
        return node

    hits = [
        n for n in kg_builder.get_all_nodes()
        if text in n.name or (len(n.name) >= 2 and n.name in text)
    ]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        names = "、".join(f"「{n.name}」" for n in hits[:4])
        raise StudySessionError(f"「{text}」有歧义，可能是 {names}，请说完整一点")
    raise StudySessionError(f"知识图谱里没有「{text}」")


def _estimated_hours(node) -> float:
    hours = getattr(node, "estimated_hours", None)
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def guard_for_node(node_key: str):
    """按 id 或名称取某知识点的时长闸门参数（供端点与测试直接查门槛）。"""
    node = _resolve_node(node_key)
    return session_guard.guard_for(node.id, node.name, _estimated_hours(node))


def _minutes_since(value: str, now: datetime) -> Optional[float]:
    try:
        moment = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return max(0.0, (now - moment).total_seconds() / 60.0)


def _drop_stale(doc: dict[str, Any], now: datetime) -> None:
    """清掉「忘了点结束」的陈旧 pending —— 否则学生永远开不了新的。"""
    pending = doc.get("pending")
    if not pending:
        return
    gap = _minutes_since(pending.get("started_at") or "", now)
    if gap is None or gap > STALE_HOURS * 60:
        logger.info(f"丢弃失效的学习会话（{pending.get('node_id')}，起点 {pending.get('started_at')}）")
        doc["pending"] = None


# ═══════════════════════════════════════
# 开始
# ═══════════════════════════════════════

def start_session(
    node_key: str,
    *,
    planned_minutes: Optional[float] = None,
    at: Optional[datetime] = None,
    force: bool = False,
) -> dict[str, Any]:
    """开始一次学习计时。

    返回 ``{"ok", "pending", "guard", "message", ["conflict"|"cooldown"]}``。
    被拒时 ``ok=False`` 且**不改动**已有 pending。

    ``force`` 只跳过冷却，**跳过不了门槛** —— 门槛衡量的是「学够了没有」，
    允许覆盖就等于允许作弊。
    """
    now = at or datetime.now()
    node = _resolve_node(node_key)
    guard = guard_for_node(node_key)

    doc = _load_doc()
    _drop_stale(doc, now)
    pending = doc.get("pending")

    if pending:
        if pending.get("node_id") == node.id:
            # 重复点「开始」：复用原会话，**不刷新起点**（否则计时器由点按次数控制）
            return {
                "ok": True,
                "resumed": True,
                "pending": pending,
                "guard": guard.to_dict(),
                "message": (
                    f"这次学习已经在计时了（从 {pending.get('started_at')} 开始）。"
                    f"学完点「结束」即可。"
                ),
            }
        other = pending.get("node_name") or pending.get("node_id")
        return {
            "ok": False,
            "conflict": True,
            "pending": pending,
            "guard": guard.to_dict(),
            "message": (
                f"「{other}」那次学习还没结束，先把它结束掉再开始新的。"
                f"同时跑两个计时，时长会记不清是谁的。"
            ),
        }

    last_end = doc.get("last_end_at")
    if last_end:
        gap = _minutes_since(last_end, now)
        cooldown = session_guard.cooldown_remaining(gap)
        if cooldown > 0 and not force:
            return {
                "ok": False,
                "cooldown": round(cooldown, 1),
                "pending": None,
                "guard": guard.to_dict(),
                "message": (
                    f"刚结束不久，先歇 {round(cooldown)} 分钟再开始 —— "
                    f"连点「结束 → 开始」凑时长的循环要挡住。"
                ),
            }

    row = {
        "id": f"ses_{uuid.uuid4().hex[:10]}",
        "node_id": node.id,
        "node_name": node.name,
        "started_at": now.isoformat(timespec="seconds"),
        "planned_minutes": planned_minutes,
        "attempts": 0,
        "status": "running",
    }
    doc["pending"] = row
    _save_doc(doc)
    logger.info(f"学习计时开始：{node.name}（{row['id']}）门槛 {round(guard.required_minutes)} 分钟")
    return {
        "ok": True,
        "pending": row,
        "guard": guard.to_dict(),
        "message": (
            f"开始计时。这次至少 {round(guard.required_minutes)} 分钟才算一次有效学习"
            f"（{guard.basis}）。"
        ),
    }


# ═══════════════════════════════════════
# 结束
# ═══════════════════════════════════════

def finish_session(
    node_key: Optional[str] = None,
    *,
    session_id: Optional[str] = None,
    content: str = "",
    note: str = "",
    at: Optional[datetime] = None,
) -> dict[str, Any]:
    """结束学习计时，按**服务端时间**结算分钟数。

    ``node_key`` / ``session_id`` 都可省略（那就在唯一的 pending 上结算）；
    给了就必须与 pending 对得上，否则报错 —— 不然「在 A 上点开始、在 B 上点结束」
    会静默把时长记给 B。

    ⚠️ 两个参数是**两种身份口径**：界面手里只有知识点名（``node_key``），
    HTTP 端点手里是会话 id（``session_id``）。曾经端点把会话 id 当 node_key 传，
    于是每次「结束」都被判成"记到别的知识点上了"（2026-11-01 修）。

    Raises:
        StudySessionError: 没有 pending / 节点或会话对不上 / 起点不可解析。
    """
    now = at or datetime.now()
    doc = _load_doc()
    pending = doc.get("pending")
    if not pending:
        raise StudySessionError("没有正在进行的计时，先点「开始学习」")

    if session_id:
        if str(pending.get("id") or "") != str(session_id):
            raise StudySessionError(
                f"会话对不上：当前进行中的是 {pending.get('id')}，"
                "可能已经在另一个页面结束过了"
            )
    elif node_key:
        node = _resolve_node(node_key)
        if pending.get("node_id") != node.id:
            name = pending.get("node_name") or pending.get("node_id")
            raise StudySessionError(
                f"这次计时记的是「{name}」，不是「{node.name}」—— 别把时长记到别的知识点上"
            )

    node_id = str(pending.get("node_id") or "")
    node_name = str(pending.get("node_name") or node_id)
    guard = guard_for_node(node_id)

    started = _minutes_since(pending.get("started_at") or "", now)
    if started is None:
        # 起点不可解析就不猜：作废并要求重新开始（猜出来的时长全是编的）
        doc["pending"] = None
        _save_doc(doc)
        raise StudySessionError("这次计时的开始时间记录已损坏，请重新点一次「开始学习」")

    elapsed = started
    # 单日「已入账」只统计同一知识点的，避免别的课的时长吃掉本课额度
    minutes_today = sum(
        float(row.get("minutes") or 0)
        for row in doc["sessions"]
        if row.get("node_id") == node_id
        and str(row.get("at") or "").startswith(now.date().isoformat())
    )
    verdict = session_guard.evaluate(
        guard=guard, elapsed_minutes=elapsed, minutes_today=minutes_today
    )

    if not verdict.accepted:
        pending["attempts"] = int(pending.get("attempts") or 0) + 1
        doc["pending"] = pending if verdict.keep_pending else None
        if not verdict.keep_pending:
            doc["last_end_at"] = now.isoformat(timespec="seconds")
        _save_doc(doc)
        logger.info(
            f"学习会话未通过（{verdict.level}）：{node_name} "
            f"elapsed={round(elapsed)} required={round(guard.required_minutes)}"
        )
        return {
            "ok": False,
            "applied_minutes": 0.0,
            "session": None,
            "pending": doc["pending"],
            "guard": guard.to_dict(),
            "verdict": verdict.to_dict(),
            "message": verdict.reason,
        }

    row = {
        "id": pending.get("id") or f"ses_{uuid.uuid4().hex[:10]}",
        "node_id": node_id,
        "node_name": node_name,
        "started_at": pending.get("started_at"),
        "at": now.isoformat(timespec="seconds"),
        "minutes": round(verdict.minutes, 1),
        "elapsed_minutes": round(elapsed, 1),
        "attempts": int(pending.get("attempts") or 0) + 1,
        "status": "finished",
        "note": note,
        "content_chars": len((content or "").strip()),
        "source": "timer",
    }
    doc["sessions"].append(row)
    doc["pending"] = None
    doc["last_end_at"] = now.isoformat(timespec="seconds")
    _save_doc(doc)
    logger.info(f"学习会话入账：{node_name} {row['minutes']} 分钟（{verdict.level}）")

    return {
        "ok": True,
        "applied_minutes": row["minutes"],
        "session": row,
        "pending": None,
        "guard": guard.to_dict(),
        "verdict": verdict.to_dict(),
        "mastery": _apply_mastery(node_id, verdict, guard, now),
        "message": verdict.reason,
    }


def _apply_mastery(node_id: str, verdict, guard, now: datetime) -> dict[str, Any]:
    """把一次有效学习折成掌握度证据（得分 ≤ 0.7，来源 study_session）。

    幂等键 = ``study_session:{节点}:{结束时刻}``：同一会话重复提交不会叠加；
    换一次真实会话（不同结束时刻）仍然生效 —— 幂等不等于「不再更新」。

    失败**不影响会话入账** —— 时长已经记下了，掌握度写不进去只是少一条证据，
    不该让学生的这次学习白费。但要如实报告失败原因，不能吞掉。
    """
    try:
        from src.personalization import mastery_update as mu

        score = session_guard.completion_score(minutes=float(verdict.minutes), guard=guard)
        evidence = mu.Evidence(
            label=guard.node_name,
            score=score,
            source="study_session",
            at=now.isoformat(timespec="seconds"),
            node_id=node_id,
            # 幂等键不含会话 id：同一节点同一结束时刻只入账一次
            evidence_id=f"study_session:{node_id}:{now.isoformat(timespec='seconds')}",
        )
        result = mu.store.apply([evidence], now=now)
        changes = [
            {
                "node_id": ch.get("node_id"),
                "before": ch.get("old"),
                "new": ch.get("new"),
            }
            for ch in getattr(result, "changes", [])
        ]
        return {"ok": True, "score": score, "changes": changes, "summary": result.summary}
    except Exception as exc:  # noqa: BLE001 - 掌握度写失败不该丢会话
        logger.warning(f"学习会话已入账，但掌握度回写失败：{type(exc).__name__}: {exc}")
        return {
            "ok": False,
            "note": f"会话已记录，但掌握度回写失败：{type(exc).__name__}: {exc}",
            "changes": [],
            "summary": "",
        }


# ═══════════════════════════════════════
# 取消
# ═══════════════════════════════════════

def cancel_session(session_id: Optional[str] = None) -> dict[str, Any]:
    """放弃这次计时，不记任何时长（不算失败，也不用等冷却）。"""
    doc = _load_doc()
    pending = doc.get("pending")
    if not pending:
        raise StudySessionError("没有正在进行的计时")
    if session_id and str(pending.get("id")) != str(session_id):
        raise StudySessionError(f"会话对不上：当前进行中的是 {pending.get('id')}")
    doc["pending"] = None
    _save_doc(doc)
    logger.info(f"学习计时已放弃：{pending.get('node_name') or pending.get('node_id')}")
    return {"ok": True, "session": pending}
