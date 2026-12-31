"""目标锚定测试（P4 / 亮点三 S1，2026-09-20）。

盯住三件事：
  * **不杜撰节点**（断言 A1）—— 画像引用图谱里不存在的章节/标签/节点时必须报错，
    不能静默少排。静默少排是最坏的结果：学生会以为自己学完了。
  * **不硬猜目标** —— 没匹配上就返回候选清单，不能随便挑一个。
  * **确定性** —— 同一句话永远给出同一个目标；评分键里不能有 set/dict 迭代顺序。
"""

from __future__ import annotations

import pytest

from src.knowledge_graph.builder import kg_builder
from src.personalization import goal_anchor as ga


@pytest.fixture()
def tmp_goals(tmp_path, monkeypatch):
    """把画像目录指向临时目录（绝不改动 data/goals 下的真实画像）。"""
    d = tmp_path / "goals"
    d.mkdir()
    monkeypatch.setattr(ga, "goal_dir", lambda: d)
    return d


def write_goal(directory, name: str, body: str):
    (directory / name).write_text(body, encoding="utf-8")


# ═══════════════════════════════════════
# 真实画像库
# ═══════════════════════════════════════


def test_real_profiles_load_and_have_no_fabricated_nodes():
    """A1：画像里的每个节点都必须真实存在于图谱。"""
    profiles = ga.load_profiles()
    assert profiles, "data/goals 下应当有画像"

    known = {n.id for n in kg_builder.get_all_nodes()}
    for profile in profiles:
        unknown = [nid for nid in profile.node_ids if nid not in known]
        assert unknown == [], f"画像 {profile.id} 引用了不存在的节点：{unknown}"
        assert profile.node_ids, f"画像 {profile.id} 没有任何节点"


def test_real_profiles_cover_expected_scope():
    """三个画像的覆盖范围应呈「全册 ⊇ 主干」的关系 —— 这正是取舍的表达。"""
    by_id = {p.id: p for p in ga.load_profiles()}
    if {"ds_algo_final", "ds_algo_core"} <= set(by_id):
        final = set(by_id["ds_algo_final"].node_ids)
        core = set(by_id["ds_algo_core"].node_ids)
        assert core.issubset(final), "主干画像应当是全册的子集"
        assert len(core) < len(final), "主干应当确实少于全册（否则这个取舍没有意义）"

    for profile in ga.load_profiles():
        assert profile.total_hours > 0


def test_weight_of_takes_max_not_sum():
    """同一节点被多个能力项覆盖时取最大权重 —— 求和会变成「被提及次数」。"""
    profile = ga.get_profile("ds_algo_core")
    if profile is None:
        pytest.skip("缺少 ds_algo_core 画像")

    for nid in profile.node_ids:
        covered = [a.weight for a in profile.abilities if nid in a.node_ids]
        assert profile.weight_of(nid) == max(covered)


def test_ability_of_is_deterministic_on_tie():
    """权重相同时归属按 id 字典序，不随哈希种子变。"""
    profile = ga.get_profile("ds_algo_core")
    if profile is None:
        pytest.skip("缺少 ds_algo_core 画像")
    for nid in profile.node_ids:
        first = profile.ability_of(nid)
        for _ in range(3):
            assert profile.ability_of(nid).id == first.id


# ═══════════════════════════════════════
# 匹配
# ═══════════════════════════════════════


def test_match_by_keyword():
    match = ga.match_goal("我这学期要把数据结构期末考好")
    assert match.matched_by == "keyword"
    assert match.profile is not None
    assert match.matched_keyword


def test_match_specific_keyword_wins_over_generic():
    """「算法设计与分析」必须命中算法画像，而不是被更泛的「算法」带到别处。"""
    match = ga.match_goal("我在学算法设计与分析")
    assert match.profile is not None
    assert match.profile.id == "ds_algo_algorithms"


def test_match_by_explicit_id():
    match = ga.match_goal("", goal_id="ds_algo_core")
    assert match.matched_by == "exact_id"
    assert match.profile is not None and match.profile.id == "ds_algo_core"


def test_unknown_id_does_not_fall_back_to_guessing():
    match = ga.match_goal("", goal_id="__no_such_goal__")
    assert match.ok is False
    assert match.candidates, "必须把候选清单给出去，让学生自己选"


def test_no_match_returns_candidates_not_a_guess():
    match = ga.match_goal("我想学做饭")
    assert match.ok is False
    assert match.matched_by == "none"
    assert len(match.candidates) == len(ga.load_profiles())
    assert not match.note == ""


