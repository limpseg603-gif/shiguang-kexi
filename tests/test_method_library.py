"""学习方法库的测试（2026-09-21，P6）。

盯住四件事：

1. **坏条目必须报错** —— 尤其是 ``applies_when`` 里拼错的字段名。拼成 ``need_memory``
   会让那条条件**永远不生效**（不报错、不影响运行，只是这条方法再也匹配不上），
   这正是本项目明令禁止的那种「静默失效」。
2. **必要条件 vs 加分项** —— ``chapters`` / 难度区间 / ``needs_*`` 不满足要**排除**；
   ``tags_any`` 只是优先场景，不命中不排除。
3. **宁缺毋滥** —— 没有契合的方法时返回空，而不是硬塞一条「通用方法」。
4. **确定性** —— 排序与输入顺序无关。
"""

from __future__ import annotations

import pytest

from src.personalization import method_library as ml

MINI = """
version: 1
kind: memory
label: 记忆类
methods:
  - id: only_for_decay
    name: 只给会忘的
    summary: 摘要
    steps: ["做法一"]
    applies_when:
      needs_memory: true
    why: 说明
  - id: only_graph
    name: 只给图这一章
    summary: 摘要
    steps: ["做法一"]
    applies_when:
      difficulty_min: 1
      difficulty_max: 5
      chapters: ["06-图"]
    why: 说明
"""


@pytest.fixture()
def mini(tmp_path, monkeypatch):
    d = tmp_path / "methods"
    d.mkdir()
    (d / "m.yaml").write_text(MINI, encoding="utf-8")
    monkeypatch.setattr(ml, "METHODS_DIR", d)
    return d


def write(tmp_path, body: str):
    d = tmp_path / "bad"
    d.mkdir(exist_ok=True)
    (d / "bad.yaml").write_text(body, encoding="utf-8")
    return d


# ═══════════════════════════════════════
# 真实库
# ═══════════════════════════════════════


def test_real_library_loads():
    methods = ml.load_methods()
    assert methods, "真实方法库不该为空"
    assert {m.kind for m in methods} <= set(ml.VALID_KINDS)
    # 方法 id 必须唯一（合并多个文件后仍唯一）
    assert len({m.id for m in methods}) == len(methods)


def test_describe_methods_groups_by_kind():
    d = ml.describe_methods()
    assert d["count"] > 0
    assert set(d["kinds"]) <= set(ml.VALID_KINDS)


# ═══════════════════════════════════════
# 校验：坏条目必须报错
# ═══════════════════════════════════════


def test_unknown_condition_field_raises(tmp_path):
    """拼错的字段名必须报错 —— 否则那条条件静默失效。"""
    d = write(tmp_path, """
version: 1
kind: memory
methods:
  - id: typo
    name: n
    summary: s
    steps: ["a"]
    applies_when:
      need_memory: true
    why: w
""")
    with pytest.raises(ml.MethodLibraryError) as exc:
        ml.load_methods(d)
    assert "need_memory" in str(exc.value)
    assert "未知字段" in str(exc.value)


def test_bad_kind_raises(tmp_path):
    d = write(tmp_path, """
version: 1
kind: 随便写的类别
methods:
  - id: x
    name: n
    summary: s
    steps: ["a"]
    applies_when: {difficulty_min: 1}
    why: w
""")
    with pytest.raises(ml.MethodLibraryError):
        ml.load_methods(d)


def test_missing_fields_and_empty_steps_raise(tmp_path):
    for body in (
        "version: 1\nkind: memory\nmethods:\n  - id: x\n    name: n\n    summary: s\n"
        "    steps: ['a']\n    applies_when: {difficulty_min: 1}\n",          # 缺 why
        "version: 1\nkind: memory\nmethods:\n  - id: x\n    name: n\n    summary: s\n"
        "    steps: []\n    applies_when: {difficulty_min: 1}\n    why: w\n",  # steps 空
    ):
        with pytest.raises(ml.MethodLibraryError):
            ml.load_methods(write(tmp_path, body))


def test_reversed_difficulty_range_raises(tmp_path):
    d = write(tmp_path, """
version: 1
kind: memory
methods:
  - id: x
    name: n
    summary: s
    steps: ["a"]
    applies_when:
      difficulty_min: 5
      difficulty_max: 1
    why: w
""")
    with pytest.raises(ml.MethodLibraryError) as exc:
        ml.load_methods(d)
    assert "难度区间反了" in str(exc.value)


