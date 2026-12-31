"""模型路由 —— 按步骤特征决定用哪家模型，以及「这一步根本不需要模型」。

## 为什么不统一用一个大模型

三类步骤的成本差异极大：

* **纯本地计算**（查图谱、读课表、写课表）—— 不需要模型，路由必须返回
  ``None``。若这里返回一个模型，编排器会白白为一次确定性查询付一次调用费。
* **长文本生成**（教案、习题、学情分析）—— 走主模型 DeepSeek。
* **复杂推理**（多目标学习方案、路径规划）—— 走 Kimi（若启用）。

Kimi 未启用时一律回落 DeepSeek，**并在日志里说明回落原因** ——
静默回落会让「为什么变慢了/变差了」无从追查。
"""

from __future__ import annotations

from typing import Optional

from loguru import logger

from src.config import settings
from src.llm.schemas import ModelProvider, PlanStep, SkillCategory

__all__ = ["ModelRouter", "model_router"]

#: 完全不需要大模型的技能分类
_NO_LLM_CATEGORIES = {
    SkillCategory.KG,
    SkillCategory.SCHEDULE,
    SkillCategory.SYSTEM,
}

#: 复杂推理场景（走 Kimi）
_COMPLEX_ACTIONS = {
    "study_plan",
    "learning_path",
    "generate_review_plan",
    "replan",
}


class ModelRouter:
    """步骤 → 模型。返回 ``None`` 表示该步骤不调模型。"""

    def route(self, step: PlanStep) -> Optional[ModelProvider]:
        """决定本步骤使用的模型提供方。"""
        # 步骤自带指定 → 尊重（规划器显式标注的意图优先）
        if step.model_provider is not None:
            provider = step.model_provider
            if isinstance(provider, str):
                try:
                    provider = ModelProvider(provider)
                except ValueError:
                    provider = ModelProvider.DEEPSEEK
            if provider is ModelProvider.KIMI and not settings.kimi_enabled:
                logger.info(
                    f"步骤 {step.step_id} 指定 Kimi 但未启用（KIMI_ENABLED=false），回落 DeepSeek"
                )
                return ModelProvider.DEEPSEEK
            return provider

        if step.skill_category in _NO_LLM_CATEGORIES:
            return None

        if step.action in _COMPLEX_ACTIONS:
            if settings.kimi_enabled:
                return ModelProvider.KIMI
            logger.debug(
                f"步骤 {step.step_id} 属复杂推理但 Kimi 未启用，使用 DeepSeek"
            )
            return ModelProvider.DEEPSEEK

        return ModelProvider.DEEPSEEK


#: 全局单例
model_router = ModelRouter()
