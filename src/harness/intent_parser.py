"""意图解析 —— 先走确定性规则，再让大模型兜底。

## 设计取舍：确定性优先

学生输入里绝大多数是**有限句式**（「出几道图的题」「导入我的课表」「我要复习图」）。
这类输入若交给大模型，会带来三个具体问题：

1. **不可复现**：同一句话两次解析出不同 topic，学习计划跟着漂；
2. **花钱**：每次提问都消耗额度，而这类判断根本不需要模型；
3. **会猜**：模型倾向"给个答案"，于是「图书馆在哪里」被解析成知识点「图」。

因此本模块先用 ``INTENT_RULES`` + ``extract_topic`` 做确定性判断；
只有**两者都不命中**时才调大模型（:class:`IntentParser.parse`）。
确定性路径零网络、零额度、可复现，测试可断言。

## 两条踩过的坑

* **规则顺序即优先级**：子串匹配，「导入课表」既含「课表」也含「导入」，
  写操作规则必须排在查询规则之前，否则写操作会被误判成查询 ——
  于是审批门控永远不触发。
* **空 topic 不许兜底成某个知识点**（缺陷 D7）：抽不到就是抽不到，
  交给规划层走澄清。硬塞一个「动态规划」会让出题链路静默跑偏。
"""

from __future__ import annotations

from typing import Any, Optional

from loguru import logger

from src.harness.builtin_handlers import resolve_kg_node_id
from src.knowledge_graph.builder import kg_builder
from src.llm.schemas import ACTION_TYPES, Intent, ModelProvider, UserRole

__all__ = [
    "INTENT_RULES",
    "_ACTION_TYPE_HINTS",
    "TOPIC_ALIASES",
    "IntentParser",
    "extract_topic",
    "extract_exercise_count",
    "match_intent_rule",
]


# ═══════════════════════════════════════
# 一、意图规则（顺序即优先级）
# ═══════════════════════════════════════

#: ``(action_type, 关键词列表)``。**子串匹配，先命中先返回**。
#:
#: 排序理由：
#: 1. 写操作（timetable_import）排在查询（timetable_query）之前 ——
#:    「把课程导入我的课表」里同时含「课表」，若先判查询就永远不弹审批；
#: 2. 出题（exercise_gen）排在复习（review）之前 ——
#:    「复习图，顺便出几道题」的主诉求是出题；
#: 3. 学情（analytics）排在辅导（tutoring）之前 ——「帮我分析一下我哪里薄弱」
#:    含「帮我」，而「帮我」不应把话抢走。
INTENT_RULES: list[tuple[str, tuple[str, ...]]] = [
    # ── 写操作：必须最先判定（审批锚点）──
    (
        "timetable_import",
        (
            "导入课表", "导入我的课表", "课表导入", "把课表导", "同步课表",
            "写进课表", "写入课表", "加到课表", "加进课表", "排进课表",
            # 口语里动词和「课表」之间常插一个「我的」—— 少这几个变体，
            # 「写进我的课表」就会掉到「我的课表」上被判成只读查询，
            # 审批卡片永远弹不出来（这是 write/read 顺序要排在前面之外的第二道保险）。
            "写进我的课表", "写入我的课表", "加到我的课表", "加进我的课表",
            "排进我的课表", "导入我课表", "把课程导入", "把我在学的课程导入",
        ),
    ),
    # ── 出题 ──
    (
        "exercise_gen",
        (
            "出几道", "出几题", "出题", "练习题", "习题", "自测题", "练习一下",
            "来几道", "考考我", "练一练", "刷题", "做几道",
        ),
    ),
    # ── 学情分析 ──
    (
        "analytics",
        ("学情", "薄弱", "掌握情况", "掌握得", "成绩分析", "学习分析", "分析我"),
    ),
    # ── 复习 / 前置知识 ──
    (
        "review",
        ("复习", "前置知识", "前置", "回顾", "查漏", "巩固", "过一遍"),
    ),
    # ── 辅导讲解 ──
    (
        "tutoring",
        ("讲一下", "讲讲", "怎么理解", "为什么", "教我", "解释", "说说",
         "什么是", "什么意思", "怎么算", "不会做", "不懂"),
    ),
    # ── 课表查询（放在写操作之后）──
    (
        "timetable_query",
        ("我的课表", "课表", "有什么课", "什么时候上课", "几点的课", "空闲时间"),
    ),
]