def test_empty_text_returns_candidates():
    match = ga.match_goal("   ")
    assert match.ok is False
    assert match.candidates


def test_matching_is_deterministic():
    text = "数据结构期末复习"
    first = ga.match_goal(text)
    for _ in range(5):
        again = ga.match_goal(text)
        assert again.profile is not None and first.profile is not None
        assert again.profile.id == first.profile.id
        assert again.matched_keyword == first.matched_keyword


def test_ambiguous_keyword_is_reported(tmp_goals):
    """两个画像命中同一关键词时，要如实提示歧义（仍然确定性地选一个）。"""
    for goal_id in ("a", "b"):
        write_goal(
            tmp_goals,
            f"{goal_id}.yaml",
            f"""
id: {goal_id}
name: 目标 {goal_id}
keywords: ["期末"]
abilities:
  - id: one
    weight: 1.0
    chapters: ["01-绪论"]
""",
        )

    match = ga.match_goal("期末要考试了")
    assert match.profile is not None
    assert match.profile.id == "a", "平局按 id 字典序"
    assert match.ambiguous_with == ["b"]
    assert "歧义" in match.note or "同时指向" in match.note


# ═══════════════════════════════════════
# 校验：不杜撰（A1 的强制面）
# ═══════════════════════════════════════


def test_unknown_chapter_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "bad_chapter.yaml",
        """
id: bad_chapter
name: 坏画像
abilities:
  - id: x
    weight: 1.0
    chapters: ["99-不存在的章节"]
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="不存在的章节"):
        ga.load_profiles()


def test_unknown_tag_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "bad_tag.yaml",
        """
id: bad_tag
name: 坏画像
abilities:
  - id: x
    weight: 1.0
    tags: ["不存在的标签"]
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="不存在的标签"):
        ga.load_profiles()


def test_unknown_node_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "bad_node.yaml",
        """
id: bad_node
name: 坏画像
abilities:
  - id: x
    weight: 1.0
    nodes: ["__made_up_node__"]
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="不存在的节点"):
        ga.load_profiles()


def test_ability_without_any_node_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "empty_ability.yaml",
        """
id: empty_ability
name: 空能力项
abilities:
  - id: x
    weight: 1.0
    chapters: []
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="没有解析出任何节点"):
        ga.load_profiles()


def test_missing_required_field_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "no_name.yaml",
        """
id: no_name
abilities:
  - id: x
    weight: 1.0
    chapters: ["01-绪论"]
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="缺少必填字段"):
        ga.load_profiles()


def test_duplicate_ability_id_raises(tmp_goals):
    write_goal(
        tmp_goals,
        "dup.yaml",
        """
id: dup
name: 重复能力项
abilities:
  - id: same
    weight: 1.0
    chapters: ["01-绪论"]
  - id: same
    weight: 1.0
    chapters: ["02-线性表"]
""",
    )
    with pytest.raises(ga.GoalAnchorError, match="id 重复"):
        ga.load_profiles()


def test_duplicate_profile_id_raises(tmp_goals):
    body = """
id: same_profile
name: 同名画像
abilities:
  - id: x
    weight: 1.0
    chapters: ["01-绪论"]
"""
    write_goal(tmp_goals, "one.yaml", body)
    write_goal(tmp_goals, "two.yaml", body)
    with pytest.raises(ga.GoalAnchorError, match="画像 id 重复"):
        ga.load_profiles()


def test_missing_directory_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(ga, "goal_dir", lambda: tmp_path / "not-there")
    assert ga.load_profiles() == []


def test_non_strict_mode_collects_but_does_not_raise(tmp_goals):
    """strict=False 用于「诊断模式」：跳过坏的，但不隐瞒。"""
    write_goal(
        tmp_goals,
        "bad.yaml",
        """
id: bad
name: 坏画像
abilities:
  - id: x
    weight: 1.0
    chapters: ["99-不存在"]
""",
    )
    write_goal(
        tmp_goals,
        "good.yaml",
        """
id: good
name: 好画像
abilities:
  - id: x
    weight: 1.0
    chapters: ["01-绪论"]
""",
    )
    profiles = ga.load_profiles(strict=False)
    assert [p.id for p in profiles] == ["good"]


def test_profile_to_dict_shape():
    profile = ga.load_profiles()[0]
    payload = profile.to_dict()
    for key in ("id", "name", "description", "node_count", "total_hours", "abilities"):
        assert key in payload
    assert payload["node_count"] == len(profile.node_ids)
