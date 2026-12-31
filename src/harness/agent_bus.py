"""
Agent Communication Bus — Agent 间通信总线

解决缺陷 D3（创新性核心）：Agent 不再是 LLM 的孤立 Prompt 包装，
通过本总线进行异步消息传递、能力协商与子任务委托。

协议（Contract-Net 精简版）：
- REQUEST  : 请求方将能力请求投递给全部候选 Agent
- OFFER    : 候选 Agent 应价（声明可承接）
- ACCEPT   : 请求方选中优胜者（priority 小者优先，同级先到优先）
- REJECT   : 落选 / 候选拒绝 / 超时 / 执行失败的通知
- DELEGATE : 定向子任务委托（不经协商，链式追踪防环）
- RESULT   : 执行结果回传
- STATUS   : 状态广播（供前端 Agent 消息流 / 观测）

设计约束：
- 全异步、单事件循环（与 harness 全栈 asyncio 一致）
- 请求方默认不与自己协商（候选集排除 sender）
- 消息全量入 history，listeners 可挂载 WS 扇出（T8 消息流直接复用）
- to_dict() 中 datetime 一律 ISO 字符串（T3 教训：datetime 会击穿 send_json）
"""

from __future__ import annotations

import asyncio
import itertools
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Optional

from loguru import logger


# ═══════════════════════════════════════
# 消息模型
# ═══════════════════════════════════════

class MessageType(str, Enum):
    REQUEST = "request"
    OFFER = "offer"
    ACCEPT = "accept"
    REJECT = "reject"
    DELEGATE = "delegate"
    RESULT = "result"
    STATUS = "status"


# 能力处理器统一签名：async (payload: dict) -> Any
CapabilityHandler = Callable[[dict[str, Any]], Awaitable[Any]]
# 应价策略（同步）：收到 REQUEST 时判断是否出价
OfferPolicy = Callable[[dict[str, Any]], bool]
# 消息监听器（WS 扇出 / 观测用）
MessageListener = Callable[["AgentMessage"], None]


@dataclass
class AgentMessage:
    """总线上流动的一条消息"""

    type: MessageType
    sender: str
    recipient: Optional[str] = None          # None = 广播语义（STATUS）
    capability: str = ""
    payload: Any = None
    request_id: str = ""                     # 协商关联 ID
    msg_id: str = ""
    timestamp: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> dict[str, Any]:
        """JSON 安全序列化（datetime → ISO 字符串）"""
        return {
            "msg_id": self.msg_id,
            "type": self.type.value,
            "sender": self.sender,
            "recipient": self.recipient,
            "capability": self.capability,
            "payload": self.payload,
            "request_id": self.request_id,
            "timestamp": self.timestamp.isoformat(),
        }


# ═══════════════════════════════════════
# 异常体系
# ═══════════════════════════════════════

class NegotiationError(Exception):
    """协商/委托失败基类"""


class NoCapableAgentError(NegotiationError):
    """无任何候选 Agent 可承接"""


class NegotiationFailedError(NegotiationError):
    """候选全部拒绝 / 执行方返回失败"""


class NegotiationTimeoutError(NegotiationError):
    """协商或执行超时（总线已记录 REJECT）"""


class DelegationCycleError(NegotiationError):
    """委托链成环或超深"""


# ═══════════════════════════════════════
# 内部结构
# ═══════════════════════════════════════

@dataclass
class _CapabilityRegistration:
    agent: str
    capability: str
    handler: CapabilityHandler
    priority: int = 100                      # 小 = 优先
    can_handle: Optional[OfferPolicy] = None  # None = 总是应价


@dataclass
class _Offer:
    agent: str
    priority: int
    seq: int


@dataclass
class _Negotiation:
    """一次协商/委托的进行态"""

    request_id: str
    requester: str
    capability: str
    candidates: set[str]
    deadline: float
    offers: list[_Offer] = field(default_factory=list)
    answered: set[str] = field(default_factory=set)
    first_offer_at: Optional[float] = None
    offers_event: asyncio.Event = field(default_factory=asyncio.Event)
    result_future: Optional[asyncio.Future] = None
    accepted_agent: Optional[str] = None


MAX_DELEGATION_DEPTH = 5