def match_intent_rule(text: str) -> Optional[tuple[str, str]]:
    """确定性匹配意图规则。

    返回 ``(action_type, 命中的关键词)``；不命中返回 ``None``
    （由调用方决定走大模型还是澄清）。
    """
    raw = (text or "").strip()
    if not raw:
        return None
    for action_type, keywords in INTENT_RULES:
        for kw in keywords:
            if kw in raw:
                return action_type, kw
    return None


# ═══════════════════════════════════════
# 二、知识点抽取
# ═══════════════════════════════════════

#: 简称 → 图谱节点名。**多字简称**直接命中，无需边界判断。
#: 顺序无关（按长度降序匹配），但同名前缀要写全，避免「快速排序」被「排序」抢走。
TOPIC_ALIASES: dict[str, str] = {
    # 排序
    "快速排序": "交换排序",
    "快排": "交换排序",
    "冒泡排序": "交换排序",
    "插入排序": "插入排序",
    "归并排序": "归并排序",
    "选择排序": "选择排序",
    "基数排序": "基数排序",
    # 树
    "B树": "B树与B+树",
    "B+树": "B树与B+树",
    "avl": "平衡二叉树(AVL)",
    "AVL": "平衡二叉树(AVL)",
    "红黑树": "红黑树",
    "哈夫曼": "哈夫曼树与哈夫曼编码",
    "线索树": "线索二叉树",
    # 图
    "最小生成树": "最小生成树",
    "最短路径": "最短路径",
    "拓扑排序": "拓扑排序与关键路径",
    "关键路径": "拓扑排序与关键路径",
    # 查找
    "哈希": "哈希表(散列表)",
    "散列表": "哈希表(散列表)",
    "哈希表": "哈希表(散列表)",
    "二分查找": "顺序查找与二分查找",
    "折半查找": "顺序查找与二分查找",
    "二叉排序树": "二叉排序树(BST)",
    "BST": "二叉排序树(BST)",
    # 算法思想
    "动态规划": "动态规划",
    "贪心": "贪心算法",
    "回溯": "回溯法",
    "分支限界": "分支限界法",
    "分治": "递归与分治",
    "递归": "递归与分治",
    # 高级结构
    "并查集": "并查集",
    "字典树": "字典树(Trie)",
    "Trie": "字典树(Trie)",
    "线段树": "线段树",
    # 概念层（短别名，必须排在具体算法之后 —— 匹配按长度降序，故不会抢走「快速排序」）
    "排序": "排序的基本概念",
    # 线性结构（单字另行判断，这里放多字写法）
    "单链表": "单链表",
    "双链表": "双向链表",
    "双向链表": "双向链表",
    "循环链表": "循环链表",
    "顺序表": "顺序表",
    "线性表": "线性表",
}

#: 单字简称 → 节点名。单字**必须做左右邻字判断**，否则「图书馆」会命中「图」。
SINGLE_CHAR_ALIASES: dict[str, str] = {
    "图": "图的基本概念",
    "树": "树的基本概念",
    "栈": "栈",
    "串": "串的基本概念",
    "表": "线性表",
    "堆": "堆",
}

#: 单字简称左侧允许的邻字（助词、量词、动词、代词）—— 表示「这是一个宾语位」
_LEFT_OK = set("的道个些下遍次点来我给帮把在学练考讲看再几于对习")
#: 单字简称右侧允许的邻字（助词、量词、名词中心语的后续）—— 表示「词到此为止」
_RIGHT_OK = set("的题问练些点个下遍")
#: 引号与常见标点视同边界（「出几道关于“图”的题」里知识点被引号包住）
_PUNCT = set("“”「」『』《》，。、；：？！()（）[]【】")

#: 中文数字 → 阿拉伯数字
_CN_NUM = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _longest_kg_name_hit(text: str) -> Optional[str]:
    """图谱里**完整名称**出现在文本中（取最长命中）。

    最长优先是为了让「二叉树遍历」不被「二叉树」抢走。
    """
    try:
        nodes = kg_builder.get_all_nodes()
    except Exception:  # 图谱缺失不该阻断意图解析
        return None
    best: Optional[str] = None
    for node in nodes:
        name = (node.name or "").strip()
        # 单字节点名（如「栈」「图」）不参与全名匹配 —— 否则「客栈」会命中「栈」。
        # 它们走下面的单字白名单分支，那里有左右邻字判断。
        if len(name) < 2:
            continue
        if name in text:
            if best is None or len(name) > len(best):
                best = name
    return best


