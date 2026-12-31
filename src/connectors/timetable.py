"""拾光课表桥接客户端 —— 智能体侧访问课表系统的唯一出口。

对端是课表系统的 ``agent_bridge``（Django），鉴权用请求头 ``X-Agent-Token``。
这一层只负责传输与错误转译，**不做任何算法**：
节次解析、学期规范化、时间栅格都在 :mod:`src.scheduling.slots`。

错误处理约定：所有失败都抛 :class:`TimetableBridgeError`，消息面向人可读，
便于 Agent 层把它当作"可降级原因"直接呈现给学生，而不是抛栈。
"""

from __future__ import annotations

from typing import Any, Optional

import httpx
from loguru import logger

from src.config import settings
from src.scheduling.slots import (
    TimeGrid,
    current_semester,
    normalize_semester,
    parse_periods,
    parse_week_parity,
    parse_week_set,
    rank_semesters,
    weeks_from_rule,
)

#: 桥接错误码 → 面向学生的可读说明
_FRIENDLY = {
    "unauthorized": "课表服务拒绝了本次访问（Token 不正确）",
    "bridge_disabled": "课表服务尚未配置智能体访问凭据（AGENT_BRIDGE_TOKEN）",
    "user_not_found": "课表系统里没有这个学生账号",
    "bad_semester": "学期格式不合法",
    "bad_request": "请求内容不完整",
    "username_missing": "未指定课表系统用户名（.env 的 TIMETABLE_USERNAME 也没配）",
}