class AgentBus:
    """
    Agent 通信总线

    使用方式:
        bus = AgentBus()
        bus.register_capability("agent_b", "generate_exercise", handler)
        result = await bus.request("agent_a", "generate_exercise", {"topic": "栈"})

    Agent 侧无需主动监听：注册能力即获得消费者协程（惰性启动）。
    """

    def __init__(self, history_maxlen: int = 200) -> None:
        self._inboxes: dict[str, asyncio.Queue] = {}
        self._capabilities: dict[str, list[_CapabilityRegistration]] = defaultdict(list)
        self._consumers: dict[str, asyncio.Task] = {}
        self._pending: dict[str, _Negotiation] = {}
        self._listeners: list[MessageListener] = []
        self._history: deque[AgentMessage] = deque(maxlen=history_maxlen)
        self._seq = itertools.count(1)

    # ═══════════════════════════════════════
    # 注册与发现
    # ═══════════════════════════════════════

    def register_agent(self, name: str) -> None:
        """登记 Agent（创建收件箱；消费者协程惰性启动）"""
        if name not in self._inboxes:
            self._inboxes[name] = asyncio.Queue()
            logger.debug(f"🚌 AgentBus: 登记 Agent「{name}」")

    def register_capability(
        self,
        agent: str,
        capability: str,
        handler: CapabilityHandler,
        *,
        priority: int = 100,
        can_handle: Optional[OfferPolicy] = None,
    ) -> None:
        """注册能力：agent 声明可承接 capability"""
        self.register_agent(agent)
        regs = self._capabilities[capability]
        # 重复注册 = 覆盖（重载场景）
        regs[:] = [r for r in regs if r.agent != agent]
        regs.append(
            _CapabilityRegistration(
                agent=agent,
                capability=capability,
                handler=handler,
                priority=priority,
                can_handle=can_handle,
            )
        )
        regs.sort(key=lambda r: r.priority)
        logger.info(
            f"🚌 AgentBus: 「{agent}」注册能力 {capability}"
            f"（priority={priority}，该能力候选数={len(regs)}）"
        )

    def who_can(self, capability: str) -> list[str]:
        """动态发现：按优先级返回可承接某能力的 Agent 名"""
        return [r.agent for r in self._capabilities.get(capability, [])]

    def capabilities(self) -> dict[str, list[str]]:
        """全量能力清单：capability -> [agent, ...]"""
        return {cap: [r.agent for r in regs] for cap, regs in self._capabilities.items()}

    # ═══════════════════════════════════════
    # 监听与历史（T8 前端消息流复用）
    # ═══════════════════════════════════════

    def add_listener(self, listener: MessageListener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener: MessageListener) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    @property
    def history(self) -> list[dict[str, Any]]:
        """消息历史（JSON 安全，新消息在后）"""
        return [m.to_dict() for m in self._history]

    # ═══════════════════════════════════════
    # 协商协议：REQUEST → OFFER → ACCEPT/REJECT → RESULT
    # ═══════════════════════════════════════

    async def request(
        self,
        sender: str,
        capability: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 30.0,
        offer_window: float = 0.2,
    ) -> Any:
        """
        发起能力协商：向全部候选广播 REQUEST，收集 OFFER 后择优 ACCEPT，
        等待优胜者执行 RESULT 并返回其结果。

        Args:
            sender: 请求方 Agent 名（自动排除于候选集）
            capability: 能力标识
            payload: 请求载荷（原样转交执行 handler）
            timeout: 总时限（协商+执行，秒）
            offer_window: 首个 OFFER 到达后继续收价的窗口（秒）

        Returns:
            优胜者 handler 的返回值

        Raises:
            NoCapableAgentError: 无候选
            NegotiationFailedError: 候选全部拒绝 / 执行失败
            NegotiationTimeoutError: 协商或执行超时（总线已记录 REJECT）
        """
        payload = payload or {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        candidates = [r for r in self._capabilities.get(capability, []) if r.agent != sender]
        request_id = f"req-{next(self._seq)}"

        if not candidates:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender="bus", recipient=sender,
                capability=capability, request_id=request_id,
                payload={"reason": f"无候选 Agent 可承接 {capability}"},
            ))
            raise NoCapableAgentError(f"无候选 Agent 可承接: {capability}")

        neg = _Negotiation(
            request_id=request_id,
            requester=sender,
            capability=capability,
            candidates={r.agent for r in candidates},
            deadline=deadline,
            result_future=loop.create_future(),
        )
        self._pending[request_id] = neg
        logger.info(
            f"🤝 协商开始 [{request_id}]: 「{sender}」请求 {capability}"
            f"（候选: {[r.agent for r in candidates]}）"
        )

        try:
            # 1) 投递 REQUEST
            for reg in candidates:
                self._post(AgentMessage(
                    type=MessageType.REQUEST, sender=sender, recipient=reg.agent,
                    capability=capability, payload=payload, request_id=request_id,
                ))

            # 2) 收集 OFFER（全员应答即提前结束；首个 OFFER 后仅再等 offer_window）
            while True:
                if neg.answered >= neg.candidates:
                    break
                now = loop.time()
                if neg.offers and neg.first_offer_at is not None and (
                    now - neg.first_offer_at >= offer_window
                ):
                    break
                remaining = deadline - now
                if remaining <= 0:
                    break
                wait_t = remaining
                if neg.offers and neg.first_offer_at is not None:
                    wait_t = min(remaining, offer_window - (now - neg.first_offer_at))
                try:
                    await asyncio.wait_for(neg.offers_event.wait(), timeout=max(wait_t, 0))
                except asyncio.TimeoutError:
                    break
                neg.offers_event.clear()

            # 3) 无 OFFER → REJECT 收尾
            if not neg.offers:
                timed_out = loop.time() >= deadline
                reason = "协商超时无 OFFER" if timed_out else "全部候选拒绝"
                self._post(AgentMessage(
                    type=MessageType.REJECT, sender="bus", recipient=sender,
                    capability=capability, request_id=request_id,
                    payload={"reason": reason},
                ))
                if timed_out:
                    raise NegotiationTimeoutError(f"{capability} 协商超时（无 OFFER）")
                raise NegotiationFailedError(f"{capability} 全部候选拒绝")

            # 4) 择优 ACCEPT，落选 REJECT
            winner = min(neg.offers, key=lambda o: (o.priority, o.seq))
            neg.accepted_agent = winner.agent
            for offer in neg.offers:
                if offer.agent == winner.agent:
                    continue
                self._post(AgentMessage(
                    type=MessageType.REJECT, sender=sender, recipient=offer.agent,
                    capability=capability, request_id=request_id,
                    payload={"reason": f"落选（优胜者: {winner.agent}）"},
                ))
            self._post(AgentMessage(
                type=MessageType.ACCEPT, sender=sender, recipient=winner.agent,
                capability=capability, payload=payload, request_id=request_id,
            ))
            logger.info(f"🤝 协商定标 [{request_id}]: {capability} → 「{winner.agent}」")

            # 5) 等待执行结果
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise NegotiationTimeoutError(f"{capability} 定标后时限已尽")
            try:
                return await asyncio.wait_for(neg.result_future, timeout=remaining)
            except asyncio.TimeoutError:
                self._post(AgentMessage(
                    type=MessageType.REJECT, sender="bus", recipient=sender,
                    capability=capability, request_id=request_id,
                    payload={"reason": f"执行超时（执行方: {winner.agent}）"},
                ))
                raise NegotiationTimeoutError(
                    f"{capability} 执行超时（执行方: {winner.agent}）"
                )
        finally:
            self._pending.pop(request_id, None)

    # ═══════════════════════════════════════
    # 委托机制：DELEGATE → RESULT（链式防环）
    # ═══════════════════════════════════════

    async def delegate(
        self,
        sender: str,
        capability: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        target: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Any:
        """
        将子任务定向委托给某 Agent（不经协商）。

        Args:
            sender: 委托方
            capability: 能力标识
            payload: 载荷（自动注入 _delegation_chain 用于防环）
            target: 指定受托方；缺省取优先级最高的候选（排除 sender）
            timeout: 执行时限

        Raises:
            DelegationCycleError: 委托链成环或超深
            NoCapableAgentError: 无受托方
            NegotiationTimeoutError: 执行超时
        """
        payload = dict(payload or {})
        chain = list(payload.get("_delegation_chain", []))
        if sender in chain or len(chain) >= MAX_DELEGATION_DEPTH:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender="bus", recipient=sender,
                capability=capability,
                payload={"reason": f"委托链成环/超深: {chain + [sender]}"},
            ))
            raise DelegationCycleError(f"委托链成环/超深: {chain + [sender]}")

        regs = [r for r in self._capabilities.get(capability, []) if r.agent != sender]
        reg = next((r for r in regs if r.agent == target), None) if target else (
            regs[0] if regs else None
        )
        if reg is None:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender="bus", recipient=sender,
                capability=capability,
                payload={"reason": f"无受托 Agent 可承接 {capability}"},
            ))
            raise NoCapableAgentError(f"无受托 Agent 可承接: {capability}")
        if reg.agent in chain:
            # 受托方已在链上（如 A→B→A）→ 成环
            self._post(AgentMessage(
                type=MessageType.REJECT, sender="bus", recipient=sender,
                capability=capability,
                payload={"reason": f"委托链成环: {chain + [reg.agent]}"},
            ))
            raise DelegationCycleError(f"委托链成环: {chain + [reg.agent]}")

        chain.append(sender)
        payload["_delegation_chain"] = chain

        loop = asyncio.get_running_loop()
        request_id = f"dlg-{next(self._seq)}"
        neg = _Negotiation(
            request_id=request_id,
            requester=sender,
            capability=capability,
            candidates={reg.agent},
            deadline=loop.time() + timeout,
            result_future=loop.create_future(),
            accepted_agent=reg.agent,
        )
        self._pending[request_id] = neg
        logger.info(
            f"📤 委托 [{request_id}]: 「{sender}」→「{reg.agent}」{capability}"
            f"（链: {' → '.join(chain)}）"
        )

        try:
            self._post(AgentMessage(
                type=MessageType.DELEGATE, sender=sender, recipient=reg.agent,
                capability=capability, payload=payload, request_id=request_id,
            ))
            return await asyncio.wait_for(neg.result_future, timeout=timeout)
        except asyncio.TimeoutError:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender="bus", recipient=sender,
                capability=capability, request_id=request_id,
                payload={"reason": f"委托执行超时（受托方: {reg.agent}）"},
            ))
            raise NegotiationTimeoutError(
                f"{capability} 委托执行超时（受托方: {reg.agent}）"
            )
        finally:
            self._pending.pop(request_id, None)

    # ═══════════════════════════════════════
    # 状态广播
    # ═══════════════════════════════════════

    def broadcast_status(
        self,
        sender: str,
        status: str,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        """Agent 状态变更广播（listeners / 前端消息流消费）"""
        self._post(AgentMessage(
            type=MessageType.STATUS, sender=sender, recipient=None,
            payload={"status": status, "detail": detail or {}},
        ))

    # ═══════════════════════════════════════
    # 清理
    # ═══════════════════════════════════════

    async def close(self) -> None:
        """取消全部消费者协程（测试 teardown / 服务关停用）"""
        for task in self._consumers.values():
            task.cancel()
        if self._consumers:
            await asyncio.gather(*self._consumers.values(), return_exceptions=True)
        self._consumers.clear()
        self._pending.clear()

    # ═══════════════════════════════════════
    # 内部：消息路由 + 消费者
    # ═══════════════════════════════════════

    def _post(self, msg: AgentMessage) -> None:
        """记录 + 扇出 + 路由一条消息"""
        msg.msg_id = f"msg-{next(self._seq)}"
        self._history.append(msg)
        for listener in list(self._listeners):
            try:
                listener(msg)
            except Exception as e:  # 监听器故障不得阻断总线
                logger.warning(f"🚌 AgentBus 监听器异常: {e}")

        if msg.type in (MessageType.REQUEST, MessageType.ACCEPT, MessageType.DELEGATE):
            # 定向控制消息 → 收件箱（触发消费者处理）
            if msg.recipient:
                self._ensure_consumer(msg.recipient)
                inbox = self._inboxes.get(msg.recipient)
                if inbox is not None:
                    inbox.put_nowait(msg)
        elif msg.type == MessageType.OFFER:
            neg = self._pending.get(msg.request_id)
            if neg is not None and msg.sender in neg.candidates:
                reg = self._find_registration(msg.sender, msg.capability)
                neg.offers.append(_Offer(
                    agent=msg.sender,
                    priority=reg.priority if reg else 100,
                    seq=next(self._seq),
                ))
                neg.answered.add(msg.sender)
                if neg.first_offer_at is None:
                    try:
                        neg.first_offer_at = asyncio.get_running_loop().time()
                    except RuntimeError:
                        neg.first_offer_at = 0.0
                neg.offers_event.set()
        elif msg.type == MessageType.RESULT:
            neg = self._pending.get(msg.request_id)
            if (
                neg is not None
                and neg.result_future is not None
                and not neg.result_future.done()
            ):
                neg.result_future.set_result(msg.payload)
        elif msg.type == MessageType.REJECT:
            neg = self._pending.get(msg.request_id)
            if neg is not None and msg.recipient == neg.requester:
                if msg.sender == neg.accepted_agent:
                    # 执行方失败 → 让 request/delegate 调用方拿到异常
                    if neg.result_future is not None and not neg.result_future.done():
                        reason = (msg.payload or {}).get("reason", "执行失败") \
                            if isinstance(msg.payload, dict) else "执行失败"
                        neg.result_future.set_exception(
                            NegotiationFailedError(f"{msg.capability}: {reason}")
                        )
                elif msg.sender in neg.candidates:
                    # 候选谢绝 REQUEST
                    neg.answered.add(msg.sender)
                    neg.offers_event.set()
            elif msg.recipient:
                # 落选/通知类 REJECT → 投递收件箱（仅作知会）
                inbox = self._inboxes.get(msg.recipient)
                if inbox is not None:
                    inbox.put_nowait(msg)

    def _find_registration(
        self, agent: str, capability: str
    ) -> Optional[_CapabilityRegistration]:
        for reg in self._capabilities.get(capability, []):
            if reg.agent == agent:
                return reg
        return None

    def _ensure_consumer(self, agent: str) -> None:
        task = self._consumers.get(agent)
        if task is not None and not task.done():
            return
        try:
            self._consumers[agent] = asyncio.create_task(self._consume(agent))
        except RuntimeError:
            # 无运行中事件循环（同步上下文注册）：留待首个异步操作启动
            pass

    async def _consume(self, agent: str) -> None:
        """Agent 收件箱消费者：REQUEST→OFFER/REJECT；ACCEPT/DELEGATE→执行→RESULT"""
        inbox = self._inboxes[agent]
        while True:
            msg = await inbox.get()
            try:
                if msg.type == MessageType.REQUEST:
                    await self._on_request(agent, msg)
                elif msg.type in (MessageType.ACCEPT, MessageType.DELEGATE):
                    await self._on_execute(agent, msg)
                # REJECT 通知类消息无需动作（仅知会）
            except Exception as e:
                logger.exception(f"🚌 AgentBus 消费者「{agent}」处理异常: {e}")

    async def _on_request(self, agent: str, msg: AgentMessage) -> None:
        reg = self._find_registration(agent, msg.capability)
        willing = reg is not None and (
            reg.can_handle is None or reg.can_handle(msg.payload or {})
        )
        if willing:
            self._post(AgentMessage(
                type=MessageType.OFFER, sender=agent, recipient=msg.sender,
                capability=msg.capability, request_id=msg.request_id,
            ))
        else:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender=agent, recipient=msg.sender,
                capability=msg.capability, request_id=msg.request_id,
                payload={"reason": "无此能力或策略拒绝"} if reg is None else {"reason": "策略拒绝"},
            ))

    async def _on_execute(self, agent: str, msg: AgentMessage) -> None:
        reg = self._find_registration(agent, msg.capability)
        if reg is None:
            self._post(AgentMessage(
                type=MessageType.REJECT, sender=agent, recipient=msg.sender,
                capability=msg.capability, request_id=msg.request_id,
                payload={"reason": "无此能力"},
            ))
            return
        try:
            result = await reg.handler(msg.payload or {})
        except Exception as e:
            logger.warning(f"🚌 能力执行失败 [{msg.request_id}] {agent}/{msg.capability}: {e}")
            self._post(AgentMessage(
                type=MessageType.REJECT, sender=agent, recipient=msg.sender,
                capability=msg.capability, request_id=msg.request_id,
                payload={"reason": f"执行异常: {e}"},
            ))
            return
        self._post(AgentMessage(
            type=MessageType.RESULT, sender=agent, recipient=msg.sender,
            capability=msg.capability, payload=result, request_id=msg.request_id,
        ))


# 全局单例（对齐 orchestrator / approval_gate 的单例惯例；三 Agent 接入使用）
agent_bus = AgentBus()
