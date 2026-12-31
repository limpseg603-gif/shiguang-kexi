"""
超星学习通 Playwright 浏览器自动化连接器

功能：
- 会话管理（登录/保存/恢复）
- 数据读取（课程/学生/作业/讨论）
- 数据写入（上传内容/发布作业/发通知，需审批）
- 反检测（stealth 模式、随机延迟）

使用方式：
    connector = ChaoxingConnector()
    await connector.login()           # 首次登录（扫码或密码）
    courses = await connector.get_course_list()
"""

from __future__ import annotations
import asyncio
import json
import os
import random
import re
import sys
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    async_playwright,
)

from src.config import settings
from src.security import secret_store


class ConnectorError(Exception):
    """连接器真实抓取失败（T6a 起不再静默降级 mock，见任务书修订5）"""


# ═══════════════════════════════════════
# 已知课程注册表（来源：T0 存证 data/evidence/t0_courses.json）
# ═══════════════════════════════════════

KNOWN_COURSES: dict[str, dict[str, str]] = {
    "250809520": {"clazz_id": "139963209", "name": "算法设计与分析"},
    "219699959": {"clazz_id": "127707856", "name": "数据结构与算法"},
    "241409449": {"clazz_id": "139787073", "name": "统计分析基础"},
}

# 学生账号 personid（T0 存证课程 URL 中的 cpi 参数）
DEFAULT_CPI = "404735025"


# ═══════════════════════════════════════
# 解析纯函数（离线可测，tests/test_chaoxing_normalize.py）
# ═══════════════════════════════════════

def clean_text(s: str) -> str:
    """折叠空白（DOM textContent 常见换行/多空格）"""
    import re
    return re.sub(r"\s+", " ", (s or "")).strip()


def _clean_teacher(s: str) -> str:
    """清洗学习通课程列表里的教师名（P3-5b，2026-09-20）。

    页面里会带 HTML 实体（实测 ``"牛继承&nbsp;等"``），统一折叠为普通空格。
    刻意**只做清洗、不做真实性判断**：个别课程的教师位被课程方填成了开课机构
    （实测 ``"宁波大学科技学院"``），那是对方填写的内容而非解析错误，
    就地保留 —— 编造或丢弃都会让下游的对齐算法失去可追溯性。
    """
    import html as _html
    import re
    return re.sub(r"\s+", " ", _html.unescape(s or "")).strip()


