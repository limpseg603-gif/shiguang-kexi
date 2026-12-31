"""
Agent 团队组建 — T5 统一接线点

创建/复用 AgentBus，实例化三 Agent（Student/Analytics/Platform），
注册全部 Bus 能力，返回团队 dict。
（2026-09-14 学生端收口：原 Teacher Agent 已删除。）

与 HarnessOrchestrator 生命周期解耦：orchestrator 通过 attach_agent_bus()
接入同一 Bus 后即可 who_can() 路由；本函数不改动 orchestrator 内部状态。
"""

from __future__ import annotations
from typing import Any, Awaitable, Callable, Optional

from loguru import logger

from src.harness.agent_bus import AgentBus, agent_bus as global_agent_bus
from src.agents.student_agent import StudentAgent
from src.agents.analytics_agent import AnalyticsAgent
from src.agents.platform_agent import PlatformAgent

# 审批钩子签名：async (action: str, payload: dict) -> bool
ApprovalHook = Callable[[str, dict[str, Any]], Awaitable[bool]]


def build_agent_team(
    bus: Optional[AgentBus] = None,
    connector: Optional[Any] = None,
    approval_hook: Optional[ApprovalHook] = None,
    use_global_bus: bool = False,
) -> dict[str, Any]:
    """
    组建三 Agent 团队并接入 Bus。

    2026-09-18：原为「四 Agent」，教师侧于 09-14 随学生端收口拆除后，
    Student / Analytics / Platform 三个是本项目**全部**的在册 Agent。

    Args:
        bus: 传入则复用；None 时按 use_global_bus 选全局单例或新建隔离实例
        connector: 注入 PlatformAgent 的超星连接器（测试传 mock）
        approval_hook: 注入 PlatformAgent 写操作审批钩子（测试传自动过审）
        use_global_bus: True 用全局 agent_bus 单例（生产）；False 新建实例（测试隔离）

    Returns:
        {"bus", "student", "analytics", "platform"}
    """
    if bus is None:
        bus = global_agent_bus if use_global_bus else AgentBus()

    student = StudentAgent(bus=bus)
    analytics = AnalyticsAgent(bus=bus)
    platform = PlatformAgent(
        connector=connector, approval_hook=approval_hook, bus=bus
    )

    team = {
        "bus": bus,
        "student": student,
        "analytics": analytics,
        "platform": platform,
    }
    logger.info(
        "👥 [AgentTeam] 三 Agent 上线（学生端）: "
        f"student({len(student._capabilities)}) / "
        f"analytics({len(analytics._capabilities)}) / platform({len(platform._capabilities)}) 能力已注册"
    )
    return team
