"""
共享测试夹具。

## 关于「审批锚点」

2026-09-14 学生端收口时删除了教师侧全部写技能（上传课程内容 / 发布作业 / 发布通知），
而这三个技能原本是 Harness **审批门控（人类在环）唯一的触发源**。若不处理，
审批门控机制会失去测试覆盖，等于把一个已交付的框架能力变成「没人验证的黑盒」。

因此审批锚点被重定到学生侧唯一的真实写操作：**`schedule.import_courses`**
—— 把从学习通抓到的课程批量写入拾光课表。

2026-09-15（P2 课表桥接）：该技能已**真实落地**（见 `src/harness/skill_registry.py`
与 `src/harness/builtin_handlers.py`）。因此本夹具不再自建假技能，而是
**在真实技能上仅替换 handler** —— 这样测试锚定的是真实的技能 ID、分类与
`requires_approval` 标记，只把「真正去写课表」这一步换成可控替身。

⚠️ 历史坑：旧版夹具在 teardown 里直接 `skill_registry._skills.pop(...)`，
在真实技能落地后会**把生产技能从注册表里删掉**，导致后续用例连锁失败。
现改为只还原 handler。
"""

from __future__ import annotations

import pytest

APPROVAL_ANCHOR_SKILL = "schedule.import_courses"

ANCHOR_PLAN_HINT = "导入拾光课表"

from tests.authkit import TEST_USER  # noqa: F401  （供用例直接引用）

# ═══════════════════════════════════════
# 会话夹具（2026-10-08 D4：业务端点已加会话门控）
# ═══════════════════════════════════════
#
# 门控落地后，业务端点的匿名请求一律 401。测试有两种做法：
#   ① 真的走一遍 /api/auth/login（要课表系统在跑、要密码）；
#   ② 用同一把密钥直接签一个会话 cookie。
# 这里选 ② —— 这些用例测的是「端点自身的行为」，不是登录流程；登录流程由
# scripts/e2e_sso_flow.py 用真实表单覆盖。签名用的密钥与服务器完全同源
# （SESSION_SECRET 或 AGENT_BRIDGE_TOKEN 派生），不存在「测试专用后门」。



@pytest.fixture
def session_token() -> str:
    """签一个合法会话 cookie 值。"""
    from tests.authkit import session_token as _session_token

    return _session_token()


@pytest.fixture
def auth_client(session_token: str):
    """**带会话**的 TestClient —— 打业务端点用这个。"""
    from fastapi.testclient import TestClient

    from src.api import session as kexi_session
    from src.api.main import app

    with TestClient(app) as client:
        client.cookies.set(kexi_session.COOKIE_NAME, session_token)
        yield client


@pytest.fixture
def anon_client():
    """**不带会话**的 TestClient —— 专门用来验门控（应得 401/302）。"""
    from fastapi.testclient import TestClient

    from src.api.main import app

    with TestClient(app) as client:
        yield client


# ═══════════════════════════════════════
# 大模型额度隔离（2026-10-14 P5-E）
# ═══════════════════════════════════════
#
# 额度是**进程级**计数（与审批历史同一类东西）。TestClient 的对端地址是
# "testclient" —— 解析不出 IP，按"外部来源"处理，于是会**真的计入**额度。
# 不隔离的话，跑一整轮累积下来的用量会压到后面的用例上，产出
# 「单独跑绿、全量跑红」这种最难查的失败。每个用例前后各清一次，
# 让额度断言只反映本用例自身造成的消耗。


@pytest.fixture(autouse=True)
def _isolated_llm_quota():
    from src.llm.quota import quota

    quota.reset()
    yield
    quota.reset()



# ═══════════════════════════════════════
# 会话夹具（2026-10-08 D4：业务端点已加会话门控）
# ═══════════════════════════════════════
#
# 门控落地后，业务端点的匿名请求一律 401。测试有两种做法：
#   ① 真的走一遍 /api/auth/login（要课表系统在跑、要密码）；
#   ② 用同一把密钥直接签一个会话 cookie。
# 这里选 ② —— 这些用例测的是「端点自身的行为」，不是登录流程；登录流程由
# scripts/e2e_sso_flow.py 用真实表单覆盖。签名用的密钥与服务器完全同源
# （SESSION_SECRET 或 AGENT_BRIDGE_TOKEN 派生），不存在「测试专用后门」。


@pytest.fixture
def approval_probe():
    """把审批锚点技能的 handler 换成可控替身，测试结束后还原。"""
    from src.harness.skill_registry import Skill, skill_registry
    from src.llm.schemas import SkillCategory

    async def _handler(step, context):
        # 与真实写技能的返回值形态同构
        return {
            "status": "placeholder",
            "skill": APPROVAL_ANCHOR_SKILL,
            "action": "import_courses",
        }

    existing = skill_registry.get(APPROVAL_ANCHOR_SKILL)
    if existing is not None:
        original_handler = existing.handler
        existing.handler = _handler
        try:
            yield APPROVAL_ANCHOR_SKILL
        finally:
            existing.handler = original_handler
        return

    # 真实技能缺失时的兜底（理论上不会发生）：临时注册，用完整个移除
    skill_registry.register(Skill(
        id=APPROVAL_ANCHOR_SKILL,
        name="导入课程到拾光课表",
        description="把从学习通抓到的在学课程批量写入学生自己的拾光课表",
        category=SkillCategory.SCHEDULE,
        requires_approval=True,
        handler=_handler,
        tags=["课表", "写入"],
    ))
    try:
        yield APPROVAL_ANCHOR_SKILL
    finally:
        skill_registry._skills.pop(APPROVAL_ANCHOR_SKILL, None)
"""
共享测试夹具。

## 关于「审批锚点」

2026-09-14 学生端收口时删除了教师侧全部写技能（上传课程内容 / 发布作业 / 发布通知），
而这三个技能原本是 Harness **审批门控（人类在环）唯一的触发源**。若不处理，
审批门控机制会失去测试覆盖，等于把一个已交付的框架能力变成「没人验证的黑盒」。

因此审批锚点被重定到学生侧唯一的真实写操作：**`schedule.import_courses`**
—— 把从学习通抓到的课程批量写入拾光课表。

2026-09-15（P2 课表桥接）：该技能已**真实落地**（见 `src/harness/skill_registry.py`
与 `src/harness/builtin_handlers.py`）。因此本夹具不再自建假技能，而是
**在真实技能上仅替换 handler** —— 这样测试锚定的是真实的技能 ID、分类与
`requires_approval` 标记，只把「真正去写课表」这一步换成可控替身。

⚠️ 历史坑：旧版夹具在 teardown 里直接 `skill_registry._skills.pop(...)`，
在真实技能落地后会**把生产技能从注册表里删掉**，导致后续用例连锁失败。
现改为只还原 handler。
"""

