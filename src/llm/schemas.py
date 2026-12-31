"""核心数据模型 —— Intent / PlanStep / ExecutionPlan 及各类枚举。

字段来源：从既有调用点（planner / orchestrator / skill_registry / 测试）
反向提取，保证与调用方签名兼容。未在调用点出现的属性一律给宽松默认值，
并用 ``extra="allow"`` 容忍历史遗留字段，避免因缺字段而报 ValidationError。

约定（沿项目既有风格）：
- 枚举继承 ``str``，序列化时直接是字符串，便于 JSON 落库与前端消费。
- 所有模型 ``model_config = ConfigDict(extra="allow")``，向前兼容。
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

#: 意图动作类型 —— **唯一定义处**。
#:
#: 这一条曾经踩过坑（P7 勘察）：清单散落在提示词、``INTENT_SCHEMA`` 的 enum、
#: ``Intent.action_type`` 的描述三处各写一遍，于是漂移了 —— 提示词列出教师端
#: 专用的 ``lesson_prep``，而 enum 不允许，LLM 只能返回一个违反 schema 的值。
#: 现在：提示词里的枚举由本常量渲染，``intent_parser.INTENT_RULES`` 的键必须是
#: 本元组的子集（``tests/test_intent_contract.py`` 锁死），谁也别另抄一份。
ACTION_TYPES: tuple[str, ...] = (
    "exercise_gen",      # 生成自测练习
    "analytics",         # 学情分析
    "tutoring",          # 辅导答疑
    "review",            # 复习
    "timetable_import",  # 把在学课程导入拾光课表（学生端唯一的真实写操作）
    "timetable_query",   # 查看自己的课表（只读、无副作用）
    "other",             # 兜底：交给 LLM 规划
)

__all__ = [
    "ACTION_TYPES",
    "UserRole",
    "SkillCategory",
    "ModelProvider",
    "ApprovalDecision",
    "StepStatus",
    "Intent",
    "PlanStep",
    "ExecutionPlan",
    "ApprovalRequest",
    "ApprovalResult",
    "ExecutionReport",
]


class UserRole(str, Enum):
    """会话身份。学生端与教师端能力集不同，门控以此为准。"""

    STUDENT = "student"


class SkillCategory(str, Enum):
    """技能分类 —— 决定路由、门控与 UI 分组。"""

    SCHEDULE = "schedule"            # 拾光课表读写
    KG = "kg"                        # 知识图谱
    AGENT_STUDENT = "agent_student"  # 学生侧智能体
    AGENT_ORCHESTRATOR = "agent_orchestrator"  # 协同编排（跨 Agent 委派）
    CHAOXING_READ = "chaoxing_read"  # 超星只读
    CHAOXING_WRITE = "chaoxing_write"  # 超星写（需审批）
    RAG = "rag"                      # 检索增强
    ANALYTICS = "analytics"          # 学情分析
    SYSTEM = "system"                # 系统内省


class ModelProvider(str, Enum):
    """模型提供方。DeepSeek 为主，Kimi 用于复杂推理。"""

    DEEPSEEK = "deepseek"
    KIMI = "kimi"


class ApprovalDecision(str, Enum):
    """人类在环的审批结论。

    ``MODIFIED`` = 「同意，但要求按我的意见改」—— 它**不是**拒绝：
    编排器把它与 ``APPROVED`` 一样视为放行，但会把 feedback 记进留痕。
    """

    APPROVED = "approved"
    REJECTED = "rejected"
    MODIFIED = "modified"
    PENDING = "pending"
    TIMEOUT = "timeout"


class StepStatus(str, Enum):
    """单步执行状态。

    ``AWAITING_APPROVAL`` 是暂停态：步骤**没有开始执行**，等待人工决策；
    续跑时必须重置回 ``PENDING``（否则会被当成「已通过」而重复暂停或误判完成）。
    """

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    AWAITING_APPROVAL = "awaiting_approval"


class _Base(BaseModel):
    model_config = ConfigDict(extra="allow", use_enum_values=False)


class Intent(_Base):
    """意图解析结果。

    ``constraints`` 在调用点被访问 131 次，是最重的字段：承载
    实体槽位（课程名、时间窗、知识点等）。保持 dict 以容纳任意槽位。
    """

    topic: str = ""
    goal: str = ""
    action_type: str = ""
    constraints: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 0.0
    requires_external_action: bool = False
    clarification_needed: bool = False


class PlanStep(_Base):
    """执行计划中的单步。"""

    step_id: int = 0
    skill_id: str = ""
    action: str = ""
    description: str = ""
    skill_category: SkillCategory | None = None
    model_provider: ModelProvider | None = None
    requires_approval: bool = False
    depends_on: list[int] = Field(default_factory=list)
    expected_output: str = ""
    # 运行时状态
    status: str = "pending"
    result: Any = None
    error: str | None = None
    done: bool = False
    active: bool = False


class ExecutionPlan(_Base):
    """一次请求的完整执行计划。"""

    plan_id: str = ""
    intent: Intent | None = None
    steps: list[PlanStep] = Field(default_factory=list)
    status: str = "pending"
    # 时间预算与能力缺口（调用点以 dict 形式读写）
    budget: dict[str, Any] = Field(default_factory=dict)
    gap: dict[str, Any] = Field(default_factory=dict)
    planned: list[Any] = Field(default_factory=list)
    unscheduled: list[Any] = Field(default_factory=list)
    deferred: list[Any] = Field(default_factory=list)


class ApprovalRequest(_Base):
    """待审批请求 —— 人类在环的「待办单」。

    ``plan_id`` / ``step_id`` 是续跑的关键：没有它们，审批通过后无法定位
    「该从哪一步接着跑」（缺陷 D4 的根因之一，T1 起回填）。
    """

    request_id: str = ""
    plan_id: str = ""
    step_id: int = 0
    skill_id: str = ""
    action: str = ""
    description: str = ""
    skill_category: str = ""
    #: 影响说明 —— 审批卡片上「这一步会改动什么」，不能只有技能 id
    impact: str = ""
    feedback: str | None = None
    status: str = "pending"
    created_at: datetime = Field(default_factory=datetime.now)
    expires_at: datetime | None = None


class ApprovalResult(_Base):
    """审批结论留痕（历史记录用）。"""

    request_id: str = ""
    plan_id: str = ""
    step_id: int = 0
    decision: ApprovalDecision = ApprovalDecision.PENDING
    feedback: str | None = None
    decided_at: datetime = Field(default_factory=datetime.now)


class ExecutionReport(_Base):
    """一次执行的最终报告。

    ``status`` 取 ``success`` / ``partial`` / ``failed`` / ``awaiting_approval``
    / ``needs_clarification``：
    「partial」表示有步骤失败但下游仍在可用范围内跑完 —— 与「全失败」
    必须区分，否则用户分不清「一条没成」和「成了大部分」；
    「needs_clarification」表示**还没动手**（``system.clarify`` 在等用户补信息），
    它既不是成功也不是失败，不能写成「目标已达成」。
    """

    plan_id: str = ""
    intent: Intent | None = None
    status: str = "pending"
    steps_completed: int = 0
    steps_total: int = 0
    results: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    goal_achieved: bool | None = None
    completed_at: datetime = Field(default_factory=datetime.now)
