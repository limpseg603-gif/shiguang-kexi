"""平台 Agent —— 超星数据访问的统一门面。

## 为什么不让调用方直接 new 连接器

连接器持有 Playwright 浏览器实例，一个实例几十 MB、登录一次要几秒。
若每次请求都新建，会出现「同一账户反复登录」「两处登录态互相踢下线」。
因此这里做**按账户缓存**的连接器池：一个进程内，同一账户复用同一个连接器。

## 缓存键必须含账户（P3）

长生命周期单例如果只按 role 缓存，A 登录后 B 会直接复用 A 的连接器 ——
那等于「把 A 的作业与成绩给 B 看」。键是 ``(role, account)``，
其中 account 取自请求上下文（:mod:`src.context`）。

## 单角色现实（2026-09-14 起）

教师侧读写能力已整体下线，连接器只保留学生身份。``_CAP_ROLE`` 里仍列出
教师视角能力名，是为了让旧调用方拿到**可读的错误**而不是 ``KeyError``；
它们统一映射到学生连接器，真正调用时由连接器侧报「该能力已下线」。
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Optional

from loguru import logger

from src.agents.base import BaseAgent

__all__ = ["PlatformAgent"]

#: 写操作审批钩子：async (action, payload) -> bool
ApprovalHook = Callable[[str, dict[str, Any]], Awaitable[bool]]


class PlatformAgent(BaseAgent):
    """超星平台数据访问门面（按账户缓存连接器）。"""

    #: 学生视角的读能力
    _READ_CAPS: tuple[str, ...] = (
        "get_courses",
        "get_course_list",
        "get_chapter_tree",
        "get_discussion_data",
        "get_my_assignments",
        "get_student_list",
        "get_assignment_stats",
    )

    #: 写能力（一律需审批；当前已下线，保留名字用于给出可读错误）
    _WRITE_CAPS: tuple[str, ...] = (
        "publish_assignment",
        "post_announcement",
        "upload_content",
        "post_to_discussion",
    )

    #: 能力 → 角色。写能力与「全班名单/统计」历史上属教师视角。
    _CAP_ROLE: dict[str, str] = {
        "get_courses": "student",
        "get_course_list": "student",
        "get_chapter_tree": "student",
        "get_discussion_data": "student",
        "get_my_assignments": "student",
        "get_student_list": "teacher",
        "get_assignment_stats": "teacher",
        "publish_assignment": "teacher",
        "post_announcement": "teacher",
        "upload_content": "teacher",
        "post_to_discussion": "teacher",
    }

    #: 需要「课程上下文」三参数的方法 —— 缺一个就 500，因此集中在这里下发
    _SCOPED_METHODS: tuple[str, ...] = (
        "get_chapter_tree",
        "get_discussion_data",
        "get_student_list",
        "get_assignment_stats",
    )

    def __init__(
        self,
        connector: Optional[Any] = None,
        approval_hook: Optional[ApprovalHook] = None,
        bus: Optional[Any] = None,
    ) -> None:
        # 平台 Agent 不调模型，system_prompt 留空（BaseAgent 只提供总线与能力登记）
        super().__init__(name="platform_agent", system_prompt="", bus=bus)
        #: 注入模式：测试/演示用的替身连接器，所有角色共用
        self._injected = connector
        #: 真实模式：(role, account) → 连接器实例
        self._connectors: dict[tuple[str, str], Any] = {}
        #: 写操作审批钩子。**缺省即拒绝** —— 没有审批通道时宁可不动，
        #: 也不该让「没配审批」变成「默认放行」（post_to_discussion 会对外发帖）。
        self._approval_hook = approval_hook
        self._register_capabilities()

    # ── 能力注册 ──

    def _register_capabilities(self) -> None:
        """把门面方法挂上总线。

        只注册**当前真实存在**的六个能力：五个读 + 一个写。历史上的教师侧
        写能力（publish_assignment / post_announcement / upload_content）与
        全班名单已随学生端收口下线，**不注册** —— 注册了就等于宣称能做。
        """
        for capability in (
            "get_courses",
            "get_chapter_tree",
            "get_assignment_stats",
            "get_discussion_data",
            "get_my_assignments",
        ):
            self.register_capability(capability, self._make_reader(capability))
        self.register_capability("post_to_discussion", self._cap_post_to_discussion)

    def _make_reader(self, capability: str):
        """把一个读能力包成 ``async (payload) -> Any`` 的适配器。

        只透传 ``course_id / clazz_id / cpi`` 三件套；其它键（如调用方顺手带的
        ``weak_threshold``）不进连接器 —— 连接器不接受分析参数，
        透传过去只会变成 TypeError。
        """

        async def handler(payload: dict[str, Any]) -> Any:
            payload = payload or {}
            params = {
                key: payload.get(key)
                for key in ("course_id", "clazz_id", "cpi")
                if payload.get(key) is not None
            }
            return await self._invoke(capability, **params)

        handler.__doc__ = f"读能力：{capability}（经连接器取数，只透传课程定位三件套）"
        return handler

    async def _cap_post_to_discussion(self, payload: dict[str, Any]) -> dict[str, Any]:
        """发讨论区（写能力）—— 必须先过审批；未通过则**不执行**。"""
        payload = payload or {}
        content = str(payload.get("content") or "").strip()
        if not content:
            return {"status": "rejected", "action": "post_to_discussion", "reason": "内容为空"}

        approved = await self._ask_approval("post_to_discussion", payload)
        if not approved:
            logger.info("🚫 [PlatformAgent] 写操作未获审批，已取消：post_to_discussion")
            return {
                "status": "approval_rejected",
                "action": "post_to_discussion",
                "reason": "未获人工确认，未执行",
            }

        result = await self._invoke(
            "post_to_discussion",
            course_id=payload.get("course_id"),
            content=content,
        )
        return {"status": "done", "action": "post_to_discussion", "result": result}

    async def _ask_approval(self, action: str, payload: dict[str, Any]) -> bool:
        """征求审批。没有钩子 / 钩子抛错 → 一律**拒绝**（fail-closed）。"""
        if self._approval_hook is None:
            logger.warning(f"写操作 {action} 没有审批钩子，按拒绝处理")
            return False
        try:
            return bool(await self._approval_hook(action, payload))
        except Exception as exc:  # noqa: BLE001 - 审批失败必须当成"没批准"
            logger.warning(f"审批钩子执行失败，按拒绝处理：{type(exc).__name__}: {exc}")
            return False

    # ── 连接器获取 ──

    @property
    def connector(self) -> Any:
        """默认连接器（学生视角）—— 向后兼容旧调用方。"""
        return self._connector_for("get_courses")

    def _get_role_connector(self, role: str) -> Any:
        """按 ``(role, 当前账户)`` 取连接器（缓存复用）。

        账户为空（脚本/CLI 路径）时会话文件走全局命名，不复用他人的实例。
        """
        if self._injected is not None:
            return self._injected

        from src.context import get_current_account

        account = (get_current_account() or "").strip()
        key = (role or "student", account)
        existing = self._connectors.get(key)
        if existing is not None:
            if not self._is_stale(existing):
                return existing
            # 用户重新登录会改写会话文件；本实例的浏览器上下文还是旧 cookie，
            # 继续复用只会一路报「会话过期」直到重启服务（2026-10-26 实测踩到）。
            logger.info(
                f"♻️ 检测到学习通会话已更新（account={account or '(全局)'}），重建连接器"
            )
            self._connectors.pop(key, None)
            self._retire(existing)

        from src.connectors.chaoxing import ChaoxingConnector

        # 单角色现实：教师身份已下线，两个角色都指向同一套学生凭据
        connector = ChaoxingConnector(account=account or None)
        self._connectors[key] = connector
        logger.debug(f"PlatformAgent 创建连接器 role={role} account={account or '(全局)'}")
        return connector

    @staticmethod
    def _is_stale(connector: Any) -> bool:
        """连接器是否已被磁盘上的新会话超越。注入的替身没有这个概念。"""
        probe = getattr(connector, "session_stale", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception as exc:  # noqa: BLE001 - 判断失败不该让整条读取链挂掉
            logger.warning(f"会话新鲜度检查失败（按新鲜处理，不重建）：{exc}")
            return False

    @staticmethod
    def _retire(connector: Any) -> None:
        """丢弃一个过期连接器：有事件循环就后台优雅关闭。

        同步路径不能 await，而关闭浏览器是异步的；拿不到循环（同步脚本）
        就交给 GC —— 宁可让一个浏览器进程晚点被回收，也不能在这里阻塞或抛错。
        """
        close = getattr(connector, "close", None)
        if close is None:
            return
        try:
            asyncio.get_running_loop().create_task(close())
        except RuntimeError:
            logger.debug("无运行中的事件循环，过期连接器交由 GC 回收")

    def _connector_for(self, capability: str) -> Any:
        """按能力选连接器。未知能力 → 明确报错（不静默用学生身份顶替）。"""
        if self._injected is not None:
            return self._injected
        role = self._CAP_ROLE.get(capability)
        if role is None:
            raise ValueError(
                f"未知平台能力：{capability!r}（可用：{sorted(self._CAP_ROLE)}）"
            )
        return self._get_role_connector(role)

    # ── 参数组装 ──

    @classmethod
    def _build_kwargs(cls, method: str, **params: Any) -> dict[str, Any]:
        """按方法名下发 ``course_id / clazz_id / cpi``。

        这三个参数是超星课程页的定位三件套，缺一个就会 500 ——
        历史缺陷（B1）正是演示连接器没跟着改签名。集中在这里组装，
        让「连接器签名」与「调用方传参」只有一处约定。
        """
        kwargs: dict[str, Any] = dict(params)
        if method in cls._SCOPED_METHODS:
            for name in ("course_id", "clazz_id", "cpi"):
                kwargs.setdefault(name, params.get(name))
        return kwargs

    # ── 具体能力 ──

    async def get_courses(self) -> list[dict]:
        """我的在学课程清单。"""
        return await self._invoke("get_course_list")

    async def get_chapter_tree(
        self, course_id: str, clazz_id: Optional[str] = None, cpi: Optional[str] = None
    ) -> list[dict]:
        return await self._invoke(
            "get_chapter_tree", course_id=course_id, clazz_id=clazz_id, cpi=cpi
        )

    async def get_student_list(
        self, course_id: str, clazz_id: Optional[str] = None, cpi: Optional[str] = None
    ) -> list[dict]:
        return await self._invoke(
            "get_student_list", course_id=course_id, clazz_id=clazz_id, cpi=cpi
        )

    async def get_assignment_stats(
        self, course_id: str, clazz_id: Optional[str] = None, cpi: Optional[str] = None
    ) -> dict:
        return await self._invoke(
            "get_assignment_stats", course_id=course_id, clazz_id=clazz_id, cpi=cpi
        )

    async def get_discussion_data(
        self, course_id: str, clazz_id: Optional[str] = None, cpi: Optional[str] = None
    ) -> list[dict]:
        return await self._invoke(
            "get_discussion_data", course_id=course_id, clazz_id=clazz_id, cpi=cpi
        )

    async def get_my_assignments(
        self, course_id: str, clazz_id: Optional[str] = None, cpi: Optional[str] = None
    ) -> list[dict]:
        return await self._invoke(
            "get_my_assignments", course_id=course_id, clazz_id=clazz_id, cpi=cpi
        )

    # ── 分发 ──

    async def _invoke(self, method: str, **params: Any) -> Any:
        """按方法名分发到连接器，并统一组装参数。"""
        connector = self._connector_for(method if method in self._CAP_ROLE else "get_courses")
        fn = getattr(connector, method, None)
        if fn is None:
            raise ValueError(
                f"连接器 {type(connector).__name__} 不支持 {method}（能力可能已下线）"
            )
        return await fn(**self._build_kwargs(method, **params))

    async def close(self) -> None:
        """关闭所有连接器（应用 shutdown 时调用）。"""
        for connector in list(self._connectors.values()):
            closer = getattr(connector, "close", None)
            if closer is None:
                continue
            try:
                await closer()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不该阻断退出
                logger.warning(f"关闭连接器失败：{exc}")
        self._connectors.clear()
