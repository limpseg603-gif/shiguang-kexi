"""
学生端 Agent 团队契约测试（原 T5 四 Agent 契约，2026-09-14 学生端收口后改写）

任务书字面验证:
1. orchestrator.who_can("generate_practice") 路由至 StudentAgent；
   who_can("get_assignment_stats") 路由至 PlatformAgent
2. SkillRegistry 中所有 handler 非 None
3. 端到端："分析我的得分强弱并把结论发到讨论区"（超星 mock）

2026-09-14 变更（教师侧删除）：
  · 原四 Agent（Teacher/Student/Analytics/Platform）→ 三 Agent
  · 原 teacher 的三项能力中，「出题」与「学情分析」按「谁使用」判定迁移到学生侧
    （generate_practice / analyze_my_progress），「生成教案」为纯教师行为已删除
  · 原 get_student_list（全班名单）与 3 个超星写能力已删除，偏科分析语义改为
    「我的得分强弱」，数据源改为自己的作业统计

附加覆盖：三 Agent 能力注册完整性 / PlatformAgent 写能力审批门控 /
读能力经 Bus 取数 / AnalyticsAgent 得分统计确定性。
全程零 LLM、零真实超星：MockConnector 返回确定性数据，approval_hook 自动过审。
"""

import pytest

from src.harness.agent_bus import AgentBus
from src.agents.team import build_agent_team


# ═══════════════════════════════════════
# 确定性 Mock 连接器（零浏览器零账号）
# ═══════════════════════════════════════

class MockConnector:
    COURSE_ID = "250809520"

    def __init__(self):
        self.discussion_posts: list[dict] = []

    async def get_course_list(self):
        return [{"course_id": self.COURSE_ID, "name": "算法设计与分析"}]

    async def get_assignment_stats(self, course_id, clazz_id=None, cpi=None):
        """学生口径：我自己的作业得分（键为知识点/作业标题）"""
        return {
            "course_id": course_id,
            "topic_scores": {
                "递归": 55.0, "动态规划": 48.0, "排序": 92.0, "查找": 88.0,
            },
            "total": 5,
            "completed": 4,
            "avg_score": 70.8,
            "pending_titles": ["动态规划实验"],
        }

    async def get_chapter_tree(self, course_id, clazz_id=None, cpi=None):
        return [{"id": "c1", "name": "第一章", "children": []}]

    async def get_discussion_data(self, course_id, clazz_id=None, cpi=None):
        return []

    async def get_my_assignments(self, course_id, clazz_id=None, cpi=None):
        return []

    async def post_to_discussion(self, course_id, content):
        self.discussion_posts.append({"course_id": course_id, "content": content})
        return {"ok": True}


async def _auto_approve(action: str, payload: dict) -> bool:
    return True


@pytest.fixture
async def team():
    bus = AgentBus()
    connector = MockConnector()
    t = build_agent_team(bus=bus, connector=connector, approval_hook=_auto_approve)
    yield t
    await bus.close()


# ═══════════════════════════════════════
# 验证 1：orchestrator.who_can 路由
# ═══════════════════════════════════════

async def test_orchestrator_who_can_routing(team):
    from src.harness.orchestrator import harness

    harness.attach_agent_bus(team["bus"])
    try:
        assert harness.who_can("generate_practice") == ["student_agent"]
        assert harness.who_can("analyze_my_progress") == ["analytics_agent"]
        assert harness.who_can("get_assignment_stats") == ["platform_agent"]
        assert harness.who_can("analyze_subject_bias") == ["analytics_agent"]
        assert harness.who_can("socratic_guide") == ["student_agent"]
    finally:
        harness._agent_bus = None  # 复位，避免污染全局编排单例


def test_orchestrator_who_can_without_bus_returns_empty():
    from src.harness.orchestrator import harness

    harness._agent_bus = None
    assert harness.who_can("generate_practice") == []


# ═══════════════════════════════════════
# 验证 2：SkillRegistry 所有 handler 非 None
# ═══════════════════════════════════════

def test_skill_registry_all_handlers_non_none():
    from src.harness.skill_registry import skill_registry

    skills = skill_registry.list_all()
    # 技能数变更史：
    #   2026-09-14 学生端收口：删 cx.get_students / cx.upload_content /
    #     cx.publish_assignment / cx.post_announcement / teacher.gen_lesson_plan
    #     共 5 项，23 → 18
    #   2026-09-15 P2 课表桥接：新增 schedule.read_courses / schedule.import_courses，
    #     18 → 20
    #   2026-09-20 P3-2 技能去占位：新增 cx.get_my_assignments，20 → 21
    #   2026-09-28 诚实性修复：新增 system.clarify，21 → 22
    #     （澄清步骤原先误绑 kg.query_prerequisites，会真去查知识图谱并
    #       返回无关数据、再被 validator 判成「目标达成」。改为零副作用的
    #       system.clarify，只回报 needs_clarification。）
    assert len(skills) == 22
    none_handlers = [s.id for s in skills if s.handler is None]
    assert none_handlers == [], f"以下技能 handler 仍为 None: {none_handlers}"


