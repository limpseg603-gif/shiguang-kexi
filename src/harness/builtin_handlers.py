"""
内置 Skill Handlers — 内置技能的真实执行体（解决缺陷 D1）

所有 handler 统一签名:
    async def handler(step: PlanStep, context: StepContext) -> Any

约束:
- 重型依赖（knowledge_graph / agents / connectors / rag）一律在函数体内
  惰性 import，避免循环导入与启动开销
- KG 查询为本地同步操作，直接调用即可（无 IO 阻塞）
- ⚠️ **本模块不再有 placeholder handler**（2026-10-08 D2 清理，
  2026-10-26 补齐最后 5 个漏挂的）：
  曾经的 `rag.*` / `cx.*` / `orchestrator.*` 占位已全部换成真实实现。
  新增技能若确实尚未实现，**如实返回 `status="not_implemented"` 并说明原因**，
  不要写「将在 Phase X 实现」这类会随项目推进变成假话的文案。
- 注册纪律：**handler 写好还必须登记进 ``BUILTIN_HANDLERS``**。
  2026-10-25 恢复事故里 ``schedule.read_courses`` / ``schedule.import_courses``
  两个执行体在文件里、却漏了登记 —— 于是技能被判定「未实现」，
  而且因为编排器当时把 not_implemented 当完成，界面上看不出任何异常。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from loguru import logger

from src.harness.dataflow import StepContext
from src.llm.schemas import PlanStep

SkillHandler = Callable[[PlanStep, StepContext], Awaitable[Any]]


# ═══════════════════════════════════════
# 公共工具
# ═══════════════════════════════════════

def resolve_kg_node_id(topic: str) -> str:
    """将自然语言主题解析为 KG 节点 ID

    解析顺序：已是节点 ID → name 精确匹配 → name 子串匹配 → 原样兜底
    （KG 以英文 ID 建图，意图解析产出多为中文名，直接查询必返回空）

    ⚠️ **空 topic 不再回落到 ``"dp"``**（2026-10-10 修 D7）：
    旧实现在 ``not topic`` 时返回 ``"dp"``（动态规划）。而意图解析的确定性分支
    原本不产出 topic —— 于是「帮我出几道快速排序的练习题」会**静默**按动态规划
    查前置知识（dp 的前置 = 递归与分治）并注入出题 prompt。这属于
    「静默错了，而不是报错」，比返回空更危险。
    现在返回 ``""``（未指定），上游据此**不注入**任何知识结构；
    对「必须指定知识点」的场景，规划器已改走澄清（见 ``planner._plan_exercise_gen``）。
    """
    topic = (topic or "").strip()
    if not topic:
        logger.info("KG 查询：未指定知识点 —— 不猜测，返回空（跳过图谱查询）")
        return ""

    from src.knowledge_graph.builder import kg_builder

    kg_builder.load()
    if topic in kg_builder.graph:
        return topic

    norm = topic.strip().lower()
    nodes = kg_builder.get_all_nodes()
    for node in nodes:
        if node.name.strip().lower() == norm:
            return node.id
    for node in nodes:
        name_norm = node.name.strip().lower()
        if norm in name_norm or name_norm in norm:
            return node.id

    logger.warning(f"KG 节点解析失败: 「{topic}」无匹配节点，按原文查询")
    return topic


def _serialize_kg_result(result: Any) -> Any:
    """KGNode / (KGNode, relation) 结果 → 可 JSON 序列化的 dict 结构"""
    if not isinstance(result, list):
        return result

    serialized = []
    for item in result:
        if isinstance(item, tuple) and len(item) == 2:
            node, relation = item
            if hasattr(node, "id"):
                serialized.append({
                    "id": node.id,
                    "name": node.name,
                    "chapter": node.chapter,
                    "difficulty": node.difficulty,
                    "relation": relation,
                })
            else:
                serialized.append(item)
        elif hasattr(item, "id"):
            serialized.append({
                "id": item.id,
                "name": item.name,
                "chapter": item.chapter,
                "difficulty": item.difficulty,
            })
        else:
            serialized.append(item)
    return serialized


# ═══════════════════════════════════════
# 知识图谱技能
# ═══════════════════════════════════════

async def kg_query_prerequisites(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    node_id = resolve_kg_node_id(context.topic)
    logger.info(f"🧠 KG 查询: get_prerequisites({node_id}) ← topic「{context.topic}」")
    return _serialize_kg_result(kg_query.get_prerequisites(node_id))


async def kg_query_learning_path(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    node_id = resolve_kg_node_id(context.topic)
    logger.info(f"🧠 KG 查询: get_learning_path({node_id}) ← topic「{context.topic}」")
    return _serialize_kg_result(kg_query.get_learning_path(set(), node_id))


async def kg_query_next_to_learn(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    return _serialize_kg_result(kg_query.get_next_to_learn(set(), limit=5))


async def kg_query_related(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    node_id = resolve_kg_node_id(context.topic)
    logger.info(f"🧠 KG 查询: get_related({node_id}) ← topic「{context.topic}」")
    return _serialize_kg_result(kg_query.get_related(node_id))


async def kg_query_chapter_progress(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    return kg_query.get_chapter_progress(set())


async def kg_propagate_mastery(step: PlanStep, context: StepContext) -> Any:
    from src.knowledge_graph.query import kg_query

    return kg_query.propagate_mastery({})


# ═══════════════════════════════════════
# 学生 Agent 技能
# ═══════════════════════════════════════

async def student_socratic_guide(step: PlanStep, context: StepContext) -> Any:
    from src.agents.student_agent import StudentAgent

    student = StudentAgent()
    return await student.socratic_guide(
        student_question=context.intent.goal,
        topic=context.topic,
    )


    """学习路径推荐（2026-10-08 D1：走**本地确定性**推荐，不再调大模型）。

    goal 取**整句意图**而非单个主题词 —— 目标锚点靠关键词匹配，整句里更容易带出
    「复习 / 期末」这类画像关键词（「我要复习图」比单说「图」更容易锚定到目标）；
    取不到整句时再退回主题词。
    """
_COURSE_HINTS = {"course_name", "time_slot", "week_day"}


def _looks_like_course(item: Any) -> bool:
    return isinstance(item, dict) and _COURSE_HINTS <= set(item)


def extract_courses(payload: Any) -> list[dict]:
    """从上游步骤输出里捞出课程条目（DataFlow 注入用）。

    兼容三种形态：``{"courses": [...]}``、直接的课程列表、
    以及 ``{"result": {"courses": [...]}}`` 这类套一层的结果。
    """
    if payload is None:
        return []
    if _looks_like_course(payload):
        return [payload]
    if isinstance(payload, list):
        return [x for x in payload if _looks_like_course(x)]
    if isinstance(payload, dict):
        for key in ("courses", "data", "result", "items"):
            found = extract_courses(payload.get(key))
            if found:
                return found
    return []


def resolve_timetable_user(context: StepContext) -> str:
    """确定课表系统里的学生账号。

    优先级（2026-10-26 修，防跨账号读到别人的课表）：

    1. 意图约束显式指定（``timetable_username`` / ``username``）；
    2. **当前请求账户**（会话里是谁就查谁）—— 之前漏了这一层，handler 直接落到
       ``TIMETABLE_USERNAME``（本机默认 sdyh），于是 demo 账号问「我的课表」
       会被答成某个学生的课表；
    3. 配置里的默认账号 —— 只给脚本 / CLI 这类没有会话的场景用。
    """
    from src.config import settings

    for key in ("timetable_username", "username", "student_username"):
        value = str(context.intent.constraints.get(key) or "").strip()
        if value:
            return value

    try:
        from src.context import get_current_account

        current = (get_current_account() or "").strip()
        if current:
            return current
    except Exception:  # noqa: BLE001 - 上下文未初始化（脚本路径）时按无会话处理
        pass

    default = (settings.timetable_username or "").strip()
    if default:
        return default
    raise RuntimeError(
        "未确定课表账号：请在意图约束里给出，或配置 TIMETABLE_USERNAME"
    )


async def schedule_read_courses(step: PlanStep, context: StepContext) -> Any:
    """读取我的课表：课程 + 时间栅格摘要（只读，不触发审批）"""
    from src.connectors.timetable import TimetableClient

    username = resolve_timetable_user(context)
    semester = str(context.intent.constraints.get("semester") or "").strip() or None

    client = TimetableClient()
    courses, grid = await client.fetch_grid(username, semester=semester)

    return {
        "status": "ok",
        "username": username,
        "semester": grid.semester,
        "course_count": len(grid.courses),
        "total_slots": grid.total_slots,
        "occupied_slots": grid.occupied_count,
        "occupancy_rate": grid.occupancy_rate,
        "courses": [
            {
                "course_name": c.course_name,
                "week_day": c.week_day,
                "time_slot": c.raw_time_slot,
                "periods": c.periods,
                "start_week": c.start_week,
                "end_week": c.end_week,
                "classroom": c.classroom,
                "teacher": c.teacher,
            }
            for c in grid.courses
        ],
        "weekly_free_periods": {
            str(d): len(grid.free_periods(1, d)) for d in range(1, grid.days + 1)
        },
        "conflicts": grid.conflicts(),
        "anomalies": grid.anomalies,
        "summary": grid.summary(),
    }


async def schedule_import_courses(step: PlanStep, context: StepContext) -> Any:
    """把在学课程批量写入我的课表（写操作，走审批门控）

    课程来源是**上游步骤的输出**（DataFlow 注入，通常是学习通抓取结果）。
    上游没有课程数据时返回可读失败，而不是把一个空列表写进课表。
    """
    from src.connectors.timetable import TimetableClient

    username = resolve_timetable_user(context)

    courses: list[dict] = []
    for record in context.upstream:
        courses = extract_courses(record.output)
        if courses:
            logger.info(
                f"📥 DataFlow 注入: 来自步骤 {record.step_id}"
                f"（{record.skill_id}）的 {len(courses)} 门课程 → 课表导入"
            )
            break
    if not courses:
        # 兜底：策划阶段若已把课程放进意图约束
        courses = extract_courses(context.intent.constraints.get("courses"))

    if not courses:
        return {
            "status": "failed",
            "skill": step.skill_id,
            "reason": "没有可导入的课程数据：上游步骤未提供 courses",
        }

    client = TimetableClient()
    semester = str(context.intent.constraints.get("semester") or "").strip()
    if semester:
        result = await client.import_courses(username, semester, courses)
    else:
        # 未指定学期时沿用「当前学期」的判定（与读课表同一套策略）
        _, grid = await client.fetch_grid(username)
        result = await client.import_courses(username, grid.semester, courses)

    return {
        "status": "ok" if result.get("ok") else "partial",
        "skill": step.skill_id,
        "username": username,
        "semester": result.get("semester"),
        "created_courses": result.get("created_courses"),
        "created_schedules": result.get("created_schedules"),
        "already_present": result.get("already_present"),
        "errors": result.get("errors") or [],
        "summary": (
            f"导入 {result.get('received')} 门："
            f"新建课程 {result.get('created_courses')}、"
            f"新建选课 {result.get('created_schedules')}、"
            f"已存在 {result.get('already_present')}"
        ),
    }


# ═══════════════════════════════════════
# 拾光课表桥接（2026-09-15 P2）
# ═══════════════════════════════════════

def _rag_top_k(context: StepContext, default: int = 5) -> int:
    """检索条数：意图约束 ``top_k`` → default，夹在 1..20。

    （恢复事故里这里有**两份**同名定义，后一份覆盖前一份且丢了上限夹取；
    2026-10-26 合并为一份。）
    """
    constraints = getattr(context.intent, "constraints", None) or {}
    try:
        k = int(constraints.get("top_k") or default)
    except (TypeError, ValueError):
        k = default
    return max(1, min(k, 20))


def _rag_query(context: StepContext) -> str:
    return (context.topic or context.intent.goal or "").strip()


def _rag_chapter(context: StepContext) -> str:
    """从意图约束里取章节筛选（没给就是空串 = 不按章节过滤）。"""
    constraints = getattr(context.intent, "constraints", None) or {}
    return str(constraints.get("chapter") or "").strip()


def _rag_run(context: StepContext) -> dict[str, Any]:
    """真实检索 + 如实报告。

    三种结果必须可区分（界面据此给不同文案）：

    * ``ok``    —— 检索到内容，带 ``results``（每条含 ``content`` 与 ``distance``）；
    * ``empty`` —— 库里**有**文档但没命中，附 ``stats`` 与 ``message``；
    * 库空/嵌入损坏 —— 同样 ``empty``，但 ``message`` 说明是库的问题而不是"没这块内容"。
    """
    from src.rag.retriever import retriever

    query = _rag_query(context)
    chapter = _rag_chapter(context)
    stats: dict[str, Any] = {}
    try:
        stats = retriever.store.get_stats()
    except Exception as exc:  # noqa: BLE001 - 取统计失败不该让检索直接崩
        stats = {"total_documents": 0, "error": f"{type(exc).__name__}: {exc}"}

    mode = ""
    try:
        mode = str(retriever.store._ef.name())  # noqa: SLF001 - 只读诊断字段
    except Exception:  # noqa: BLE001
        mode = "unknown"

    if not query:
        return {
            "status": "empty",
            "query": "",
            "chapter_filter": chapter or None,
            "results": [],
            "result_count": 0,
            "stats": stats,
            "mode": mode,
            "message": "没有检索词（topic 与 goal 都为空），未执行检索",
        }

    results = retriever.search(
        query,
        top_k=_rag_top_k(context),
        chapter=chapter or None,
    )

    payload = {
        "query": query,
        "chapter_filter": chapter or None,
        "results": results,
        "result_count": len(results),
        "stats": stats,
        "mode": mode,
    }
    if results:
        return {"status": "ok", **payload}

    total = int(stats.get("total_documents") or 0)
    if total == 0:
        message = "语料库为空（0 条文档），未检索到内容 —— 需先运行 scripts/build_rag_corpus.py"
    elif retriever.last_error:
        message = f"检索失败：{retriever.last_error}"
    else:
        message = f"语料库有 {total} 条文档，但没有与「{query}」匹配的内容"
    return {"status": "empty", **payload, "message": message}


async def rag_search(step: PlanStep, context: StepContext) -> Any:
    """``rag.search`` —— 语义检索教学语料（真实实现）。"""
    return _rag_run(context)


async def rag_search_by_chapter(step: PlanStep, context: StepContext) -> Any:
    """``rag.search_by_chapter`` —— 带章节筛选的检索。

    没传章节时**如实回报** ``chapter_filter: None``，而不是假装"按章节查过了"。
    """
    return _rag_run(context)


async def system_clarify(step: PlanStep, context: StepContext) -> Any:
    """``system.clarify`` —— 停下来问清楚（零副作用）。

    规划层在「主题抽不出来」时把步骤换成它（见 ``planner._plan_default``），
    目的是**不猜**：不查图谱、不出题、不写课表，只把缺口说给学生。

    返回 ``status="needs_clarification"``，``result_validator`` 据此把整份报告
    标成「需要补充信息」，而不是「目标已达成」。
    """
    goal = (context.intent.goal or "").strip()
    topic = (context.topic or "").strip()
    missing = "知识点" if not topic else "具体操作"
    question = (
        f"我还缺一个信息才能动手：请说明要针对哪个{missing}。"
        f"（你的原话：「{goal}」）"
        if goal
        else f"请说明要针对哪个{missing}，我再开始。"
    )
    return {
        "status": "needs_clarification",
        "skill": step.skill_id,
        "question": question,
        "missing": missing,
        "message": question,
    }


# ═══════════════════════════════════════
# 课表导入摘要（2026-09-21）
# ═══════════════════════════════════════
#
# 摘要里不能有窟窿：导入 16 门、新建 0、已存在 15 时，读的人不知道少的
# 那一门怎么了。差额必须写进摘要并带上第一条原因（本项目禁止静默丢弃）。

def summarize_import(result: dict) -> dict:
    """把课表导入的返回压成一句**没有窟窿**的摘要。

    「导入 16 门：新建 0、新建选课 0、已存在 15」这种摘要有个问题：
    **读的人不知道少的那 1 门怎么了**，得自己去翻 ``errors`` 才发现。本项目
    明令禁止静默丢弃，所以差额必须写在摘要里，并带上第一条原因。

    常见来源是「无上课时间的课程卡」（一键建课产物）—— 它没有节次与星期、
    排不进周视图，被跳过是正确的，但**必须说出来**。

    抽成独立函数是为了能直接单测（不必构造完整的步骤上下文）。
    """
    received = result.get("received") or 0
    created_courses = result.get("created_courses") or 0
    created_schedules = result.get("created_schedules") or 0
    already_present = result.get("already_present") or 0

    summary = (
        f"导入 {received} 门：新建课程 {created_courses}、"
        f"新建选课 {created_schedules}、已存在 {already_present}"
    )
    unwritten = max(0, received - created_courses - already_present)
    if unwritten > 0:
        errors = result.get("errors") or []
        reason = ""
        if errors and isinstance(errors[0], dict):
            reason = str(errors[0].get("reason") or "")
        summary += f"；{unwritten} 门未写入"
        if reason:
            summary += f"（如：{reason}）"
    return {"summary": summary, "unwritten": unwritten}


# ═══════════════════════════════════════
# 超星读（真实 Playwright 连接器）
# ═══════════════════════════════════════

def _cx_scope(context: StepContext) -> tuple[str, str | None, str | None]:
    """课程定位三件套：``course_id / clazz_id / cpi``（意图约束里取）。"""
    constraints = getattr(context.intent, "constraints", None) or {}
    return (
        str(constraints.get("course_id") or "").strip(),
        (str(constraints.get("clazz_id")).strip() or None) if constraints.get("clazz_id") else None,
        (str(constraints.get("cpi")).strip() or None) if constraints.get("cpi") else None,
    )


def _cx_course_hint(context: StepContext) -> str:
    """没有 course_id 时的课程名线索（意图约束 → 意图主题）。"""
    constraints = getattr(context.intent, "constraints", None) or {}
    for key in ("course", "course_name", "clazz_name"):
        value = str(constraints.get(key) or "").strip()
        if value:
            return value
    return (context.topic or "").strip()


async def _cx_resolve_course(agent: Any, context: StepContext) -> tuple[str, str | None, str | None]:
    """确定要读哪门课。

    三件套齐全就直接用；只给了课程名就去在学课程清单里按名字找 ——
    找到唯一一门才用，零门或多门都**如实报错并列出候选**，不猜第一门。
    """
    course_id, clazz_id, cpi = _cx_scope(context)
    if course_id:
        return course_id, clazz_id, cpi

    hint = _cx_course_hint(context)
    courses = await agent.get_courses()
    if not courses:
        raise RuntimeError("学习通在学课程清单为空，无法定位课程")

    if not hint:
        names = "、".join(str(c.get("name") or "?") for c in courses[:8])
        raise RuntimeError(f"未指定课程（course_id 或课程名）。可选：{names}")

    hits = [
        c for c in courses
        if hint in str(c.get("name") or "") or str(c.get("name") or "") in hint
    ]
    if len(hits) == 1:
        row = hits[0]
        logger.info(f"📚 课程名「{hint}」→ course_id={row.get('id')}")
        return (
            str(row.get("id") or ""),
            (str(row.get("clazz_id")).strip() or None) if row.get("clazz_id") else None,
            (str(row.get("cpi")).strip() or None) if row.get("cpi") else None,
        )
    if not hits:
        names = "、".join(str(c.get("name") or "?") for c in courses[:8])
        raise RuntimeError(f"在学课程里没有匹配「{hint}」的课。可选：{names}")
    names = "、".join(str(c.get("name") or "?") for c in hits)
    raise RuntimeError(f"「{hint}」匹配到多门课（{names}），请指明其中一门")


async def _cx_read(step: PlanStep, context: StepContext, method: str, *,
                   needs_course: bool = True) -> Any:
    """调真实超星连接器读一次数据；失败**如实回报**，不返回假数据。

    连接器生命周期（起浏览器 → 用会话或密码登录 → 关闭）在这里收口：
    读操作是低频动作，一次一实例比常驻浏览器更省资源，也不会在进程里留下
    看不见的浏览器句柄。
    """
    from src.agents.platform_agent import PlatformAgent

    agent = PlatformAgent()
    try:
        if needs_course:
            course_id, clazz_id, cpi = await _cx_resolve_course(agent, context)
            payload = await _cx_invoke(agent, method, course_id, clazz_id, cpi)
        else:
            course_id, clazz_id, cpi = "", None, None
            payload = await _cx_invoke(agent, method)
        count = len(payload) if isinstance(payload, (list, tuple)) else None
        return {
            "status": "ok",
            "skill": step.skill_id,
            "method": method,
            "course_id": course_id or None,
            "count": count,
            "data": payload,
            "summary": (
                f"读取成功：{count} 条" if count is not None else "读取成功"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - 连接器异常种类多，统一如实回报
        logger.warning(f"超星读取失败（{method}）：{type(exc).__name__}: {exc}")
        return {
            "status": "failed",
            "skill": step.skill_id,
            "method": method,
            "reason": f"{type(exc).__name__}: {exc}",
            "hint": "需要本机已绑定学习通账号且会话有效（见 scripts/bind_chaoxing.py）",
        }
    finally:
        try:
            await agent.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败不影响结果
            logger.debug(f"关闭超星连接器失败：{exc}")


async def _cx_invoke(agent: Any, method: str, *args: Any) -> Any:
    """按方法名调用 PlatformAgent 的能力（未知方法明确报错）。"""
    fn = getattr(agent, method, None)
    if fn is None:
        raise ValueError(f"PlatformAgent 不支持 {method}")
    return await fn(*args)


async def cx_get_courses(step: PlanStep, context: StepContext) -> Any:
    """``cx.get_courses`` —— 我的在学课程清单。"""
    return await _cx_read(step, context, "get_courses", needs_course=False)


async def cx_get_chapter_tree(step: PlanStep, context: StepContext) -> Any:
    """``cx.get_chapter_tree`` —— 指定课程的章节树。"""
    return await _cx_read(step, context, "get_chapter_tree")


async def cx_get_assignment_stats(step: PlanStep, context: StepContext) -> Any:
    """``cx.get_assignment_stats`` —— 课程作业完成情况统计。"""
    return await _cx_read(step, context, "get_assignment_stats")


async def cx_get_discussion_data(step: PlanStep, context: StepContext) -> Any:
    """``cx.get_discussion_data`` —— 课程讨论区数据。"""
    return await _cx_read(step, context, "get_discussion_data")


async def cx_get_my_assignments(step: PlanStep, context: StepContext) -> Any:
    """``cx.get_my_assignments`` —— 我的作业与任务清单。"""
    return await _cx_read(step, context, "get_my_assignments")


async def orchestrator_rag_search(step: PlanStep, context: StepContext) -> Any:
    """``orchestrator.rag_search`` —— 协同场景下的检索（当前走同一条本地链路）。

    不再声称"将在某阶段实现"：能力边界要如实标注为"已实现、模式见 mode"。
    """
    out = _rag_run(context)
    out["mode"] = f"{out.get('mode') or 'unknown'}/orchestrated"
    out.setdefault("message", "")
    if out["status"] == "ok":
        out["message"] = (
            f"协同检索命中 {out['result_count']} 条（模式 {out['mode']}）"
        )
    return out


async def student_gen_practice(step: PlanStep, context: StepContext) -> Any:
    """``student.gen_practice`` —— 生成自测练习（学生侧真实出题链路）。

    DataFlow 注入：上游 ``kg.*`` 的输出 → ``generate_practice(prerequisites=…)``，
    最终出现在 prompt 的「我已掌握的前置知识：」段。这是 T1 的注入契约
    （2026-10-25 恢复时丢过一次：教师版 lesson 注入还在、学生版漏了）。
    """
    from src.agents.student_agent import StudentAgent

    constraints = getattr(context.intent, "constraints", None) or {}
    try:
        count = max(1, int(constraints.get("count") or 5))
    except (TypeError, ValueError):
        count = 5

    prerequisites = None
    for output in context.outputs_by_skill_prefix("kg."):
        if isinstance(output, list) and output:
            prerequisites = output
            break

    if prerequisites:
        logger.info(
            f"🧠 DataFlow 注入: {len(prerequisites)} 条 KG 前置知识"
            f"（来源步骤 {[r.step_id for r in context.upstream]}）→ 自测出题 prompt"
        )

    return await StudentAgent().generate_practice(
        topic=context.topic,
        count=count,
        difficulty=str(constraints.get("difficulty") or "adaptive"),
        with_hints=bool(constraints.get("with_hints", True)),
        prerequisites=prerequisites,
    )


async def student_analyze_progress(step: PlanStep, context: StepContext) -> Any:
    """``student.analyze_progress`` —— 以第一人称说清「我现在什么水平、下一步做什么」。

    **全部走本地确定性数据**，不调大模型：
    掌握度（``mastery.json``）→ 目标知识点本身与前置缺口 → 今日待复习 → 下一步动作。
    这样同一份数据永远得出同一个结论，学生问两遍不会得到两种说法。

    数据读不到时如实说「没有掌握度记录」，而不是编一个百分比。
    """
    from src.knowledge_graph.builder import kg_builder
    from src.knowledge_graph.query import kg_query
    from src.personalization import mastery_store

    mastery = mastery_store.as_map()
    topic = (context.topic or context.intent.goal or "").strip()
    node_id = resolve_kg_node_id(topic) if topic else ""

    notes: list[str] = []
    node = kg_builder.get_node(node_id) if node_id else None
    if topic and node is None:
        notes.append(f"图谱里没找到「{topic}」，下面只能给出整体学情")

    # ① 目标知识点自身
    focus: dict[str, Any] | None = None
    if node is not None:
        score = float(mastery.get(node.id, 0.0) or 0.0)
        prereqs = kg_query.get_prerequisites(node.id)
        weak_prereqs = [
            {"node_id": p.id, "name": p.name,
             "mastery": round(float(mastery.get(p.id, 0.0) or 0.0), 2)}
            for p in prereqs
            if float(mastery.get(p.id, 0.0) or 0.0) < 0.7
        ]
        focus = {
            "node_id": node.id,
            "node_name": node.name,
            "chapter": node.chapter,
            "difficulty": node.difficulty,
            "mastery": round(score, 2),
            "level": "已掌握" if score >= 0.7 else ("有基础" if score >= 0.4 else "偏薄弱"),
            "prerequisites": [p.name for p in prereqs],
            "weak_prerequisites": weak_prereqs,
        }

    # ② 整体分布
    total = len(kg_builder.get_all_nodes())
    mastered = [k for k, v in mastery.items() if v >= 0.7]
    weak = [k for k, v in mastery.items() if 0 < v < 0.4]
    overall = {
        "graph_nodes": total,
        "recorded": len(mastery),
        "mastered": len(mastered),
        "weak": len(weak),
        "coverage": round(len(mastery) / total, 3) if total else 0.0,
    }
    if not mastery:
        notes.append("还没有任何掌握度记录 —— 先做一次自测或让我陪你把知识点过一遍")

    # ③ 今日待复习
    due_count = 0
    try:
        from src.personalization.memory_scheduler import ebbinghaus

        due_count = len(ebbinghaus.due_reviews())
    except Exception as exc:  # noqa: BLE001 - 复习调度不可用不该让学情整段失败
        notes.append(f"复习计划暂时读不到（{type(exc).__name__}）")

    # ④ 下一步动作（按优先级只给一条，避免"什么都建议"等于没建议）
    if focus and focus["weak_prerequisites"]:
        first = focus["weak_prerequisites"][0]
        next_action = f"先补「{first['name']}」（你在这块是 {first['mastery']:.0%}），再学「{focus['node_name']}」"
        reason = "前置没打牢，直接学后面会反复卡住"
    elif due_count:
        next_action = f"今天有 {due_count} 个知识点到复习点了，先过一遍再学新的"
        reason = "到期复习拖过一天，遗忘成本会明显上升"
    elif focus and focus["mastery"] < 0.7:
        next_action = f"给「{focus['node_name']}」来一组自测题，把掌握度从 {focus['mastery']:.0%} 往上推"
        reason = "自测是当前投入产出最高的方式"
    elif not mastery:
        next_action = "从「线性表」开始做一组自测，先建立掌握度基线"
        reason = "没有基线就排不出靠谱的学习方案"
    else:
        next_action = "保持节奏，挑一个掌握度最低的章节做 20 分钟针对性练习"
        reason = "整体已达标，补短板比重复已掌握的内容更值"

    summary_bits = []
    if focus:
        summary_bits.append(f"「{focus['node_name']}」我目前 {focus['mastery']:.0%}（{focus['level']}）")
    summary_bits.append(f"整体覆盖 {overall['recorded']}/{total} 个知识点，已掌握 {overall['mastered']} 个")
    summary_bits.append(f"建议：{next_action}")

    return {
        "status": "ok",
        "skill": step.skill_id,
        "focus": focus,
        "overall": overall,
        "due_reviews": due_count,
        "next_action": next_action,
        "reason": reason,
        "notes": notes,
        "summary": "；".join(summary_bits),
    }


async def student_error_attribution(step: PlanStep, context: StepContext) -> Any:
    from src.agents.student_agent import StudentAgent

    student = StudentAgent()
    topic = context.topic
    return await student.error_attribution(
        question=topic,
        student_answer="",
        correct_answer="",
        topic=topic,
    )


async def student_recommend_path(step: PlanStep, context: StepContext) -> Any:
    """学习路径推荐（2026-10-08 D1：走**本地确定性**推荐，不再调大模型）。

    goal 取**整句意图**而非单个主题词 —— 目标锚点靠关键词匹配，整句里更容易带出
    「复习 / 期末」这类画像关键词（「我要复习图」比单说「图」更容易锚定到目标）；
    取不到整句时再退回主题词。
    """
    from src.agents.student_agent import StudentAgent

    student = StudentAgent()
    return await student.recommend_path(
        mastered=[],
        target=context.intent.goal or context.topic,
    )


# ═══════════════════════════════════════
# Skill ID → Handler 映射（供 SkillRegistry 挂载）
# ═══════════════════════════════════════

BUILTIN_HANDLERS: dict[str, SkillHandler] = {
    # 系统
    "system.clarify": system_clarify,
    # 知识图谱
    "kg.query_prerequisites": kg_query_prerequisites,
    "kg.query_learning_path": kg_query_learning_path,
    "kg.query_next_to_learn": kg_query_next_to_learn,
    "kg.query_related": kg_query_related,
    "kg.query_chapter_progress": kg_query_chapter_progress,
    "kg.propagate_mastery": kg_propagate_mastery,
    # RAG
    "rag.search": rag_search,
    "rag.search_by_chapter": rag_search_by_chapter,
    # 超星读（真实 Playwright 连接器；失败如实回报，不返回假数据）
    "cx.get_courses": cx_get_courses,
    "cx.get_chapter_tree": cx_get_chapter_tree,
    "cx.get_assignment_stats": cx_get_assignment_stats,
    "cx.get_discussion_data": cx_get_discussion_data,
    "cx.get_my_assignments": cx_get_my_assignments,
    # 学生 Agent
    "student.gen_practice": student_gen_practice,
    "student.socratic_guide": student_socratic_guide,
    "student.analyze_progress": student_analyze_progress,
    "student.error_attribution": student_error_attribution,
    "student.recommend_path": student_recommend_path,
    # 拾光课表（读 + 写；写操作走审批门控）
    "schedule.read_courses": schedule_read_courses,
    "schedule.import_courses": schedule_import_courses,
    # 协同 Agent
    "orchestrator.rag_search": orchestrator_rag_search,
}