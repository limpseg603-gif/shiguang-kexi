"""学习单元聚合的测试（2026-09-21，P5）。

盯住四件事：

1. **节点守恒** —— 所有单元覆盖的节点集合必须**等于**缺口集合（不重不漏）。
   这条防的是「某类节点被静默漏掉，学生永远看不到它」。
2. **能不能开始** —— 区分「前置已就绪」与「要先补前置」，并给出要补的章节。
   学生最怕看到「先学 X」而 X 根本没法开始。
3. **确定性** —— 排序与输入顺序无关（同一缺口、打乱顺序，结果必须一样）。
4. **不杜撰** —— 映射库里的章节必须是图谱真章节；课表里没有的课不算命中。
"""

from __future__ import annotations

import pytest
import yaml

from src.knowledge_graph.builder import kg_builder
from src.personalization import study_units as su

# 图谱真实节点：01-绪论 起点 / 02-线性表 / 05-树 / 06-图
INTRO = "intro_algorithm"          # 01-绪论，无前置
LINEAR = "linear_list"             # 02-线性表
TREE = "tree_basic"                # 05-树与二叉树
GRAPH = "graph_basic"              # 06-图


def gap_of(*node_ids: str, weight: float = 1.0) -> list[dict]:
    """按 study_planner 的口径构造缺口明细。"""
    out = []
    for nid in node_ids:
        node = kg_builder.get_node(nid)
        assert node is not None, f"测试用节点不存在：{nid}"
        out.append({
            "node_id": nid,
            "node_name": node.name,
            "chapter": node.chapter,
            "difficulty": node.difficulty,
            "minutes": int(node.estimated_hours * 60),
            "ability_id": "abl",
            "ability_name": "示例能力",
            "weight": weight,
        })
    return out


def prereqs_of(node_id: str) -> list[str]:
    """节点的真实前置 id —— **动态取**，不硬编码（图谱改了测试也不会骗人）。"""
    from src.knowledge_graph.query import kg_query

    return [n.id for n in kg_query.get_prerequisites(node_id)]


def mastered_cross_chapter(*node_ids: str, chapter: str) -> dict[str, float]:
    """把这些节点的**跨章**前置置为已掌握（章内顺序不算阻塞，见 study_units）。

    2026-10-28 补：图谱补回了 ``linear_list → tree_basic``（树需要链式结构
    基础，教材顺序也确实先线性表后树）。原测试假设"树没有前置"，那是在依赖
    一条当时被误写的边；这里改为按真实前置动态置掌握度，不再依赖巧合。
    """
    from src.knowledge_graph.query import kg_query

    out: dict[str, float] = {}
    for nid in node_ids:
        for prereq in kg_query.get_prerequisites(nid):
            if (prereq.chapter or "") != chapter:
                out[prereq.id] = 0.9
    return out


def rows(units) -> list[str]:
    return [u.chapter for u in units]


# ═══════════════════════════════════════
# 聚合与守恒
# ═══════════════════════════════════════


def test_units_cover_gap_without_loss_or_duplication():
    gap = gap_of(INTRO, LINEAR, TREE, GRAPH)
    units = su.units_from_gap(gap)

    covered = sorted(n["node_id"] for u in units for n in u.nodes)
    assert covered == sorted([INTRO, LINEAR, TREE, GRAPH]), "节点必须不重不漏"


def test_units_group_by_chapter():
    gap = gap_of(INTRO, LINEAR, TREE, GRAPH)
    units = su.units_from_gap(gap)

    assert {u.chapter for u in units} == {"01-绪论", "02-线性表", "05-树与二叉树", "06-图"}
    assert all(u.node_count == 1 for u in units)


def test_empty_gap_gives_no_units():
    """没有缺口就不该造出单元 —— 空输入不能产出"看起来有内容"的结果。"""
    assert su.units_from_gap([]) == []


def test_priority_is_weight_times_minutes():
    gap = gap_of(INTRO, LINEAR, weight=2.0)
    units = su.units_from_gap(gap)

    intro = next(u for u in units if u.chapter == "01-绪论")
    node = kg_builder.get_node(INTRO)
    assert intro.priority == pytest.approx(2.0 * int(node.estimated_hours * 60))


# ═══════════════════════════════════════
# 能不能开始
# ═══════════════════════════════════════


def test_chapter_with_all_prerequisites_mastered_is_ready():
    """把该单元节点的**全部前置**置为已掌握 → 它就该是「现在就能开始」。

    前置 id 动态取（不硬编码），否则图谱改了边、测试还会假绿。
    """
    need = prereqs_of(LINEAR)
    assert need, "线性表应当有前置（否则这条测试没意义）"

    units = su.units_from_gap(gap_of(LINEAR), mastery={nid: 0.9 for nid in need})

    assert units[0].ready is True
    assert units[0].missing_chapters == []
    assert "前置已就绪" in units[0].reason


def test_missing_prerequisites_are_reported_as_chapters():
    """前置没掌握 → 不 ready，并指出要补哪些**章节**（比列 15 个节点名有用）。"""
    gap = gap_of(LINEAR)
    units = su.units_from_gap(gap, mastery={})

    unit = units[0]
    assert unit.ready is False
    assert unit.missing_node_count >= 1
    assert "01-绪论" in unit.missing_chapters
    assert "要先补" in unit.reason


def test_intra_unit_dependency_does_not_block_readiness():
    """单元**内部**的依赖不该把整个单元判成「不能开始」（先学单元内靠前的即可）。"""
    # 05-树与二叉树 里 binary_tree 依赖 tree_basic，两者同章
    chapter = "05-树与二叉树"
    gap = gap_of(TREE, "binary_tree")
    units = su.units_from_gap(
        gap, mastery=mastered_cross_chapter(TREE, "binary_tree", chapter=chapter)
    )

    unit = next(u for u in units if u.chapter == chapter)
    # 跨章前置已按真实依赖置为掌握 → 章内那条 binary_tree ← tree_basic 不该卡住它
    assert unit.ready is True, f"不该因为单元内依赖而判定不能开始：{unit.missing_chapters}"