def extract_topic(text: str) -> Optional[str]:
    """从自然语言中确定性抽取知识点。

    解析顺序：
    1. 图谱节点**全名**命中（最长优先）；
    2. 多字简称表；
    3. 单字简称 + 左右邻字白名单。

    都抽不到 → ``None``。**不猜**：上游（规划层）据此走澄清。
    """
    raw = (text or "").strip()
    if not raw:
        return None

    hit = _longest_kg_name_hit(raw)
    if hit:
        return hit

    # 多字简称：按长度降序，保证「快速排序」优先于「排序」
    for alias in sorted(TOPIC_ALIASES, key=len, reverse=True):
        if alias in raw:
            return TOPIC_ALIASES[alias]

    # 单字简称：逐字检查边界
    for idx, ch in enumerate(raw):
        if ch not in SINGLE_CHAR_ALIASES:
            continue
        left = raw[idx - 1] if idx > 0 else ""
        right = raw[idx + 1] if idx + 1 < len(raw) else ""
        left_ok = (left == "") or (left in _LEFT_OK) or (left in _PUNCT)
        right_ok = (right == "") or (right in _RIGHT_OK) or (right in _PUNCT)
        if left_ok and right_ok:
            return SINGLE_CHAR_ALIASES[ch]
    return None


def extract_exercise_count(text: str, default: int = 3) -> int:
    """抽取「出几道」里的数量。

    只认「数词 + 道/个/题」结构（如「五道」「5个」「三道题」），
    避免把「讲一下」的「一下」当成数量。
    """
    raw = (text or "")
    for idx, ch in enumerate(raw):
        if ch in "道个题":
            # 往回看一个字符
            if idx == 0:
                continue
            prev = raw[idx - 1]
            if prev.isdigit():
                return max(1, int(prev))
            if prev in _CN_NUM:
                return _CN_NUM[prev]
            if prev == "几":
                return default
            if prev == "些":
                return default
    return default


# ═══════════════════════════════════════
# 三、解析器
# ═══════════════════════════════════════

#: 各类动作的**一句话说明**（进提示词用）。键必须与 ``ACTION_TYPES`` 完全一致，
#: 由 ``tests/test_intent_contract.py`` 锁死 —— 少一个等于那类说法无处可去。
_ACTION_TYPE_HINTS: dict[str, str] = {
    "timetable_import": "把课程写进课表（学生端唯一的真实写操作，要审批）",
    "timetable_query": "查询自己的课表（只读、无副作用）",
    "exercise_gen": "出题 / 练习",
    "analytics": "学情分析（薄弱点、掌握情况）",
    "tutoring": "讲解辅导（这个概念怎么理解）",
    "review": "复习 / 查前置知识",
    "other": "无法归入以上任何一类",
}

#: 系统提示词 —— **由 ``ACTION_TYPES`` 渲染，不手抄第二份清单**。
#:
#: P7 的真实故障就出在这里：提示词、JSON Schema 的 enum、字段描述三处各写一遍，
#: 于是提示词里多出教师端专用的 ``lesson_prep``，而 schema 不允许 —— LLM 照提示词
#: 返回一个必然违反 schema 的值。现在清单只有一个来源，改一处全都跟着变。
_LLM_SYSTEM_PROMPT = (
    "你是教学系统的意图解析器。把学生的一句话解析成结构化意图。\n"
    "\n"
    "### action_type 分类\n"
    + "\n".join(f"- {a}: {_ACTION_TYPE_HINTS[a]}" for a in ACTION_TYPES)
    + "\n"
    "\n"
    "### 输出格式\n"
    "只输出 JSON，例如：\n"
    '{"action_type": "' + "|".join(ACTION_TYPES) + '", '
    '"topic": "知识点", "goal": "学生的目标", '
    '"requires_external_action": false, "confidence": 0.9}\n'
    "\n"
    "topic 必须是用户**明确说到**的知识点；说不清就留空字符串，不要猜。"
)