def test_no_teacher_or_write_skills_remains():
    """学生端收口后，注册表里不应再出现任何教师技能或超星写技能。"""
    from src.harness.skill_registry import skill_registry
    from src.llm.schemas import SkillCategory

    ids = [s.id for s in skill_registry.list_all()]
    assert not [i for i in ids if i.startswith("teacher.")], ids
    assert not skill_registry.find_by_category(SkillCategory.CHAOXING_WRITE)
    assert "cx.get_students" not in ids
    # 出题与学情分析已按「谁使用」判定迁移到学生侧
    assert "student.gen_practice" in ids
    assert "student.analyze_progress" in ids


def test_approval_anchor_skill_is_real():
    """审批锚点必须是**真实技能**且带 requires_approval 标记。

    2026-09-14 删掉教师写技能后，审批门控一度只剩测试替身；2026-09-15 P2
    落地了真实技能。本用例把「锚点真实存在且会被门控拦住」焊死，
    避免哪天被误删或标记丢失而无人发现。
    """
    from src.harness.skill_registry import skill_registry
    from src.llm.schemas import SkillCategory

    anchor = skill_registry.get("schedule.import_courses")
    assert anchor is not None, "审批锚点技能缺失"
    assert anchor.requires_approval is True, "审批锚点必须要求人工确认"
    assert anchor.category == SkillCategory.SCHEDULE
    assert anchor.handler is not None, "审批锚点技能必须挂载真实 handler"

    schedule_skills = skill_registry.find_by_category(SkillCategory.SCHEDULE)
    assert {s.id for s in schedule_skills} == {
        "schedule.read_courses", "schedule.import_courses"
    }


# ═══════════════════════════════════════
# 三 Agent 能力注册完整性
# ═══════════════════════════════════════

async def test_team_capabilities_registered(team):
    bus = team["bus"]
    assert set(team.keys()) == {"bus", "student", "analytics", "platform"}
    # Student（含迁移来的 generate_practice）
    for cap in ("socratic_guide", "error_attribution", "recommend_path", "generate_practice"):
        assert "student_agent" in bus.who_can(cap), f"student 缺能力 {cap}"
    # Platform（读 + 唯一保留的写能力）
    for cap in ("get_courses", "get_chapter_tree", "get_assignment_stats",
                "get_discussion_data", "get_my_assignments", "post_to_discussion"):
        assert "platform_agent" in bus.who_can(cap), f"platform 缺能力 {cap}"
    for gone in ("get_student_list", "publish_assignment", "post_announcement", "upload_content"):
        assert bus.who_can(gone) == [], f"{gone} 应已随教师侧删除"
    # Analytics（含迁移来的 analyze_my_progress）
    for cap in ("analyze_subject_bias", "analyze_pace", "generate_intervention", "analyze_my_progress"):
        assert "analytics_agent" in bus.who_can(cap), f"analytics 缺能力 {cap}"


# ═══════════════════════════════════════
# 验证 3：E2E 分析我的得分强弱并把结论发到讨论区（mock 超星）
# ═══════════════════════════════════════

async def test_e2e_analyze_bias_and_post_to_discussion(team):
    student = team["student"]
    platform = team["platform"]
    connector: MockConnector = platform.connector
    CID = MockConnector.COURSE_ID

    # ① 学生经 Bus 发起得分分析 → AnalyticsAgent
    #    （其内部再经 Bus 向 PlatformAgent 拉我的作业统计，D3 协同）
    bias = await student.request_capability(
        "analyze_subject_bias", {"course_id": CID, "weak_threshold": 60.0}
    )
    assert bias["course_id"] == CID
    assert set(bias["weak"].keys()) == {"递归", "动态规划"}   # < 60
    assert set(bias["strong"].keys()) == {"排序", "查找"}      # >= 85
    assert "student_count" not in bias, "学生端不再有全班人数这一维度"
    assert "我的得分分析" in bias["conclusion"]
    assert "递归" in bias["conclusion"]

    # ② 学生经 Bus 把结论发到讨论区 → PlatformAgent 写能力（自动过审）
    post = await student.request_capability(
        "post_to_discussion", {"course_id": CID, "content": bias["conclusion"]}
    )
    assert post["status"] == "done"

    # ③ 断言讨论区（mock 连接器）确实收到该结论
    assert len(connector.discussion_posts) == 1
    assert connector.discussion_posts[0]["course_id"] == CID
    assert connector.discussion_posts[0]["content"] == bias["conclusion"]


# ═══════════════════════════════════════
# PlatformAgent 写能力审批门控（默认 hook 拒绝 → 不执行）
# ═══════════════════════════════════════

async def test_platform_write_rejected_when_not_approved():
    bus = AgentBus()
    connector = MockConnector()

    async def reject(action, payload):
        return False

    t = build_agent_team(bus=bus, connector=connector, approval_hook=reject)
    try:
        result = await t["student"].request_capability(
            "post_to_discussion",
            {"course_id": MockConnector.COURSE_ID, "content": "x"},
        )
        assert result["status"] == "approval_rejected"
        assert connector.discussion_posts == []  # 未执行
    finally:
        await bus.close()
