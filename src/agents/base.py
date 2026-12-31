"""Agent 基类 —— 会话历史、对话调用、能力声明。

## 职责边界

基类只做三件事，**不含任何业务逻辑**：

1. **对话历史**：``add_message`` / ``clear_history``，让多轮辅导能接上上下文；
2. **模型调用**：``call_llm`` / ``call_llm_json``，把 provider 解析与错误
   处理收在一处，子类只管写 prompt；
3. **能力声明**：``register_capability``，向 AgentBus 登记「我能做什么」。

业务（怎么提问、怎么归因、怎么推荐）全部在子类里 —— 这样基类不会长成
一个谁都不敢改的大泥球。

## 历史为什么要有上限

苏格拉底式辅导是长对话，历史会一直涨。超过 ``max_history`` 时丢最早的几条
（不是最新的）—— 最新的上下文才是有用的。同时保留第一条 system 语义：
由 ``system_prompt`` 在每次调用时重新注入，不存进历史，避免被裁掉。
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from loguru import logger

from src.llm.client import LLMUnavailable, llm_client
from src.llm.schemas import ModelProvider

__all__ = ["BaseAgent"]

#: 历史保留条数上限（一问一答算两条）
_DEFAULT_MAX_HISTORY = 20


class BaseAgent:
    """所有 Agent 的共同底座。"""

    def __init__(
        self,
        name: str,
        system_prompt: str = "",
        default_model: ModelProvider = ModelProvider.DEEPSEEK,
        bus: Optional[Any] = None,
        max_history: int = _DEFAULT_MAX_HISTORY,
    ) -> None:
        self.name = name
        self.system_prompt = system_prompt
        self.default_model = default_model
        self.bus = bus
        self.max_history = max_history
        self._history: list[dict[str, str]] = []
        #: 能力名 → {"handler": 可调用对象, "description": 说明}
        #: 数据形状与子类 ``handle()`` 的用法绑定（``self._capabilities[action]["handler"]``）
        self._capabilities: dict[str, dict[str, Any]] = {}

        if bus is not None:
            try:
                bus.register_agent(name)
            except Exception as exc:  # noqa: BLE001 - 总线异常不该阻断构造
                logger.warning(f"Agent「{name}」登记到总线失败：{exc}")

    # ── 历史 ──

    def add_message(self, role: str, content: str) -> None:
        """追加一条对话（role ∈ user / assistant）。"""
        self._history.append({"role": role, "content": content})
        overflow = len(self._history) - self.max_history
        if overflow > 0:
            del self._history[:overflow]

    def clear_history(self) -> None:
        """清空历史（每次独立任务开始前调用，避免串题）。"""
        self._history.clear()

    @property
    def history(self) -> list[dict[str, str]]:
        return list(self._history)

    # ── 能力 ──

    def register_capability(self, capability: str, handler: Callable[..., Any]) -> None:
        """声明「我能承接某能力」。

        ``handler`` 签名约定为 ``async (payload: dict) -> Any`` ——
        AgentBus 委派时按这个形状调用。
        """
        self._capabilities[capability] = {
            "handler": handler,
            "description": getattr(handler, "__doc__", "") or "",
        }
        if self.bus is not None:
            try:
                self.bus.register_capability(self.name, capability, handler)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"Agent「{self.name}」能力 {capability} 登记失败：{exc}"
                )
        logger.debug(f"Agent「{self.name}」登记能力：{capability}")

    def capabilities(self) -> list[str]:
        return sorted(self._capabilities)

    async def request_capability(self, capability: str, payload: dict[str, Any]) -> Any:
        """向总线请求别家 Agent 的能力（自身未接入总线时**明确报错**）。

        刻意不返回 ``None`` 兜底：那会让「没接总线」看起来像「对端返回空」，
        调用方接着往下算，最后得出一个错的结论。
        """
        if self.bus is None:
            raise RuntimeError(
                f"Agent「{self.name}」未接入 AgentBus，无法请求能力 {capability}"
            )
        return await self.bus.request(self.name, capability, payload or {})

    # ── 模型调用 ──

    def _messages(self, prompt: str) -> list[dict[str, str]]:
        msgs: list[dict[str, str]] = []
        if self.system_prompt:
            msgs.append({"role": "system", "content": self.system_prompt})
        msgs.extend(self._history)
        msgs.append({"role": "user", "content": prompt})
        return msgs

    async def call_llm(
        self,
        prompt: str,
        *,
        model: Optional[str] = None,
        provider: Optional[ModelProvider | str] = None,
        temperature: float = 0.7,
        max_tokens: int = 1024,
    ) -> str:
        """单轮对话，返回纯文本。

        成功时把这一问一答写进历史；失败时**不写** —— 半截对话会让下一轮
        模型误以为"刚才已经回答过了"。
        """
        resp = await llm_client.chat(
            self._messages(prompt),
            provider=provider or self.default_model,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        text = str(resp.get("content") or "") if isinstance(resp, dict) else str(resp)
        self.add_message("user", prompt)
        self.add_message("assistant", text)
        return text

    async def call_llm_json(
        self,
        prompt: str,
        *,
        json_schema: Optional[dict[str, Any]] = None,
        model: Optional[str] = None,
        provider: Optional[ModelProvider | str] = None,
        temperature: float = 0.2,
        max_tokens: int = 2048,
    ) -> Any:
        """要求结构化输出，返回已解析对象。"""
        return await llm_client.chat_json(
            messages=self._messages(prompt),
            json_schema=json_schema,
            provider=provider or self.default_model,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    # ── 诊断 ──

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r}, caps={len(self._capabilities)})"


#: 导出给子类做异常判断（「模型不可用」与「调用出错」要分开处理）
__all__.append("LLMUnavailable")
