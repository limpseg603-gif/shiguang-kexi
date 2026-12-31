"""
DataFlow Bus — 步骤间数据流动总线

解决缺陷 D2：规划产生的步骤不再是孤岛。
上游步骤的结构化输出通过本总线汇入下游步骤的执行上下文（StepContext），
由下游 Skill handler 注入 LLM prompt 或作为参数消费。

设计约束：
- 仅注入 depends_on 声明的直接上游（间接依赖经上游链逐跳传递）
- 总线实例随单次执行生命周期，执行间不共享状态
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from loguru import logger

from src.llm.schemas import ExecutionPlan, Intent, PlanStep


def output_to_text(output: Any, max_chars: int = 2000) -> str:
    """将任意步骤输出转为可注入 prompt 的文本（截断保护）"""
    if output is None:
        return ""
    if isinstance(output, str):
        text = output
    elif isinstance(output, (dict, list, tuple)):
        try:
            text = json.dumps(output, ensure_ascii=False, default=str, indent=2)
        except (TypeError, ValueError):
            text = str(output)
    else:
        text = str(output)
    if len(text) > max_chars:
        text = text[:max_chars] + f"...（截断，原长 {len(text)} 字符）"
    return text


@dataclass
class UpstreamRecord:
    """一条上游步骤输出记录"""

    step_id: int
    skill_id: str
    description: str
    output: Any


@dataclass
class StepContext:
    """
    单个步骤的执行上下文 —— Skill handler 的统一入参

    Attributes:
        step: 当前步骤
        intent: 原始用户意图
        upstream: 直接上游步骤的输出记录（按 depends_on 顺序）
    """

    step: PlanStep
    intent: Intent
    upstream: list[UpstreamRecord] = field(default_factory=list)

    @property
    def topic(self) -> str:
        """当前意图主题（便捷访问）"""
        return self.intent.topic or ""

    def outputs_by_skill_prefix(self, prefix: str) -> list[Any]:
        """按 skill_id 前缀过滤上游输出（如 'kg.' / 'rag.'）"""
        return [
            r.output for r in self.upstream if r.skill_id.startswith(prefix)
        ]

    def first_by_skill_prefix(self, prefix: str) -> Optional[Any]:
        """取匹配前缀的第一条上游输出，无则 None"""
        outputs = self.outputs_by_skill_prefix(prefix)
        return outputs[0] if outputs else None

    def format_for_prompt(self, max_chars_per_step: int = 2000) -> str:
        """
        将全部上游输出格式化为可注入 prompt 的文本块。
        无上游输出时返回空字符串。
        """
        if not self.upstream:
            return ""
        lines = ["【上游步骤输出】"]
        for record in self.upstream:
            lines.append(
                f"── 步骤{record.step_id}「{record.description}」"
                f"（{record.skill_id}）──"
            )
            lines.append(output_to_text(record.output, max_chars_per_step))
        return "\n".join(lines)


class DataFlowBus:
    """
    单次执行内的步骤输出总线

    使用方式:
        bus = DataFlowBus()
        bus.register_plan(plan)
        # 每步执行前:
        context = bus.build_context(step, intent)
        # 每步执行后:
        bus.record(step.step_id, result)
    """

    def __init__(self) -> None:
        self._outputs: dict[int, Any] = {}
        self._steps: dict[int, PlanStep] = {}

    def register_plan(self, plan: ExecutionPlan) -> None:
        """登记计划中的步骤元信息（重置上一轮输出）"""
        self._outputs.clear()
        self._steps = {s.step_id: s for s in plan.steps}

    def record(self, step_id: int, output: Any) -> None:
        """将某步骤的输出写入总线"""
        self._outputs[step_id] = output
        size = len(output_to_text(output, max_chars=10**7))
        logger.info(
            f"🔗 DataFlow: 步骤 {step_id} 输出已入总线（约 {size} 字符）"
        )

    def get(self, step_id: int, default: Any = None) -> Any:
        """读取某步骤的输出"""
        return self._outputs.get(step_id, default)

    def build_context(self, step: PlanStep, intent: Intent) -> StepContext:
        """
        为某步骤构建执行上下文：收集 depends_on 中已有输出的直接上游
        """
        records: list[UpstreamRecord] = []
        for dep_id in step.depends_on:
            output = self._outputs.get(dep_id)
            if output is None:
                logger.warning(
                    f"🔗 DataFlow: 步骤 {step.step_id} 的直接上游 "
                    f"{dep_id} 无可用输出（跳过/失败/未执行）"
                )
                continue
            dep_step = self._steps.get(dep_id)
            records.append(
                UpstreamRecord(
                    step_id=dep_id,
                    skill_id=dep_step.skill_id if dep_step else "",
                    description=dep_step.description if dep_step else "",
                    output=output,
                )
            )

        context = StepContext(step=step, intent=intent, upstream=records)
        if records:
            logger.info(
                f"🔗 DataFlow: 步骤 {step.step_id} 注入 "
                f"{len(records)} 条上游输出"
                f"（来源: {[r.step_id for r in records]}）"
            )
        return context