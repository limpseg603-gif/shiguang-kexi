"""
Skill 注册表 — 统一管理所有可用的技能/工具

每个 Skill 包含：ID、名称、分类、调用函数、是否需要审批等元数据。
"""

from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from loguru import logger

from src.harness.builtin_handlers import BUILTIN_HANDLERS
from src.llm.schemas import SkillCategory


class SkillStatus(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    DEPRECATED = "deprecated"


@dataclass
class Skill:
    """技能定义"""
    id: str
    name: str
    description: str
    category: SkillCategory
    requires_approval: bool = False
    handler: Optional[Callable] = None
    status: SkillStatus = SkillStatus.AVAILABLE
    tags: list[str] = field(default_factory=list)
    input_schema: Optional[dict] = None
    output_schema: Optional[dict] = None
    timeout_seconds: int = 30


class SkillRegistry:
    """
    Skill 注册表

    使用方式:
        registry = SkillRegistry()
        registry.register(my_skill)
        skill = registry.get("my_skill_id")
        skills = registry.find_by_category(SkillCategory.KG)
    """

    def __init__(self):
        self._skills: dict[str, Skill] = {}
        self._register_builtin_skills()

    def _register_builtin_skills(self):
        """注册所有内置技能"""
        builtins = [
            # ═══ 系统技能 ═══
            # 澄清：用户表述无法确定操作时，停下来问。
            # 它**不产生业务数据**，所以 planner 的兜底分支用它而不是 kg 技能。
            Skill(
                id="system.clarify",
                name="请求澄清",
                description="用户表述无法确定具体操作时，停下来请用户补充说明（不执行任何业务动作）",
                category=SkillCategory.SYSTEM,
                tags=["系统", "澄清"],
            ),

            # ═══ 知识图谱技能 ═══
            Skill(
                id="kg.query_prerequisites",
                name="查询前置知识点",
                description="获取某个知识点的所有直接前置依赖",
                category=SkillCategory.KG,
                tags=["知识图谱", "查询"],
            ),
            Skill(
                id="kg.query_learning_path",
                name="推荐学习路径",
                description="根据已掌握知识点推荐到目标知识点的最优学习路径",
                category=SkillCategory.KG,
                tags=["知识图谱", "学习路径"],
            ),
            Skill(
                id="kg.query_next_to_learn",
                name="下一步学习推荐",
                description="推荐学生下一步可以开始学习的知识点",
                category=SkillCategory.KG,
                tags=["知识图谱", "推荐"],
            ),
            Skill(
                id="kg.query_related",
                name="查询关联知识点",
                description="获取与某知识点关联的所有知识点及关系类型",
                category=SkillCategory.KG,
                tags=["知识图谱", "查询"],
            ),
            Skill(
                id="kg.query_chapter_progress",
                name="章节进度查询",
                description="计算各章节的学习进度百分比",
                category=SkillCategory.KG,
                tags=["知识图谱", "进度"],
            ),
            Skill(
                id="kg.propagate_mastery",
                name="掌握度传播",
                description="基于前置依赖关系估算未评估知识点的掌握度",
                category=SkillCategory.KG,
                tags=["知识图谱", "掌握度"],
            ),

            # ═══ RAG 技能 ═══
            Skill(
                id="rag.search",
                name="RAG检索",
                description="在学科知识库中进行语义检索，返回相关教学文档片段",
                category=SkillCategory.RAG,
                tags=["RAG", "检索"],
            ),
            Skill(
                id="rag.search_by_chapter",
                name="按章节检索",
                description="在指定章节的知识库中检索相关内容",
                category=SkillCategory.RAG,
                tags=["RAG", "检索"],
            ),

            # ═══ 超星读取技能 ═══
            Skill(
                id="cx.get_courses",
                name="获取课程列表",
                description="从超星平台读取我（学生）在学的课程列表",
                category=SkillCategory.CHAOXING_READ,
                tags=["超星", "读取"],
            ),
            Skill(
                id="cx.get_my_assignments",
                name="我的作业",
                description="读取已关联课程在学习通上的作业与任务清单（按课程逐门抓取）",
                category=SkillCategory.CHAOXING_READ,
                tags=["超星", "读取", "作业"],
            ),
            Skill(
                id="cx.get_chapter_tree",
                name="获取章节结构",
                description="从超星平台读取课程章节结构和内容",
                category=SkillCategory.CHAOXING_READ,
                tags=["超星", "读取"],
            ),
            Skill(
                id="cx.get_assignment_stats",
                name="我的作业统计",
                description="从超星平台读取我自己的作业完成情况与得分统计",
                category=SkillCategory.CHAOXING_READ,
                tags=["超星", "读取"],
            ),
            Skill(
                id="cx.get_discussion_data",
                name="获取讨论区数据",
                description="从超星平台读取讨论区帖子和回复",
                category=SkillCategory.CHAOXING_READ,
                tags=["超星", "读取"],
            ),

            # ═══ 学生Agent技能 ═══
            # 注：原 3 个超星写技能（上传内容/发布作业/发布通知）与原 3 个教师
            # Agent 技能已于 2026-09-14 学生端收口时删除。其中「出题」与「学情
            # 分析」按「谁使用」判定归属，迁移到学生侧（见下 student.gen_practice
            # 与 student.analyze_progress），「生成教案」为纯教师行为，直接删除。
            Skill(
                id="student.gen_practice",
                name="自测练习生成",
                description="按知识点和难度为我生成自测练习题，附递进提示（不直接给答案）",
                category=SkillCategory.AGENT_STUDENT,
                tags=["学生", "自测"],
            ),
            Skill(
                id="student.analyze_progress",
                name="我的学情",
                description="以第一人称评估我自己在某知识点上的掌握情况并给出下一步动作",
                category=SkillCategory.AGENT_STUDENT,
                tags=["学生", "自评"],
            ),
            Skill(
                id="student.socratic_guide",
                name="苏格拉底式辅导",
                description="通过追问引导学生自主推导，不直接给答案",
                category=SkillCategory.AGENT_STUDENT,
                tags=["学生", "辅导"],
            ),
            Skill(
                id="student.error_attribution",
                name="错题归因",
                description="分析学生错题，定位错误根因（概念混淆/计算失误/方法错误）",
                category=SkillCategory.AGENT_STUDENT,
                tags=["学生", "分析"],
            ),
            Skill(
                id="student.recommend_path",
                name="学习路径推荐",
                description="基于知识图谱为学生推荐个性化学习路径",
                category=SkillCategory.AGENT_STUDENT,
                tags=["学生", "推荐"],
            ),

            # ═══ 拾光课表桥接技能（2026-09-15 P2）═══
            Skill(
                id="schedule.read_courses",
                name="读取我的课表",
                description="从拾光课表读取我在指定学期的课程与时间占用（含真实节次与起止周）",
                category=SkillCategory.SCHEDULE,
                tags=["课表", "读取"],
            ),
            Skill(
                id="schedule.import_courses",
                name="导入课程到课表",
                description="把我在学课程批量写入自己的拾光课表（会改动我的课表数据，故需人工确认）",
                category=SkillCategory.SCHEDULE,
                # 学生端唯一的真实写操作：原教师写技能删除后，审批门控的锚点迁移至此。
                # 它不属于 CHAOXING_WRITE，因此框架的强制审批判定改为以本标记为准。
                requires_approval=True,
                tags=["课表", "写入"],
            ),

            # ═══ 协同Agent技能 ═══
            Skill(
                id="orchestrator.rag_search",
                name="协同RAG检索",
                description="通过协同Agent执行增强RAG检索",
                category=SkillCategory.AGENT_ORCHESTRATOR,
                tags=["协同", "检索"],
            ),
        ]

        for skill in builtins:
            if skill.handler is None and skill.id in BUILTIN_HANDLERS:
                skill.handler = BUILTIN_HANDLERS[skill.id]
            self.register(skill)

        attached = sum(1 for s in self._skills.values() if s.handler is not None)
        logger.info(
            f"📋 Skill注册表初始化: {len(self._skills)} 个技能已注册, "
            f"{attached} 个 handler 已挂载"
        )

    # ═══════════════════════════════════════
    # CRUD 操作
    # ═══════════════════════════════════════

    def register(self, skill: Skill) -> None:
        """注册一个技能"""
        if skill.id in self._skills:
            logger.warning(f"⚠️ 技能 {skill.id} 已存在，将被覆盖")
        self._skills[skill.id] = skill

    def get(self, skill_id: str) -> Optional[Skill]:
        """按 ID 获取技能"""
        return self._skills.get(skill_id)

    def list_all(self) -> list[Skill]:
        """列出所有技能"""
        return list(self._skills.values())

    def list_available(self) -> list[Skill]:
        """列出所有可用技能"""
        return [
            s for s in self._skills.values()
            if s.status == SkillStatus.AVAILABLE
        ]

    # ═══════════════════════════════════════
    # 查询操作
    # ═══════════════════════════════════════

    def find_by_category(self, category: SkillCategory) -> list[Skill]:
        """按分类查找技能"""
        return [
            s for s in self._skills.values()
            if s.category == category and s.status == SkillStatus.AVAILABLE
        ]

    def find_by_tag(self, tag: str) -> list[Skill]:
        """按标签查找技能"""
        return [
            s for s in self._skills.values()
            if tag in s.tags and s.status == SkillStatus.AVAILABLE
        ]

    def find_approval_required(self) -> list[Skill]:
        """查找所有需要审批的技能"""
        return [
            s for s in self._skills.values()
            if s.requires_approval
        ]

    def search(self, keyword: str) -> list[Skill]:
        """按关键词搜索技能（匹配 ID、名称、描述、标签）"""
        keyword_lower = keyword.lower()
        results = []
        for s in self._skills.values():
            if s.status != SkillStatus.AVAILABLE:
                continue
            searchable = f"{s.id} {s.name} {s.description} {' '.join(s.tags)}"
            if keyword_lower in searchable.lower():
                results.append(s)
        return results

    # ═══════════════════════════════════════
    # LLM 工具列表生成
    # ═══════════════════════════════════════

    def to_openai_tools(self) -> list[dict]:
        """导出为 OpenAI Tool Calling 格式"""
        tools = []
        for skill in self.list_available():
            tool = {
                "type": "function",
                "function": {
                    "name": skill.id.replace(".", "_"),
                    "description": f"{skill.name}: {skill.description}",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "reason": {
                                "type": "string",
                                "description": "为什么需要调用这个工具"
                            }
                        },
                        "required": ["reason"],
                    },
                },
            }
            tools.append(tool)
        return tools


# 全局单例
skill_registry = SkillRegistry()