def test_duplicate_id_raises(tmp_path):
    d = write(tmp_path, """
version: 1
kind: memory
methods:
  - id: same
    name: n
    summary: s
    steps: ["a"]
    applies_when: {difficulty_min: 1}
    why: w
  - id: same
    name: n2
    summary: s2
    steps: ["b"]
    applies_when: {difficulty_min: 1}
    why: w2
""")
    with pytest.raises(ml.MethodLibraryError) as exc:
        ml.load_methods(d)
    assert "重复" in str(exc.value)


# ═══════════════════════════════════════
# 匹配语义
# ═══════════════════════════════════════


def test_required_condition_excludes(mini):
    """``needs_memory`` 是**必要条件**：单元不需要抗遗忘时，这条方法要被排除。"""
    hits = ml.match(
        {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 600,
         "tags": [], "has_decaying": False},
        methods=ml.load_methods(),
    )
    assert [h.method.id for h in hits] == ["only_graph"]


def test_required_condition_met_passes(mini):
    hits = ml.match(
        {"chapter": "01-绪论", "avg_difficulty": 2.0, "total_minutes": 300,
         "tags": [], "has_decaying": True},
        methods=ml.load_methods(),
    )
    assert [h.method.id for h in hits] == ["only_for_decay"]


def test_tags_are_bonus_not_required(tmp_path, monkeypatch):
    """``tags_any`` 是加分项：命中加分、不命中也不排除 —— 用两组对照证明。

    ⚠️ 对照必须让**其它条件已给出足够分数**，否则标签就成了唯一的区分条件、
    分数不够自然被阈值挡掉，那样测不出「加分项」语义。
    """
    body = """
version: 1
kind: understanding
methods:
  - id: tagged
    name: 带标签的
    summary: s
    steps: ["a"]
    applies_when:
      difficulty_min: 1
      difficulty_max: 5
      chapters: ["06-图"]
      tags_any: {tags}
    why: w
"""

    def load(name: str, tags: str):
        d = tmp_path / name
        d.mkdir()
        (d / "m.yaml").write_text(body.format(tags=tags), encoding="utf-8")
        return ml.load_methods(d)

    feats = {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 300,
             "tags": ["图"], "has_decaying": False}

    miss = ml.match(feats, methods=load("a", '["不存在的标签"]'))
    hit = ml.match(feats, methods=load("b", '["图"]'))

    assert [h.method.id for h in miss] == ["tagged"], "标签不命中不该排除整条方法"
    assert not any("标签命中" in m for m in miss[0].matched)
    assert [h.method.id for h in hit] == ["tagged"]
    assert any("标签命中" in m for m in hit[0].matched)
    assert hit[0].score > miss[0].score, "命中标签应当加分"


def test_method_without_any_condition_is_not_recommended(tmp_path, monkeypatch):
    """一条条件都没写 → 说不出「为什么推荐你」→ 不出。"""
    d = tmp_path / "m3"
    d.mkdir()
    (d / "m.yaml").write_text("""
version: 1
kind: understanding
methods:
  - id: blanket
    name: 万能方法
    summary: s
    steps: ["a"]
    applies_when: {}
    why: w
""", encoding="utf-8")
    monkeypatch.setattr(ml, "METHODS_DIR", d)

    hits = ml.match(
        {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 300,
         "tags": [], "has_decaying": True},
        methods=ml.load_methods(),
    )
    assert hits == [], "无条件的方法不该被推荐（宁缺毋滥）"


def test_match_is_deterministic(mini):
    """同一输入多次调用结果一致（分数降序 → id 升序）。"""
    feats = {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 900,
             "tags": [], "has_decaying": True}
    methods = ml.load_methods()
    first = [h.method.id for h in ml.match(feats, methods=methods)]
    for _ in range(3):
        assert [h.method.id for h in ml.match(feats, methods=methods)] == first


def test_match_respects_limit(mini):
    hits = ml.match(
        {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 900,
         "tags": [], "has_decaying": True},
        methods=ml.load_methods(), limit=1,
    )
    assert len(hits) == 1


def test_reason_mentions_what_matched(mini):
    hits = ml.match(
        {"chapter": "06-图", "avg_difficulty": 3.0, "total_minutes": 600,
         "tags": [], "has_decaying": False},
        methods=ml.load_methods(),
    )
    assert "06-图" in hits[0].reason
    assert hits[0].matched