def parse_progress(text: str) -> tuple[int, int]:
    """解析 '已完成任务点: 3/12' 或 '3/12' → (3, 12)；无匹配 → (0, 0)"""
    import re
    m = re.search(r"(\d+)\s*/\s*(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def normalize_chapter(raw: dict) -> dict:
    """章节原始结构 → 标准结构（名称/任务点进度/节列表）"""
    done, total = parse_progress(raw.get("progress_text", ""))
    return {
        "name": clean_text(raw.get("name", "")),
        "task_done": done,
        "task_total": total,
        "sections": [clean_text(s) for s in raw.get("sections", []) if clean_text(s)],
    }


def normalize_assignment(raw: dict) -> dict:
    """作业条目原始结构 → 标准结构（li.lookLi 字段，t6a_r4 存证）"""
    score_text = clean_text(raw.get("score_text", ""))
    score: float | None = None
    if score_text:
        import re
        m = re.search(r"([\d.]+)", score_text)
        if m:
            score = float(m.group(1))
    return {
        "title": clean_text(raw.get("title", "")),
        "url": raw.get("url", ""),
        "start_time": clean_text(raw.get("start_time", "")),
        "deadline": clean_text(raw.get("deadline", "")),
        "status": clean_text(raw.get("status", "")),
        "score": score,
        "score_text": score_text,
    }


def normalize_topic(raw: dict) -> dict:
    """讨论话题原始结构 → 标准结构"""
    return {
        "title": clean_text(raw.get("title", "")),
        "author": clean_text(raw.get("author", "")),
        "time": clean_text(raw.get("time", "")),
        "reply_count": raw.get("reply_count", 0),
        "url": raw.get("url", ""),
    }


def normalize_student(raw: dict) -> dict:
    """
    学生名单条目（tcm/course-manage「全部学生」表格行）→ 标准结构

    T6b 实测表头: 姓名 | 学号/工号 | 院系 | 专业 | 班级 | 加入时间 | 操作
    注意单元格顺序因页面版本可能为 [姓名, 学号, ...] 或 [学号, 姓名, ...]，
    按字段名匹配（th 表头驱动），name/id 均非空才算有效条目。
    """
    cells = [clean_text(c) for c in raw.get("cells", [])]
    if len(cells) < 2:
        return {}
    # 按表头名匹配（若提供 headers）
    headers = [clean_text(h) for h in raw.get("headers", [])]
    if headers and len(headers) == len(cells):
        m: dict[str, str] = {}
        for h, c in zip(headers, cells):
            if h in ("姓名", "学号/工号", "学号", "院系", "专业", "班级", "加入时间", "操作"):
                m[h] = c
        name = m.get("姓名", "")
        sid = m.get("学号/工号") or m.get("学号", "")
        if name and sid:
            return {
                "name": name,
                "student_id": sid,
                "dept": m.get("院系", ""),
                "major": m.get("专业", ""),
                "class_name": m.get("班级", ""),
                "joined": m.get("加入时间", ""),
            }
    # 无表头回退：按真实 DOM 常见顺序 [学号, 姓名, 工号, 院系, 专业, 班级, 加入时间]
    # （T6b 实测「全部学生」表格：首列学号，次列姓名，第三列工号/学号）
    def looks_like_id(s: str) -> bool:
        return s.isdigit() and len(s) >= 5

    cells = [c for c in cells if c != "移除"]
    if looks_like_id(cells[0]) and len(cells) >= 2 and not looks_like_id(cells[1]):
        sid, name = cells[0], cells[1]
        dept = cells[3] if len(cells) > 3 else ""
        major = cells[4] if len(cells) > 4 else ""
        cls = cells[5] if len(cells) > 5 else ""
        joined = cells[6] if len(cells) > 6 else ""
    elif not looks_like_id(cells[0]) and looks_like_id(cells[1]):
        name, sid = cells[0], cells[1]
        dept = cells[2] if len(cells) > 2 else ""
        major = cells[3] if len(cells) > 3 else ""
        cls = cells[4] if len(cells) > 4 else ""
        joined = cells[5] if len(cells) > 5 else ""
    else:
        return {}
    return {
        "name": name,
        "student_id": sid,
        "dept": dept,
        "major": major,
        "class_name": cls,
        "joined": joined,
    }


def normalize_course_stats(raw: dict) -> dict:
    """
    班级统计（stat2-vue/stat iframe）→ 标准结构

    T6b 实测文本行:
      "班级数4个" / "选课学生数127人" / "课程活动数9,268次" / "课程访问量(pv值)…40,993次"
    """
    text = clean_text(raw.get("text", ""))
    import re
    # 提取 (指标中文名, 数值)
    m = re.search(r"(班级数|选课学生数|课程活动数|课程访问量|作业数|平均分|提交率|及格率)\D*([\d,]+)", text)
    key = m.group(1) if m else ""
    val = int(m.group(2).replace(",", "")) if m else 0
    if not key:
        return {}
    return {"key": key, "value": val, "raw": text[:120]}


# ═══════════════════════════════════════
# 协议控件勾选（白名单 + 黑名单）
# ═══════════════════════════════════════
#
# 2026-09-18 实测登录页（passport2.chaoxing.com/login）后重新定义：
#
#   实测事实
#   ---------
#   * ``input[type=checkbox]`` —— **0 个**；class 含 ``checkbox`` —— **0 个**
#   * 协议是 ``<p id="passportAgreement" class="Agreement">`` —— **纯提示段落**，
#     只含文字与两个外链，无勾选状态、无点击交互（JS 里只对它 hide / 改文案）
#   * 页面唯一的勾选框是 ``class="check-input"``，那是**「下次自动登录」**
#     （提示"勾选后登录状态保持 7 天"）
#
#   旧实现的问题
#   ------------
#   旧逻辑是「勾上所有未禁用的 checkbox，找不到就模糊匹配
#   ``[class*=agree|protocol|checkbox]``」。因为 CSS 属性选择器对 class 大小写敏感，
#   ``[class*="agree"]`` 匹配不上 ``.Agreement``，它在本页**实际什么都没点中**——
#   9-16 的登录成功靠的是同批另两处修正（精确点击「登录」按钮、成功判据收紧）。
#   更糟的是它随时可能命中 ``check-input``，**替学生勾上「保持登录 7 天」**，
#   与项目「凭据最小化」的立场相悖。
#
#   现在的规则
#   ----------
#   1. **白名单**：只处理真正的勾选控件（``input[type=checkbox]`` / ``[role=checkbox]``）。
#      不再点击任何"看起来像"的普通元素 —— 点击未知元素没有收益，只有风险。
#   2. **文本校验**：控件自身或 label/父节点的文本必须含「同意 / 协议」才允许点击。
#   3. **黑名单**：``check-input`` / ``.auto-lg-next``（下次自动登录）永不点击。
#   4. **点击后回读状态**：部分实现点击 label 会取消已勾选状态，故读回 ``checked``
#      确认生效；未生效则不计入命中。
#   5. 未命中任何控件时**不点任何东西**并记日志 —— 本页就属于这种情况。

#: 允许点击的控件（真正的勾选控件）
_AGREEMENT_ALLOW = "input[type=checkbox], [role=checkbox]"

#: 永不点击的控件（"下次自动登录"等会话保持类控件，属凭据最小化红线）
_AGREEMENT_DENY = ("[class*='check-input']", ".auto-lg-next", "[class*='auto-lg']")

#: 文本校验关键词：控件周边文本须命中其一
_AGREEMENT_KEYWORDS = ("同意", "协议")

#: 勾选协议控件；返回被点中的控件描述列表（空列表 = 页面没有可勾选的协议控件）
_AGREEMENT_JS = """(spec) => {
  const {allow, deny, keywords} = spec;
  const visible = el => !!(el && (el.offsetParent || el.offsetWidth));
  const denied = el => deny.some(d => { try { return el.matches(d) || el.closest(d); } catch (e) { return false; } });
  const nearText = el => {
    const label = el.closest('label');
    const parent = el.parentElement;
    return [
      label ? label.innerText : '',
      parent ? parent.innerText : '',
      el.getAttribute('aria-label') || '',
    ].join(' ');
  };
  const hits = [];
  for (const el of document.querySelectorAll(allow)) {
    if (!visible(el)) continue;
    if (denied(el)) continue;                       // 黑名单优先
    const text = nearText(el);
    if (!keywords.some(k => text.includes(k))) continue;   // 文本校验不通过则不点
    const already = el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
    if (!already) {
      el.click();
      const now = el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
      if (!now) continue;                           // 点了没生效 → 不算命中
    }
    hits.push((el.id || el.getAttribute('name') || el.className || el.tagName).toString().slice(0, 60));
  }
  return hits;
}"""


class ChaoxingConnector:
    """
    超星学习通 Playwright 连接器（学生单一身份）

    2026-09-14 学生端收口：原 T6c 双角色（student/teacher）架构已拆除 ——
    教师身份、教师账号凭证、教师会话文件与教师视角导航全部删除，
    连接器只保留「以学生自己的身份读取自己数据」这一条路径。
    凭证 CHAOXING_USERNAME/PASSWORD，会话文件
    data/chaoxing_session/state_student.json（旧 state.json 自动迁移）。
    """

    ROLE_STUDENT = "student"

    #: 凭据目录。取 ``secret_store`` 的同一来源（settings 派生、绝对路径），
    #: 不再用 ``Path("./data/...")`` —— 后者依赖启动时的 cwd，一旦有人从别的
    #: 目录起服务，读到的就是另一个（或空的）目录，且会与密钥目录错位。
    SESSION_DIR = secret_store.session_dir()
    LOGIN_URL = "https://passport2.chaoxing.com/login"
    BASE_URL = "https://i.chaoxing.com"
    COURSE_URL = "https://mooc1.chaoxing.com/visit/courselist"
    #: T6a 遗留的学生会话文件。实际迁移逻辑在 ``secret_store.migrate_directory``，
    #: 这里直接引用其常量，避免「同一个文件名两处各写一遍」而漂移。
    LEGACY_SESSION_FILE = secret_store.RETIRED_FILES[0]
    #: 旧学生账号（T6c 前默认角色凭证来源；检测到 student 配置缺失时回退）
    _OLD_DEFAULT_USERNAME: Optional[str] = None

    def __init__(self, account: Optional[str] = None) -> None:
        # role 属性保留（只读、恒为 student）：日志与既有调用方仍会读它，
        # 但已不存在第二身份，故不再接收参数。
        self.role = self.ROLE_STUDENT
        #: 2026-10-14 P3：本连接器服务哪个**智能体账户**。
        #: 给了 → 用该账户自己的学习通凭据与会话文件（一个进程可服务多个学生）；
        #: 没给 → 走 ``.env`` 的全局账号（**仅供脚本 / CLI**，见 credentials 的说明）。
        self.account = (account or "").strip() or None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._logged_in = False
        #: 本实例**已载入**的会话凭据文件指纹 ``(st_mtime_ns, st_size)``。
        #: 用于 ``session_stale()`` 判断「磁盘上的会话已被换掉」——
        #: 长驻进程按账户缓存连接器，若只载入一次 cookie，用户重新登录后
        #: 进程会一直拿着旧 cookie 报「会话过期」，非重启不可（2026-10-26 实测）。
        self._loaded_stamp: Optional[tuple[int, int]] = None
        self.SESSION_DIR.mkdir(parents=True, exist_ok=True)

    # ───────────────────────────────────────
    # 学生凭证与会话文件
    # ───────────────────────────────────────

    @property
    def credentials(self) -> tuple[str, str]:
        """返回本连接器应使用的 (username, password)。

        两条路径，**互不回落**：

        * ``account`` 已绑定学习通 → 用该账户自己的凭据（密文存储，P3）；
        * ``account`` 给了但**没绑** → 直接报错，让人去绑。
          **绝不回落到 .env 的全局账号** —— 那等于"用别人的身份抓别人的数据"；
        * 未给 ``account``（脚本 / CLI / 旧调用方）→ 用 ``.env`` 全局账号，
          并在日志里说明"这是全局账号路径"，避免它被误当成按账户取用。
        """
        if self.account:
            from src.auth import platform_credentials as pc  # noqa: PLC0415

            got = pc.load(self.account)
            if got is None:
                raise ConnectorError(
                    f"账户 {self.account!r} 尚未绑定学习通账号。"
                    "请先绑定后再使用需要学习通的功能。"
                )
            return got

        logger.debug("超星连接器未指定账户 → 使用 .env 全局账号（脚本/CLI 路径）")
        u = settings.chaoxing_username
        p = settings.chaoxing_password
        if (not u or not p) and self._OLD_DEFAULT_USERNAME is not None:
            return (self._OLD_DEFAULT_USERNAME, "")
        if not u or not p:
            raise ConnectorError(
                "学生账号未配置：请在 .env 设置 CHAOXING_USERNAME/PASSWORD，"
                "或为账户绑定学习通（推荐）"
            )
        return u, p

    @property
    def session_file(self) -> Path:
        """会话的**逻辑基名**。

        * 按账户：``state_<account>.json`` —— 不同账户的登录态**物理隔离**，
          否则 A 登录后 B 直接复用 A 的 cookie，等于没做隔离。
        * 全局（未指定账户）：``state_student.json``，与历史行为一致。

        2026-09-20 P3-3 起，磁盘上真正的凭据文件是加密的
        ``<基名>.enc``（见 ``session_credential``）。加解密与路径推导统一由
        ``src/security/secret_store.py`` 负责。
        """
        name = f"state_{self.account}.json" if self.account else "state_student.json"
        return self.SESSION_DIR / name

    @property
    def session_credential(self) -> Path:
        """加密会话凭据（``state_student.json.enc``）。"""
        return secret_store.credential_path(self.session_file)

    def _session_file_exists(self) -> bool:
        """凭据是否存在（密文或尚未迁移的明文都算）。"""
        return secret_store.credential_exists(self.session_file)

    def _load_storage_state(self) -> Optional[dict]:
        """解密读出会话状态，供 Playwright 以 dict 形式恢复。

        **刻意不落明文临时文件**：``storage_state`` 参数既接受路径也接受 dict，
        所以解密结果直接进内存 —— 磁盘上任何时刻都不存在明文 cookie。

        顺带做明文迁移：读到明文就立刻加密升级（删明文）。迁移失败只 warning，
        不影响本次使用（可用性优先，且明文问题仍然可见）。
        """
        if not self._session_file_exists():
            return None
        try:
            # 注意解包顺序：read_credential 返回 (对象, 是否明文, 实际文件)
            state, was_plain, used = secret_store.read_credential(
                self.session_file, directory=self.SESSION_DIR
            )
        except secret_store.SecretStoreError as exc:
            # 文件在却解不开（密钥丢失/被篡改）必须**抛**，不能当作「没有会话」——
            # 否则会被当成首次使用，静默新建一个空会话跑下去，把故障伪装成正常。
            raise ConnectorError(f"会话凭据无法解密：{exc}") from exc

        if was_plain:
            self._upgrade_plaintext_session(used, state)
        # 记下「这一版」：之后磁盘再变，就是别人（用户重新登录）换了会话
        self._loaded_stamp = self.state_stamp()
        return state

    def state_stamp(self) -> Optional[tuple[int, int]]:
        """磁盘上会话凭据**当前**的指纹（密文优先，未迁移的明文兜底）。

        取不到（文件不存在/不可读）→ ``None``。用它而不是文件内容哈希：
        这里只需要「是否被换过」，而 cookie 常在同一秒内被重写，
        ``st_mtime_ns`` 已足够，且不必解密。
        """
        for path in (self.session_credential, self.session_file):
            try:
                stat = path.stat()
            except OSError:
                continue
            return (stat.st_mtime_ns, stat.st_size)
        return None

    def session_stale(self) -> bool:
        """内存里的登录态是否**落后于**磁盘（用户已重新登录，进程还没跟上）。

        两种情况算落后：
          * 载入时有一版，现在指纹变了 —— 会话被重新登录覆盖；
          * 载入时还没有会话，现在出现了 —— 用户在我们启动之后才登录。

        刻意**不**在这里做任何 IO 解密或重登：只回答「要不要重建」，
        由 :class:`src.agents.platform_agent.PlatformAgent` 决定淘汰与重建。
        """
        current = self.state_stamp()
        if self._loaded_stamp is None:
            # 还没起浏览器（从未载入）→ 谈不上落后；但若此期间会话出现了，
            # 说明那次载入发生在登录前，必须重建才能用上新 cookie。
            return current is not None and self._context is not None
        return self._loaded_stamp != current

    def _upgrade_plaintext_session(self, plain_path: Path, state: dict) -> None:
        """把明文会话升级为密文（往返校验通过后才删明文）。"""
        try:
            secret_store.write_json(
                self.session_credential, state, directory=self.SESSION_DIR
            )
            back, _ = secret_store.read_json(self.session_credential, directory=self.SESSION_DIR)
            if back != state:
                self.session_credential.unlink(missing_ok=True)
                raise secret_store.SecretStoreError("往返校验不一致，已保留明文")
            plain_path.unlink()
            logger.info(
                f"🔐 超星[{self.role}]明文会话已加密升级 → {self.session_credential.name}"
            )
        except Exception as exc:  # noqa: BLE001 - 不阻断本次使用，但如实留痕
            logger.warning(f"会话加密升级失败（明文保持原样，本次仍可正常使用）：{exc}")

    # ═══════════════════════════════════════
    # 生命周期
    # ═══════════════════════════════════════

    async def start(self):
        """启动浏览器（尝试恢复会话）

        2026-09-20 P3-3：会话改为**解密成 dict 后喂给 Playwright**，不再把文件路径
        交给它。原因有二 ——
          1. 磁盘上的凭据是密文，Playwright 读不懂；
          2. 更重要的：这样就不需要「先解密到临时明文文件再指过去」，
             明文 cookie 从不在磁盘落地。
        """
        self._playwright = await async_playwright().start()

        # 迁移顺带在这里做：只要有人真的要用凭据，明文就不会留在盘上
        self._migrate_legacy_credentials()
        storage_state = self._load_storage_state()

        # ── 无头开关（2026-10-15）────────────────────────────────────
        # 原先把 headless 写死成 False：本地 Windows 有图形界面没问题，
        # 但公网部署是 Linux 容器**没有 X server**，Chromium 一起就报
        # "launched a headed browser without having a XServer running"，
        # 学习通抓取在公网上整条不可用（涵尊最初报的截图就是这个）。
        # 规则：Windows 默认有头（本地调试看得到），非 Windows 默认无头；
        # 都可被 CHAOXING_HEADLESS 环境变量覆盖（1/true/yes=无头，0/false/no=有头）。
        _headless_env = os.environ.get("CHAOXING_HEADLESS", "").strip().lower()
        headless = (
            _headless_env in ("1", "true", "yes", "on") if _headless_env
            else sys.platform != "win32"
        )
        launch_args = ["--disable-blink-features=AutomationControlled"]
        # 容器里 Chromium 常以 root 跑，不带 --no-sandbox 会直接拒绝启动
        if sys.platform != "win32":
            launch_args.append("--no-sandbox")

        self._browser = await self._playwright.chromium.launch(
            headless=headless,
            args=launch_args,
        )

        context_kwargs = {
            "viewport": {"width": 1280, "height": 800},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        }

        if storage_state is not None:
            # 恢复已保存的会话（storage_state dict 含 cookies/localStorage）
            self._context = await self._browser.new_context(
                storage_state=storage_state, **context_kwargs
            )
            cookies = len(storage_state.get("cookies") or [])
            logger.info(
                f"🔄 超星[{self.role}]会话已从 {self.session_credential.name} 解密恢复"
                f"（{cookies} 条 cookie）"
            )
        else:
            self._context = await self._browser.new_context(**context_kwargs)
            logger.info(f"🆕 新超星[{self.role}]会话已创建")

        self._page = await self._context.new_page()

    def _migrate_legacy_credentials(self) -> None:
        """把目录里的明文凭据升级为密文（幂等；出错不阻断启动）。"""
        try:
            report = secret_store.migrate_directory(self.SESSION_DIR)
        except Exception as exc:  # noqa: BLE001 - 迁移失败不该阻止用会话
            logger.warning(f"凭据迁移检查失败（不影响本次使用）：{exc}")
            return
        for item in report["migrated"] + report["adopted"]:
            logger.info(f"🔐 凭据加密升级：{item}")
        for item in report["archived"]:
            logger.info(f"📦 历史凭据已加密归档：{item}")
        for item in report["errors"]:
            logger.warning(f"凭据迁移未完成：{item}")

    async def close(self):
        """关闭浏览器"""
        if self._context:
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        logger.info("👋 超星连接器已关闭")

    # ═══════════════════════════════════════
    # 登录管理
    # ═══════════════════════════════════════

    async def login(self, method: str = "password") -> bool:
        """
        登录超星学习通

        Args:
            method: "password" 或 "qrcode"

        Returns:
            是否登录成功
        """
        if self._logged_in:
            return True

        await self._page.goto(self.LOGIN_URL)
        await self._random_delay(1, 2)

        if method == "password":
            success = await self._login_by_password()
        else:
            success = await self._login_by_qrcode()

        if success:
            self._logged_in = True
            # T6b 修复：登录后先导航到 i.chaoxing.com 落地页，确保主域
            # (.chaoxing.com / mooc1-1) 认证 cookie 均已种下，再保存完整会话。
            # 否则会话只有 passport2 域 cookie，恢复后会被重定向回登录页。
            try:
                await self._page.goto(
                    "https://i.chaoxing.com/base?ws=1",
                    wait_until="domcontentloaded", timeout=20000,
                )
                await self._random_delay(1, 2)
            except Exception:
                logger.warning("登录落地页导航失败，仍尝试保存会话")
            await self._save_session()
            logger.info(f"✅ 超星[{self.role}]登录成功，完整会话已保存")
        else:
            logger.error(f"❌ 超星[{self.role}]登录失败")

        return success

    async def _login_by_password(self) -> bool:
        """密码登录（学生身份）

        2026-09-16（P3）修正三处，原因是实测发现"选择器都命中、无验证码、却仍停在
        登录页"——问题不在填写，而在**提交前的必要条件与点击目标**：

        1. **精确点击提交按钮**：页面上含「登录」字样的按钮有多个
           （验证码登录 / 使用学习通APP扫码登录 / 登录），原来的
           ``button:has-text("登录")`` 会命中第一个，可能点到别的入口。
           改为按 ``innerText.trim() === "登录"`` 精确匹配。
        2. **成功判据收紧**：原来只要 url 含 ``chaoxing.com`` 即算成功，
           而登录页本身就在该域下 —— 登录失败会被误判为成功。
        3. **协议控件处理收紧**（2026-09-18 复核后重写）：当时以为"未勾选协议导致
           表单静默不提交"，实测该页**根本没有协议勾选框**（协议是纯提示段落），
           旧逻辑实际什么都没点中。现改为白名单 + 文本校验 + 黑名单，详见文件头
           ``_AGREEMENT_*`` 的说明 —— 顺带排除了误勾「下次自动登录」的越权风险。

        失败时会把页面上的提示文本一并记入日志，便于区分"凭证错误"与"风控拦截"。
        """
        try:
            username, password = self.credentials

            await self._page.fill('input[placeholder*="手机号"]', username)
            await self._random_delay(0.5, 1)

            await self._page.fill('input[placeholder*="密码"]', password)
            await self._random_delay(0.5, 1)

            # ① 勾选用户协议 —— 白名单 + 文本校验 + 黑名单（见文件头 _AGREEMENT_* 说明）
            #
            # 本页实测**没有**可勾选的协议控件（协议是纯提示段落），因此这里通常命中 0 个、
            # 什么也不点。保留该步骤是为了兼容未来真出现勾选框的版本，且届时也会
            # 严格限定在"真勾选控件 + 文本含同意/协议"的范围内。
            try:
                hits = await self._page.evaluate(_AGREEMENT_JS, {
                    "allow": _AGREEMENT_ALLOW,
                    "deny": list(_AGREEMENT_DENY),
                    "keywords": list(_AGREEMENT_KEYWORDS),
                })
                if hits:
                    logger.info(f"🔐 登录前勾选协议控件：{hits}")
                else:
                    logger.debug("登录页没有可勾选的协议控件（实测属预期），不点击任何元素")
            except Exception as e:
                logger.debug(f"协议控件处理跳过：{e}")

            # ② 精确点击「登录」提交按钮
            clicked = await self._page.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('button, input[type=submit], a'));
                const hit = btns.find(b => (b.innerText || b.value || '').trim() === '登录');
                if (hit) { hit.click(); return true; }
                return false;
            }""")
            if not clicked:
                logger.error("未找到文案恰好为「登录」的提交按钮")
                return False

            await self._page.wait_for_load_state("networkidle", timeout=15000)
            await asyncio.sleep(2)

            # ③ 成功判据
            url = self._page.url
            if "passport" in url or "/login" in url:
                toast = ""
                try:
                    toast = await self._page.evaluate(
                        "() => (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 200)")
                except Exception:
                    pass
                logger.error(f"密码登录未通过：仍停留在登录页 {url[:70]}"
                             f"{'｜页面提示：' + toast if toast else ''}")
                return False
            ok = "i.chaoxing.com" in url or "i.mooc.chaoxing.com" in url
            if not ok:
                logger.warning(f"密码登录后落在非预期页面：{url[:80]}")
            return ok

        except Exception as e:
            logger.error(f"密码登录失败: {e}")
            return False

    async def _login_by_qrcode(self) -> bool:
        """二维码登录（需要人工扫码）"""
        logger.info("📱 请扫描二维码登录超星...")

        try:
            # 切换到二维码登录
            qrcode_tab = self._page.locator('text=扫码登录')
            if await qrcode_tab.count() > 0:
                await qrcode_tab.click()
                await self._random_delay(1, 2)

            # 等待登录成功（最多等待 120 秒）
            for _ in range(120):
                await asyncio.sleep(1)
                if "i.chaoxing.com" in self._page.url:
                    return True

            return False
        except Exception as e:
            logger.error(f"二维码登录失败: {e}")
            return False

    async def _save_session(self):
        """保存会话状态（**加密**写盘）。

        2026-09-20 P3-3：改经 ``secret_store`` 加密写 ``state_student.json.enc``。
        ``storage_state()`` 拿到的 dict 只在内存停留，直接交给加密层 ——
        磁盘上不再出现明文 cookie。若明文时代的 ``state_student.json`` 还在，
        保存成功后一并删除（它已无任何存在理由）。
        """
        if not self._context:
            return
        state = await self._context.storage_state()
        secret_store.write_json(
            self.session_credential, state, directory=self.SESSION_DIR
        )
        cookies = len(state.get("cookies") or [])
        logger.info(
            f"💾 超星[{self.role}]会话已加密保存 → {self.session_credential.name}"
            f"（{cookies} 条 cookie）"
        )

        legacy_plain = self.session_file
        if legacy_plain.exists():
            legacy_plain.unlink()
            logger.info(f"🧹 已删除明文会话文件 {legacy_plain.name}")

        # 这版会话是**本实例自己写的**，内存态即最新态 —— 同步指纹，
        # 否则下一次取连接器会把自己刚写的文件误判成「用户重新登录」而重建。
        self._loaded_stamp = self.state_stamp()

    # ═══════════════════════════════════════
    # 数据读取（自动执行，无需审批）
    # ═══════════════════════════════════════

    async def get_course_list(self) -> list[dict]:
        """
        获取课程列表（学生视角）

        链路：新个人空间 ``i.chaoxing.com/base`` → 课程列表 iframe。

        ⚠️ 2026-09-16（P3）修正两处静默降级 —— 这两处曾让"抓取失败"看起来像
        "学生没有课"，与本项目「生产路径禁止静默降级」的既有约定（见
        ``_mock_chapters``）相矛盾：

        1. 找不到课程列表 iframe / iframe 被重定向回登录页 → **抛 ConnectorError**，
           不再返回空列表。只有 frame 确实存在且其中确实没有课时才返回 ``[]``。
        2. **删除 except 分支里返回硬编码假课程（``mock_001``）的兜底** ——
           假课程一旦流入下游，可能被当成真实课程写进课表。

        诊断入口：失败时消息里会带上缺失的 cookie 域；进一步可用
        ``scripts/probe_chaoxing_course_list.py`` 复核页面结构与选择器。

        Returns:
            [{"id", "clazz_id", "name", "teacher", "url"}, ...]
        """
        await self._ensure_logged_in()

        # 课程列表位于新个人空间（i.chaoxing.com/base）的
        # visit/interaction iframe 内（t6a_r7 实测；旧 space/index 已被取代）
        await self._page.goto("https://i.chaoxing.com/base?ws=1")
        await self._random_delay(2, 3)

        try:
            await self._page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            # 新版个人空间有长轮询，networkidle 可能一直不满足；不作为失败
            logger.debug("课程列表页 networkidle 未达成，按现有 DOM 继续")

        target_frame = None
        login_frame = None
        for frame in self._page.frames:
            if "visit/interaction" in frame.url:
                target_frame = frame
                break
            if "passport" in frame.url or "/login" in frame.url:
                login_frame = frame

        if not target_frame:
            missing = self._missing_course_cookie_domains()
            hint = (
                f"；会话缺少课程页所需 cookie 域：{missing}（需重新登录补全）"
                if missing
                else "；cookie 域齐全，疑为页面结构变更"
                     "（用 scripts/probe_chaoxing_course_list.py 复核选择器）"
            )
            if login_frame is not None:
                raise ConnectorError(
                    f"课程列表 iframe 被重定向回登录页（{login_frame.url[:70]}…）{hint}"
                )
            raise ConnectorError(
                f"未找到课程列表 iframe（visit/interaction）{hint}"
            )

        try:
            courses = await target_frame.evaluate("""
                () => Array.from(document.querySelectorAll('li.course')).map(li => {
                    // 教师名（P3-5b 补）：课程列表 iframe 的内容正是
                    // mooc-ans/visit/courselistdata 的响应片段，其 course-info 里
                    // 有两个 class 都含 "line2" 的 <p>：
                    //     <p class="margint10 line2">课程简介 / 开课时间</p>
                    //     <p class="line2">授课教师</p>
                    // 必须按 margint10 排除前者 —— 否则会取到简介或时间串。
                    // 实测（2026-09-20）29 门课教师名覆盖 29/29。
                    const info = li.querySelector('.course-info');
                    let teacher = '';
                    if (info) {
                        for (const p of info.querySelectorAll('p[class*="line2"]')) {
                            if (p.classList.contains('margint10')) continue;
                            const v = (p.getAttribute('title') || p.textContent || '').trim();
                            if (v && !v.startsWith('开课时间')) { teacher = v; break; }
                        }
                    }
                    return {
                        id: li.getAttribute('courseid') || li.getAttribute('courseId') || '',
                        clazz_id: li.getAttribute('clazzid') || li.getAttribute('clazzId') || '',
                        name: li.querySelector('.course-name, .courseName, [class*="name"]')?.textContent?.trim()
                              || li.querySelector('[title]')?.getAttribute('title') || '',
                        teacher: teacher,
                        url: li.querySelector('a')?.href || '',
                    };
                }).filter(c => c.name && c.id)
            """)
        except Exception as e:
            raise ConnectorError(f"课程列表 iframe 求值失败：{type(e).__name__}: {e}") from e

        # 教师字段清洗：页面可能带 HTML 实体（如 "牛继承&nbsp;等"）；
        # 个别课程方会把开课机构填在教师位（如 "宁波大学科技学院"），
        # 这类值不是人名但仍是课程方填写的原始信息，保留不臆测、不编造。
        for c in courses:
            c["teacher"] = _clean_teacher(c.get("teacher") or "")

        named = sum(1 for c in courses if c["teacher"])
        logger.info(f"📚 获取到 {len(courses)} 门课程（含教师名 {named} 门）")
        return courses

    @staticmethod
    def _cookie_covers(cookie_domain: str, host: str) -> bool:
        """这条 cookie 会不会被发送到 ``host``（按 RFC 6265 的域匹配规则）。

        关键点：``.chaoxing.com`` 会发给**所有**子域，包括课程页所在的
        ``mooc2-ans.chaoxing.com``。原判定要求「同名域」，于是把一份完全可用的
        会话误报成「缺少 mooc2-ans 域，需重新登录补全」—— 用户照做也没用，
        因为缺的从来不是那个域（2026-10-26 实测：29 条 cookie 里只有
        ``.chaoxing.com`` 一条主干域，课程照抓不误）。
        """
        domain = (cookie_domain or "").lstrip(".").strip().lower()
        target = (host or "").strip().lower()
        if not domain or not target:
            return False
        return target == domain or target.endswith("." + domain)

    def _missing_course_cookie_domains(self) -> list[str]:
        """列出课程页所需但当前会话缺失的 cookie 域（用于失败时给出可执行提示）

        背景（2026-09-16 P3 实测）：``is_session_valid()`` 只访问
        ``i.chaoxing.com/base``，靠域级 ``.chaoxing.com`` cookie 即可通过；但课程页
        走 ``mooc2-ans.chaoxing.com``。学生会话曾出现「主站能进、课程页进不去」的
        半有效状态 —— 该状态下只会看到"0 门课程"，根因却被藏住。

        匹配用 :meth:`_cookie_covers`（父域覆盖子域），不是「域名字面相等」。
        """
        required = ("i.chaoxing.com", "mooc2-ans.chaoxing.com")
        try:
            state, _was_plain, _used = secret_store.read_credential(
                self.session_file, directory=self.SESSION_DIR
            )
            domains = {c.get("domain", "") for c in state.get("cookies", [])}
        except Exception:
            return list(required)
        return [
            d for d in required
            if not any(self._cookie_covers(dm, d) for dm in domains)
        ]

    # ═══════════════════════════════════════
    # 会话与导航辅助（T6a）
    # ═══════════════════════════════════════

    async def is_session_valid(self) -> bool:
        """
        检测已恢复的会话是否**真的**可用。

        2026-09-16（P3）修正假阳性：原实现只访问 ``i.chaoxing.com/base``，靠域级
        ``.chaoxing.com`` cookie 就能通过，于是把「主站能进、课程页进不去」的
        半有效会话判为有效 —— 表现为课程列表抓取静默返回 0 门课，根因被藏住。

        现在两项都满足才算有效：
          1. 主站未被踢回登录页；
          2. 页面内没有指向 passport/login 的 frame（课程 iframe 被重定向 = 半有效）。
        任一不满足即返回 False，由 ``_ensure_logged_in`` 触发重登。
        """
        if not self._page:
            return False
        try:
            await self._page.goto(
                "https://i.chaoxing.com/base?ws=1",
                wait_until="domcontentloaded", timeout=25000,
            )
            await asyncio.sleep(3)

            url = self._page.url
            if "passport" in url or "login" in url:
                logger.warning(f"🔐 会话有效性: ❌ 主站被踢回登录页 {url[:70]}")
                return False

            # 课程页 iframe 指向登录页 → 会话对课程域无效（半有效状态）
            bad_frames = [
                f.url for f in self._page.frames
                if "passport" in f.url or "/login" in f.url
            ]
            if bad_frames:
                missing = self._missing_course_cookie_domains()
                logger.warning(
                    f"🔐 会话有效性: ❌ 半有效（课程页被重定向回登录页）"
                    f"{'，缺少 cookie 域：' + str(missing) if missing else ''}"
                )
                return False

            logger.info("🔐 会话有效性: ✅ 有效（免登录，且课程页可达）")
            return True
        except Exception as e:
            logger.warning(f"🔐 会话有效性检查异常: {e}")
            return False

    def _resolve_course(
        self,
        course_id: str,
        clazz_id: Optional[str] = None,
        cpi: Optional[str] = None,
    ) -> tuple[str, str, str]:
        """解析课程三要素；clazz_id 缺省时查 KNOWN_COURSES 注册表"""
        if not clazz_id:
            known = KNOWN_COURSES.get(course_id)
            if not known:
                raise ConnectorError(
                    f"课程 {course_id} 缺少 clazz_id 且不在已知课程注册表中"
                )
            clazz_id = known["clazz_id"]
        return course_id, clazz_id, (cpi or DEFAULT_CPI)

    async def _enter_course_hub(self, course_id: str, clazz_id: str, cpi: str) -> str:
        """
        经 stucoursemiddle 进入课程页（自动携带 enc 令牌重定向）

        t6a_r7 实测（2026-07-26）：新课程列表（i.chaoxing.com/base →
        visit/interaction iframe）中课程链接带 vc=1&ismooc2=1&v=2 参数，
        携带后 stucoursemiddle 直接落定新界面（mooc2-ans/mycourse/stu），
        无需再经旧界面「目录」Tab 跳转（该 Tab 现已从旧界面移除）。

        Returns:
            "new"（mooc2-ans 新界面）或 "old"（旧版 studentcourse）
        """
        url = (
            f"https://mooc1-1.chaoxing.com/mooc-ans/visit/stucoursemiddle"
            f"?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}"
            f"&vc=1&ismooc2=1&v=2"
        )
        await self._page.goto(url, wait_until="domcontentloaded", timeout=25000)
        for _ in range(20):
            await asyncio.sleep(1)
            current = self._page.url
            # 注意：必须带 "?" 精确匹配——旧版 studentcourse 含子串 mycourse/stu
            if "mycourse/stu?" in current or "mooc2-ans.chaoxing.com" in current:
                logger.info(f"🧭 进入课程枢纽页（新界面）: {current[:80]}")
                return "new"
            if "mycourse/studentcourse" in current:
                logger.info(f"🧭 进入课程首页（旧界面）: {current[:80]}")
                return "old"
        raise ConnectorError(f"课程枢纽页进入失败（20s 未落定）: {url}")

    async def _enter_hub_new_ui(self, course_id: str, clazz_id: str, cpi: str) -> None:
        """
        确保处于 mooc2-ans 新界面枢纽页

        t6a_r7 起：_enter_course_hub 携带 ismooc2=1 直达新界面；
        旧界面「目录」Tab 已被超星移除（实测两门课均 count=0），
        若仍落旧界面视为异常，显式报错而非静默重试。
        """
        ui = await self._enter_course_hub(course_id, clazz_id, cpi)
        if ui == "new":
            return
        raise ConnectorError(
            f"携带 ismooc2=1 仍落旧界面（课程 {course_id}）: {self._page.url[:100]}"
        )

    async def _wait_frame(
        self, url_keyword: str, timeout_s: int = 12
    ) -> "Page | Any":
        """轮询等待包含关键字的子 frame 出现（章节/作业 iframe 均为异步加载）"""
        for _ in range(timeout_s):
            for frame in self._page.frames:
                if url_keyword in frame.url and frame != self._page.main_frame:
                    return frame
            await asyncio.sleep(1)
        raise ConnectorError(f"iframe 未找到（{timeout_s}s 内无 URL 含 {url_keyword}）")

    # ═══════════════════════════════════════
    # 数据读取（T6a 真实化：章节树/讨论区/个人作业）
    # ═══════════════════════════════════════

    async def get_chapter_tree(
        self,
        course_id: str,
        clazz_id: Optional[str] = None,
        cpi: Optional[str] = None,
    ) -> list[dict]:
        """
        获取课程章节结构（T6a 真实 DOM 抓取）

        链路（t6a_r7 实测）：ismooc2=1 直达新界面枢纽页 → 点击「章节」侧边栏
        → 章节 iframe（frame URL 含 studentcourse）→
        div.chapter_unit（章）> .catalog_name span[title]（章名）+
        .catalog_level li .chapter_item[title]（节名）

        Returns:
            [{"name": str, "task_done": int, "task_total": int, "sections": [...]}]
            课程未发布章节内容时返回 []（真实空，非错误——实测
            「算法设计与分析」章节页显示"暂无章节内容"，用户已确认）

        Raises:
            ConnectorError: 页面结构异常或 iframe 未找到
        """
        await self._ensure_logged_in()
        course_id, clazz_id, cpi = self._resolve_course(course_id, clazz_id, cpi)

        await self._enter_hub_new_ui(course_id, clazz_id, cpi)
        # 新界面默认落「任务」页，章节内容需点击侧边栏「章节」加载
        try:
            await self._page.click('a:has-text("章节")', timeout=8000)
        except Exception as e:
            raise ConnectorError(f"「章节」侧边栏点击失败: {e}")
        chapter_frame = await self._wait_frame("studentcourse", timeout_s=12)

        EXTRACT_JS = """
            () => {
                const units = Array.from(document.querySelectorAll('div.chapter_unit'));
                const chapters = units.map(u => {
                    const nameEl = u.querySelector('.catalog_name a.clicktitle span[title]')
                                || u.querySelector('.catalog_name span[title]');
                    const name = nameEl
                        ? (nameEl.getAttribute('title') || nameEl.textContent || '').trim()
                        : '';
                    const sections = Array.from(
                        u.querySelectorAll('.catalog_level li .chapter_item[title]')
                    ).map(el => (el.getAttribute('title') || '').trim()).filter(Boolean);
                    return {name, progress_text: '', sections};
                }).filter(c => c.name);
                const text = document.body ? document.body.innerText : '';
                // 表头/空态标志：页面正常渲染的证据（中英界面均覆盖）
                const loaded = !!document.querySelector('.chapter_head')
                    || text.includes('暂无章节内容')
                    || text.includes('已完成任务点')
                    || text.includes('Tasks Completed');
                return {unit_count: units.length, loaded, chapters};
            }
        """
        # 章节内容异步渲染，轮询至出现章单元或表头（空课程只有表头）
        raw = None
        for _ in range(10):
            raw = await chapter_frame.evaluate(EXTRACT_JS)
            if raw["chapters"] or raw["loaded"]:
                break
            await asyncio.sleep(1)

        if not raw["chapters"]:
            if raw["loaded"]:
                logger.warning(f"📖 课程 {course_id} 章节页无章单元（真实空）")
                return []
            raise ConnectorError(
                f"章节页结构异常（无 chapter_unit 且无表头标志）: "
                f"{chapter_frame.url[:80]}"
            )

        chapters = [normalize_chapter(c) for c in raw["chapters"]]
        logger.info(f"📖 课程 {course_id} 章节树: {len(chapters)} 章")
        return chapters

    async def get_discussion_data(
        self,
        course_id: str,
        clazz_id: Optional[str] = None,
        cpi: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """
        获取讨论区话题列表（T6a 真实 DOM 抓取）

        链路（t6a_r7 实测）：新界面枢纽页点击「讨论」侧边栏 →
        讨论 iframe（groupweb.chaoxing.com/course/topic/topicList）→
        .dataCon ul.dataBody > li（话题条目，AJAX 加载）；
        无话题时显示 .dataCon_empty（真实空）
        注意：课程 A 讨论区为空，条目级字段选择器为尽力而为，
        未经有话题课程实测（见会话总结_008 未验证项）。

        Returns:
            [{"title": str, "author": str, "time": str, "reply_count": int, "url": str}]
            讨论区无话题时返回 []（真实空）

        Raises:
            ConnectorError: 讨论页进入失败或容器未出现
        """
        await self._ensure_logged_in()
        course_id, clazz_id, cpi = self._resolve_course(course_id, clazz_id, cpi)

        await self._enter_hub_new_ui(course_id, clazz_id, cpi)
        try:
            await self._page.click('a:has-text("讨论")', timeout=8000)
        except Exception as e:
            raise ConnectorError(f"「讨论」Tab 点击失败: {e}")

        # 新界面讨论区 iframe（groupweb topicList，t6a_r7 实测路径）
        ctx = await self._wait_frame("topicList", timeout_s=12)

        EXTRACT_JS = """
            (limit) => {
                const container = document.querySelector('.dataCon');
                const emptyEl = document.querySelector('.dataCon_empty');
                const emptyShown = emptyEl
                    && getComputedStyle(emptyEl).display !== 'none';
                const items = container ? Array.from(
                    container.querySelectorAll('ul.dataBody > li')
                ).slice(0, limit).map(li => {
                    const a = li.querySelector('a[href]');
                    const titleEl = li.querySelector(
                        '[class*="title"], [class*="tit"], a'
                    );
                    const author = li.querySelector('[class*="user"], [class*="name"]');
                    const time = li.querySelector('[class*="time"], [class*="date"]');
                    const reply = li.querySelector('[class*="reply"], [class*="count"]');
                    const replyNum = reply
                        ? parseInt((reply.textContent || '').replace(/\\D+/g, '')) || 0
                        : 0;
                    return {
                        title: titleEl ? (titleEl.textContent || '').trim()
                                       : (li.textContent || '').trim().slice(0, 80),
                        url: a ? a.href : '',
                        author: author ? (author.textContent || '').trim() : '',
                        time: time ? (time.textContent || '').trim() : '',
                        reply_count: replyNum,
                    };
                }).filter(t => t.title) : [];
                return {loaded: !!container || emptyShown, items};
            }
        """
        # 话题列表 AJAX 加载，轮询至出现条目或容器（空列表属真实空）
        raw = None
        for _ in range(10):
            raw = await ctx.evaluate(EXTRACT_JS, limit)
            if raw["items"] or raw["loaded"]:
                break
            await asyncio.sleep(1)

        if not raw["items"] and not raw["loaded"]:
            raise ConnectorError(
                f"讨论页结构异常（无 .dataCon 容器）: {ctx.url[:80]}"
            )

        topics = [normalize_topic(t) for t in raw["items"]]
        logger.info(f"💬 课程 {course_id} 讨论区: {len(topics)} 条话题")
        return topics

    async def get_my_assignments(
        self,
        course_id: str,
        clazz_id: Optional[str] = None,
        cpi: Optional[str] = None,
    ) -> list[dict]:
        """
        获取个人作业列表（T6a 真实 DOM 抓取，学生视角）

        链路（t6a_r7 实测）：新界面枢纽页点击「作业」侧边栏 →
        作业 iframe（mooc1.chaoxing.com/mooc2/work/list）→
        .bottomList li[onclick*="goTask"]（标题/状态/详情URL）
        注：新版列表视图无起止时间与分数字段（仅 Completed/Uncompleted），
        旧版 li.lookLi 选择器保留为回退路径。

        Returns:
            [{"title": str, "url": str, "start_time": str, "deadline": str,
              "status": str, "score": float|None, "score_text": str}]

        Raises:
            ConnectorError: 作业 iframe 未找到或页面结构异常
        """
        await self._ensure_logged_in()
        course_id, clazz_id, cpi = self._resolve_course(course_id, clazz_id, cpi)

        await self._enter_hub_new_ui(course_id, clazz_id, cpi)
        try:
            await self._page.click('a:has-text("作业")', timeout=8000)
        except Exception as e:
            raise ConnectorError(f"「作业」Tab 点击失败: {e}")

        # 关键字带斜杠精确匹配 work/list——"work" 会误匹配 "network"
        work_frame = await self._wait_frame("work/list", timeout_s=12)

        EXTRACT_JS = """
            () => {
                // 新界面（t6a_r7）：.bottomList li[onclick*="goTask"]
                let items = Array.from(
                    document.querySelectorAll('.bottomList li[onclick*="goTask"]')
                ).map(li => ({
                    title: (li.querySelector('p.overHidden2')?.textContent || '').trim(),
                    url: (li.getAttribute('data') || '').replace(/&amp;/g, '&'),
                    status: (li.querySelector('p.status')?.textContent || '').trim(),
                    start_time: '', deadline: '', score_text: '',
                }));
                // 旧界面回退（t6a_r4）：ul.clearfix li.lookLi
                if (!items.length) {
                    items = Array.from(
                        document.querySelectorAll('ul.clearfix li.lookLi')
                    ).map(li => {
                        const a = li.querySelector('.titTxt a[title]');
                        const spans = Array.from(li.querySelectorAll('.titTxt span.pt5'));
                        let startTime = '', deadline = '', status = '';
                        for (const sp of spans) {
                            const t = (sp.textContent || '').trim();
                            if (t.includes('开始时间')) startTime = t.replace('开始时间：', '').trim();
                            else if (t.includes('截止时间')) deadline = t.replace('截止时间：', '').trim();
                            else if (t.includes('作业状态')) {
                                const strong = sp.querySelector('strong');
                                status = strong ? (strong.textContent || '').trim()
                                                : t.replace('作业状态：', '').trim();
                            }
                        }
                        const scoreEl = li.querySelector('.titOper span.fl');
                        return {
                            title: a ? (a.getAttribute('title') || a.textContent || '').trim() : '',
                            url: a ? a.href : '',
                            start_time: startTime, deadline, status,
                            score_text: scoreEl ? (scoreEl.textContent || '').trim() : '',
                        };
                    });
                }
                const container = !!document.querySelector('.bottomList, ul.clearfix');
                return {items: items.filter(x => x.title), container};
            }
        """
        # 作业列表异步渲染，轮询至出现条目或容器（空课程只有容器）
        raw = None
        for _ in range(10):
            raw = await work_frame.evaluate(EXTRACT_JS)
            if raw["items"] or raw["container"]:
                break
            await asyncio.sleep(1)

        if not raw["items"] and not raw["container"]:
            raise ConnectorError(
                f"作业页结构异常（无 .bottomList/ul.clearfix 容器）: "
                f"{work_frame.url[:80]}"
            )

        assignments = [normalize_assignment(a) for a in raw["items"]]
        logger.info(f"📝 课程 {course_id} 个人作业: {len(assignments)} 项")
        return assignments

    # ═══════════════════════════════════════
    # 我的作业统计（学生口径）
    # ═══════════════════════════════════════
    #
    # 2026-09-14：原实现需教师身份（进入 mycourse/tch 抓班级统计），已删除。
    # 改由学生自己已有的 get_my_assignments() 聚合而成 —— 不新增任何抓取链路，
    # 语义从「全班作业统计」变为「我的作业统计」，这也是 AgentBus 协商演示
    # （AnalyticsAgent.analyze_subject_bias）继续可用的前提。

    async def get_assignment_stats(
        self,
        course_id: str,
        clazz_id: Optional[str] = None,
        cpi: Optional[str] = None,
    ) -> dict[str, Any]:
        """
        聚合我自己的作业完成情况与得分（学生视角）。

        知识点维度按作业标题归集（新版列表视图无独立知识点字段），
        因此 topic_scores 的键即作业标题，用于回答「我哪些作业拖后腿」。

        Returns:
            {course_id, topic_scores, total, completed, scored, avg_score,
             pending_titles}
        """
        assignments = await self.get_my_assignments(course_id, clazz_id, cpi)

        topic_scores: dict[str, float] = {}
        pending: list[str] = []
        completed = 0
        for a in assignments:
            title = (a.get("title") or "").strip() or f"作业{len(topic_scores) + 1}"
            score = a.get("score")
            if score is None and a.get("score_text"):
                m = re.search(r"-?\d+(?:\.\d+)?", str(a["score_text"]))
                score = float(m.group()) if m else None
            if score is not None:
                topic_scores[title] = float(score)
            if str(a.get("status", "")).lower().startswith(("completed", "已")):
                completed += 1
            else:
                pending.append(title)

        scores = list(topic_scores.values())
        result = {
            "course_id": course_id,
            "topic_scores": topic_scores,
            "total": len(assignments),
            "completed": completed,
            "scored": len(scores),
            "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            "pending_titles": pending,
        }
        logger.info(
            f"📊 课程 {course_id} 我的作业统计: {completed}/{len(assignments)} 完成, "
            f"{len(scores)} 项有分, 均分 {result['avg_score']}"
        )
        return result

    # ═══════════════════════════════════════
    # 辅助方法
    # ═══════════════════════════════════════

    async def _ensure_logged_in(self):
        """
        确保已登录（T6a 优化：先验证已恢复会话，避免每次全量重登）

        注意：is_session_valid 内部会导航到空间页，调用方在此之后
        必须自行导航到目标页面（各读取方法均如此）。
        """
        if not self._page:
            await self.start()
        if self._logged_in:
            return
        # 已恢复的会话可能仍有效（cookies 未过期），免密码重登
        if await self.is_session_valid():
            self._logged_in = True
            logger.info("🔐 已恢复会话仍有效，跳过密码重登")
            return
        await self.login()

    @staticmethod
    async def _random_delay(min_s: float = 0.5, max_s: float = 2.0):
        """随机延迟（反检测）"""
        await asyncio.sleep(random.uniform(min_s, max_s))

    @staticmethod
    def _mock_chapters() -> list[dict]:
        """模拟章节数据（仅供单元测试/fixture；生产路径 T6a 起禁止静默降级）"""
        return [
            {"name": "第一章 绪论", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第二章 线性表", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第三章 栈与队列", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第四章 树与二叉树", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第五章 图", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第六章 查找", "task_done": 0, "task_total": 0, "sections": []},
            {"name": "第七章 排序", "task_done": 0, "task_total": 0, "sections": []},
        ]