def test_sorting_puts_ready_units_first():
    gap = gap_of(LINEAR, INTRO)
    units = su.units_from_gap(gap, mastery={INTRO: 0.9})

    assert units[0].ready is True


# ═══════════════════════════════════════
# 确定性
# ═══════════════════════════════════════


def test_order_is_independent_of_input_order():
    """打乱输入顺序，结果必须一致 —— 否则界面上的「推荐顺序」会随机变。"""
    ids = [INTRO, LINEAR, TREE, GRAPH]
    forward = [u.chapter for u in su.units_from_gap(gap_of(*ids))]
    backward = [u.chapter for u in su.units_from_gap(gap_of(*reversed(ids)))]
    shuffled = [u.chapter for u in su.units_from_gap(gap_of(GRAPH, INTRO, TREE, LINEAR))]

    assert forward == backward == shuffled


# ═══════════════════════════════════════
# 映射库与课表关系
# ═══════════════════════════════════════


def test_unknown_chapter_in_topics_raises(tmp_path, monkeypatch):
    """映射库写了图谱里不存在的章节 → 直接报错，不静默跳过。"""
    path = tmp_path / "course_topics.yaml"
    path.write_text(yaml.safe_dump({
        "courses": [{"name": "某课", "chapters": ["99-不存在的章"], "basis": "x"}],
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(su, "TOPICS_FILE", path)

    with pytest.raises(su.StudyUnitsError) as exc:
        su.load_course_topics()
    assert "不存在" in str(exc.value)


def test_course_must_exist_in_timetable_to_be_linked():
    """映射库里有《算法设计与分析》，但课表里没有 → **不算命中**。"""
    topics = {"算法设计与分析": {"chapters": ["01-绪论"], "basis": "b"}}
    hit = su.courses_for_chapter("01-绪论", [{"course_name": "别的课"}], topics=topics)
    assert hit == []

    hit2 = su.courses_for_chapter(
        "01-绪论", [{"course_name": "算法设计与分析", "teacher": "符强"}], topics=topics
    )
    assert [c["course_name"] for c in hit2] == ["算法设计与分析"]


def test_none_courses_means_not_checked():
    """``courses=None`` 表示**没读到课表**，与「课表里没有对应课」是两回事。"""
    unit = su.units_from_gap(gap_of(INTRO), courses=None)[0]
    assert unit.courses_checked is False
    assert unit.courses == []

    unit2 = su.units_from_gap(gap_of(INTRO), courses=[])[0]
    assert unit2.courses_checked is True, "空列表 = 查过但课表为空，与 None 含义不同"


def test_real_topics_library_loads():
    """真实映射库必须能加载（章节名都对得上图谱）。"""
    topics = su.load_course_topics()
    assert topics, "映射库不该为空"
    for name, meta in topics.items():
        assert meta["chapters"], f"「{name}」应当有章节（空的就不该列进来）"


def test_group_units_splits_into_two_buckets():
    """一个「能开始」+ 一个「要先补前置」—— 分组必须分得开。

    ⚠️ 构造要**符合真实语义**：已掌握的节点**不在** gap 里（gap = 前置闭包 − 已掌握）。
    把同一个节点同时放进 gap 和 mastery 是自相矛盾的构造，那样测出来的东西没有意义。

    2026-09-23 更新构造：原写法用「树」当 blocked 的例子，靠的是它当时那条
    **反向前置**（图 → 树）。方向按教材修正后「树」没有前置、天然可开始，
    那个假设就过时了。改用「图」当 blocked 的例子（它的前置是树、而树尚未掌握），
    既真实又不依赖任何巧合。

    2026-10-28 再更新：图谱补回 ``linear_list → tree_basic``（真实依赖：
    树要用链式结构），「树天然可开始」也不再成立。这里改为把树的**跨章前置**
    置为已掌握（它们都不在 gap 里，符合 gap = 前置闭包 − 已掌握 的语义），
    于是要测的「树能开始 / 图要先补树」这层分组语义才是干净的。
    """
    gap = gap_of(TREE, GRAPH)
    mastery = mastered_cross_chapter(TREE, chapter="05-树与二叉树")
    grouped = su.group_units(su.units_from_gap(gap, mastery=mastery))

    assert grouped["total"] == 2
    assert grouped["ready_count"] + grouped["blocked_count"] == 2
    assert [u["chapter"] for u in grouped["ready"]] == ["05-树与二叉树"]
    assert [u["chapter"] for u in grouped["blocked"]] == ["06-图"]


def test_textbook_order_tree_before_graph():
    """**教材顺序：先树后图。** 图的前置必须包含树，反向必须不存在。

    2026-09-23 按涵尊「以教材为主」修正（原 YAML 写的是 graph_basic → tree_basic，
    描述「建议先学图的基本概念」）。方向反了会让 P5 给出「学树之前先补图」的**误导**建议，
    而 P4 的教学序看不出问题（它只检查「与依赖是否冲突」，不检查依赖本身是否合理）。
    """
    from src.knowledge_graph.query import kg_query

    assert TREE in {n.id for n in kg_query.get_prerequisites(GRAPH)}, \
        "图的基本概念应当以「树的基本概念」为前置（教材先树后图）"
    assert GRAPH not in {n.id for n in kg_query.get_prerequisites(TREE)}, \
        "「树」不应当依赖「图」—— 树的定义是递归的，不依赖图"