class TimetableBridgeError(RuntimeError):
    """桥接调用失败（未配置 / 不可达 / 鉴权失败 / 业务错误）"""

    def __init__(self, message: str, *, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def friendly(self) -> str:
        return _FRIENDLY.get(self.code, str(self))


def _normalize_base_url(url: str) -> str:
    """校验并规范化服务地址。

    必须在构造期就拒绝坏地址 —— httpx 的 ``InvalidURL`` **不是** ``HTTPError``
    的子类，若留到请求时才炸，会被上层当成未捕获异常而非可降级错误。
    """
    url = (url or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise TimetableBridgeError(
            f"课表服务地址必须是 http(s) 开头的 URL：{url!r}", code="bad_base_url"
        )
    try:
        httpx.URL(url)
    except (httpx.InvalidURL, ValueError) as exc:
        raise TimetableBridgeError(
            f"课表服务地址非法：{url!r}（{exc}）", code="bad_base_url"
        ) from exc
    return url


class TimetableClient:
    """课表系统桥接客户端（异步）"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: Optional[float] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        # 语义与 token 对齐：只有 None 才回退默认值；显式传入（含空串）一律校验，
        # 避免 base_url="" 被静默当成"用默认"，让配置错误藏起来。
        self.base_url = _normalize_base_url(
            settings.timetable_base_url if base_url is None else base_url
        )
        self.token = token if token is not None else settings.agent_bridge_token
        self.timeout = timeout or settings.timetable_timeout
        #: 测试可注入 httpx.MockTransport，使 HTTP 层无需真实服务即可验证
        self.transport = transport

    # ── 内部 ──

    @property
    def configured(self) -> bool:
        return bool(self.token)

    @property
    def force_http(self) -> bool:
        """是否强制走 HTTP。

        注入了 ``transport`` 就为 True —— 单测注入 MockTransport 时必须打 HTTP，
        否则会被自动切到进程内桥接，测的就不是 HTTP 那一段了。
        """
        return self.transport is not None

    def _in_process_available(self) -> bool:
        """内嵌形态下走进程内桥接（部署里根本没有 8080 端口）。"""
        if self.force_http:
            return False
        try:
            from src import timetable_embed

            return bool(timetable_embed.is_ready())
        except Exception:  # noqa: BLE001
            return False

    def _headers(self) -> dict[str, str]:
        return {"X-Agent-Token": self.token, "Accept": "application/json"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if not self.configured:
            raise TimetableBridgeError(
                "未配置 AGENT_BRIDGE_TOKEN，无法访问课表系统",
                code="bridge_disabled",
            )

        # ── 内嵌形态：进程内桥接（部署里没有 8080，HTTP 一定连不上）──
        if self._in_process_available():
            import asyncio

            from src import timetable_embed

            status, payload = await asyncio.to_thread(
                timetable_embed.call_bridge,
                method,
                path,
                params=params,
                json_body=json_body,
                token=self.token,
            )
            if status >= 400:
                raise TimetableBridgeError(
                    str(payload.get("detail") or payload.get("error") or "课表桥接调用失败"),
                    code=str(payload.get("error") or ""),
                    status=status,
                )
            return payload if isinstance(payload, dict) else {"data": payload}

        url = f"{self.base_url}/agent-bridge/{path.lstrip('/')}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                resp = await client.request(
                    method, url, params=params, json=json_body, headers=self._headers()
                )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise TimetableBridgeError(
                f"课表服务不可达（{self.base_url}）：{type(exc).__name__}",
                code="unreachable",
            ) from exc

        try:
            payload = resp.json()
        except ValueError:
            raise TimetableBridgeError(
                f"课表服务返回了非 JSON 内容（HTTP {resp.status_code}）",
                code="bad_response",
                status=resp.status_code,
            ) from None

        if resp.status_code >= 400:
            raise TimetableBridgeError(
                str(payload.get("detail") or payload.get("error") or "课表服务调用失败"),
                code=str(payload.get("error") or ""),
                status=resp.status_code,
            )
        return payload

    # ── 对外 ──

    async def ping(self) -> dict[str, Any]:
        """探测桥接可用性；同时用于演示前自检"""
        data = await self._request("GET", "ping/")
        logger.info(f"[Timetable] 桥接可用：{data}")
        return data

    @staticmethod
    def _resolve_username(username: Optional[str]) -> str:
        """解析课表系统用户名：显式入参 → **当前登录账户** → ``.env`` 默认值。

        为什么当前账户排在 .env 前面：一体化之后课表是智能体的子系统，
        「谁登录智能体就该看谁的课表」。若让 .env 的全局账号抢先，
        第二个学生登录后看到的会是第一个人的课表 —— 串号事故。

        三者都缺时**明确报错**，而不是把空串发给桥接 —— 后者只会换来一句
        「用户不存在：''」，排查成本高且看不出是配置问题。
        """
        try:
            from src.context import get_current_account

            current = (get_current_account() or "").strip()
        except Exception:  # noqa: BLE001 - 上下文模块不可用不该阻断解析
            current = ""
        resolved = (
            (username or "").strip()
            or current
            or (settings.timetable_username or "").strip()
        )
        if not resolved:
            raise TimetableBridgeError(
                "未指定课表系统用户名，且 .env 未配置 TIMETABLE_USERNAME",
                code="username_missing",
            )
        return resolved

    async def list_semesters(self, username: Optional[str] = None) -> dict[str, Any]:
        """该学生在课表系统里的学期清单"""
        return await self._request(
            "GET", "semesters/", params={"username": self._resolve_username(username)}
        )

    async def list_courses(
        self, username: Optional[str] = None, semester: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """该学生的课程（原始字段，含 time_slot 原文）"""
        params: dict[str, Any] = {"username": self._resolve_username(username)}
        if semester:
            params["semester"] = semester
        data = await self._request("GET", "courses/", params=params)
        return list(data.get("courses") or [])

    async def import_courses(
        self, username: Optional[str], semester: str, courses: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """批量导入课程到该学生课表（幂等）

        返回桥接原始响应；调用方必须读其中的 ``ok`` 与 ``errors``
        ——批次语义下 HTTP 一律 200。

        **周次奇偶在这里归一化**（``单``→``odd`` / ``双``→``even``），
        因为桥接只接受 ``all``/``odd``/``even`` 三态枚举。教务原文里的「单/双」是
        智能体侧的解析职责 —— 与「节次解析、学期校验只在智能体侧实现一次」同一条约定，
        桥接不重复实现该算法（2026-09-18 实测过一次未归一化导致的 3 条整批被拒）。

        **同时回填两个「解析结果」字段**（2026-09-18 新增）：

        - ``periods_csv``：``time_slot`` → 节次序号，如 ``"1,2,3,4"``
        - ``weeks_csv``：``week_text`` → 实际会上的周次，如 ``"1,3,5,...,15"``

        课表系统的周视图需要这两样才能**按周显隐**与**让跨档课程（1-4 节）正确落格**。
        把它们存成解析结果而不是让课表系统自己解析，是为了不让节次/周次解析算法
        在两个项目里各写一份 —— 那两个 bug（跨档课不显示、单双周看不出）都源于此。
        """
        normal = normalize_semester(semester)
        if not normal:
            raise TimetableBridgeError(
                f"学期格式不合法：{semester!r}（应为 YYYY-YYYY-N）", code="bad_semester"
            )
        normalized: list[dict[str, Any]] = []
        for item in courses:
            row = dict(item)

            # 周次奇偶归一化（桥接只收 all/odd/even）
            parity = parse_week_parity(row.get("week_parity") or row.get("week_text") or "")
            if "week_parity" in row or parity != "all":
                row["week_parity"] = parity

            # 解析结果回填：只在本侧算，桥接只存不解析
            if not row.get("periods_csv"):
                periods = parse_periods(row.get("time_slot"))
                if periods:
                    row["periods_csv"] = ",".join(str(p) for p in periods)

            if not row.get("weeks_csv"):
                weeks: list[int] = []
                raw_weeks = str(row.get("week_text") or "").strip()
                if raw_weeks:
                    weeks = parse_week_set(raw_weeks) or []
                if not weeks:
                    weeks = weeks_from_rule(
                        int(row.get("start_week") or 1),
                        int(row.get("end_week") or 16),
                        parity,
                    )
                if weeks:
                    row["weeks_csv"] = ",".join(str(w) for w in weeks)

            normalized.append(row)
        payload = {
            "username": self._resolve_username(username),
            "semester": normal,
            "courses": normalized,
        }
        data = await self._request("POST", "import/", json_body=payload)
        logger.info(
            f"[Timetable] 导入 {normal}：接收 {data.get('received')}，"
            f"新建课程 {data.get('created_courses')}，新建选课 {data.get('created_schedules')}，"
            f"已存在 {data.get('already_present')}，错误 {len(data.get('errors') or [])}"
        )
        return data

    # ── 统一登录（2026-09-18）──
    #
    # 分工：**凭据判定与票据签发都在课表侧**，本侧只调用与转交。
    # 这样密码校验用的是课表系统的 Django authenticate()（与它的 /login/ 页面同一套策略），
    # 签名算法也只有课表侧一份实现 —— 不会出现「两端各写一份 HMAC 然后漂移」。

    async def verify_credentials(self, username: str, password: str) -> dict[str, Any]:
        """校验学生凭据。

        返回 ``{"ok": bool, "reason": ..., "username": ..., "nickname": ..., "role": ...}``。
        凭据错误时**不抛异常**（课表侧刻意返回 200 + ok=false），由调用方读 ``ok``。
        """
        return await self._request(
            "POST", "verify/", json_body={"username": username, "password": password}
        )

    async def sso_login_url(self, username: str, next_url: str = "/schedule/") -> str:
        """换取一次性免密登录链接（过期或已用即失效）。"""
        data = await self._request(
            "POST", "sso-ticket/", json_body={"username": username, "next": next_url}
        )
        url = str(data.get("login_url") or "")
        if not data.get("ok") or not url:
            raise TimetableBridgeError(
                str(data.get("detail") or "课表系统未返回登录链接"),
                code=str(data.get("reason") or "sso_failed"),
            )
        return url

    # ── 便捷：一步取到可直接排程的栅格 ──

    async def fetch_grid(
        self,
        username: Optional[str] = None,
        semester: Optional[str] = None,
        weeks: int = 16,
    ) -> tuple[list[dict[str, Any]], TimeGrid]:
        """读课程并构建时间栅格（``fetch_view`` 的简化入口，只取两样）"""
        courses, grid, _ = await self.fetch_view(username, semester=semester, weeks=weeks)
        return courses, grid

    async def fetch_view(
        self,
        username: Optional[str] = None,
        semester: Optional[str] = None,
        weeks: int = 16,
    ) -> tuple[list[dict[str, Any]], TimeGrid, dict[str, Any]]:
        """读课程、构建时间栅格，并附带学期候选清单。

        ``semester`` 未指定时，按 :func:`rank_semesters` 的结果自动选择——
        **课程数优先，学期新旧次之**，而不是取"最新"。真实数据的学期取值不可靠
        （出现过只有 1 门课的 ``2026-2027-3``），按最新选会排出空课表。
        候选排名会打进日志，便于人工核对选得对不对。

        Returns:
            (全部课程, 栅格, {"chosen": 选中学期, "ranked": 候选清单,
             "current": 按日期推算的当前学期, "auto_selected": 是否自动选的})

        学期候选从**同一次取数**里算出（不再单独打一次桥接），
        避免为拿学期清单多一次往返，也避免两次取数之间的数据不一致。
        """
        courses = await self.list_courses(username)
        ranked = rank_semesters(courses)
        valid_ranked = [r for r in ranked if r["valid"]]
        auto = not (semester or "").strip()
        chosen = normalize_semester(semester) if semester else None

        if chosen is None:
            if not valid_ranked:
                raise TimetableBridgeError(
                    "该学生的课程里没有合法学期取值，无法确定排程学期",
                    code="no_valid_semester",
                )
            chosen = valid_ranked[0]["semester"]
            logger.info(
                "[Timetable] 学期候选（课程数优先）："
                + "，".join(f"{r['semester']}({r['course_count']}门)" for r in valid_ranked)
                + f" → 选中 {chosen}"
            )

        grid = TimeGrid.from_courses(courses, semester=chosen, weeks=weeks)
        logger.info(f"[Timetable] {username} @ {chosen}：{grid.summary()}")
        return courses, grid, {
            "chosen": chosen,
            "ranked": ranked,
            "current": current_semester(),
            "auto_selected": auto,
        }