class IntentParser:
    """意图解析器：确定性规则优先，大模型兜底。"""

    def __init__(self, llm=None) -> None:
        self._llm = llm  # 允许注入；默认用全局 llm_client

    @property
    def llm(self):
        if self._llm is not None:
            return self._llm
        from src.llm.client import llm_client  # 惰性：避免导入期依赖 httpx 客户端

        return llm_client

    async def parse(
        self, user_input: str, user_role: Optional[UserRole | str] = None
    ) -> Intent:
        """解析一句自然语言。

        ``user_role`` 目前只用于日志与兜底 prompt（学生端/教师端能力由技能分类决定），
        保留参数是为了与调用方签名一致。
        """
        text = (user_input or "").strip()
        role = user_role.value if isinstance(user_role, UserRole) else (user_role or "")

        if not text:
            return Intent(
                goal="",
                action_type="clarify",
                confidence=0.0,
                clarification_needed=True,
            )

        hit = match_intent_rule(text)
        if hit is not None:
            action_type, keyword = hit
            topic = extract_topic(text)
            intent = self._build_deterministic(text, action_type, keyword, topic, role)
            logger.info(
                f"意图解析[确定性] 「{text[:30]}」→ {action_type}"
                f"（命中「{keyword}」）topic={topic!r} "
                f"conf={intent.confidence}"
            )
            return intent

        logger.debug(f"意图解析[LLM] 「{text[:30]}」未命中规则，转大模型")
        return await self._parse_with_llm(text, role)

    # ── 确定性分支 ──

    def _build_deterministic(
        self,
        text: str,
        action_type: str,
        keyword: str,
        topic: Optional[str],
        role: str,
    ) -> Intent:
        constraints: dict[str, Any] = {"matched_keyword": keyword}

        if action_type == "exercise_gen":
            constraints["count"] = extract_exercise_count(text)
            constraints["difficulty"] = "adaptive"

        # D7 ③：出题/辅导却拿不到知识点 → 不硬做，转澄清（否则会静默按错知识点出题）
        needs_topic = action_type in ("exercise_gen", "tutoring")
        if needs_topic and not topic:
            return Intent(
                goal=text,
                action_type="clarify",
                topic="",
                constraints=constraints,
                confidence=0.6,
                clarification_needed=True,
            )

        return Intent(
            goal=text,
            action_type=action_type,
            topic=topic or "",
            constraints=constraints,
            confidence=0.9 if topic else 0.8,
            requires_external_action=(action_type == "timetable_import"),
            clarification_needed=False,
        )

    # ── 大模型分支 ──

    async def _parse_with_llm(self, text: str, role: str) -> Intent:
        schema = {
            "type": "object",
            "properties": {
                "action_type": {"type": "string"},
                "topic": {"type": "string"},
                "goal": {"type": "string"},
                "requires_external_action": {"type": "boolean"},
                "confidence": {"type": "number"},
            },
            "required": ["action_type"],
        }
        try:
            data = await self.llm.chat_json(
                messages=[
                    {"role": "system", "content": _LLM_SYSTEM_PROMPT},
                    {"role": "user", "content": f"角色：{role or 'student'}\n输入：{text}"},
                ],
                json_schema=schema,
                provider=ModelProvider.DEEPSEEK,
                temperature=0.0,
            )
        except Exception as exc:  # noqa: BLE001 - 大模型不可用必须降级为澄清，而不是崩
            logger.warning(f"意图解析大模型不可用，降级为澄清：{exc}")
            return Intent(
                goal=text,
                action_type="clarify",
                confidence=0.0,
                clarification_needed=True,
            )

        if not isinstance(data, dict):
            return Intent(
                goal=text, action_type="clarify", confidence=0.0, clarification_needed=True
            )

        action_type = str(data.get("action_type") or "other")
        topic = str(data.get("topic") or "").strip()
        # 模型给的 topic 也要落回图谱口径：解析不出就留空，不硬塞
        if topic:
            resolved = resolve_kg_node_id(topic)
            topic = resolved or ""

        return Intent(
            goal=str(data.get("goal") or text),
            action_type=action_type,
            topic=topic,
            constraints={"source": "llm"},
            confidence=float(data.get("confidence") or 0.5),
            requires_external_action=bool(data.get("requires_external_action")),
            clarification_needed=action_type in ("other", "clarify"),
        )
