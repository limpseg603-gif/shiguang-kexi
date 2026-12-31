"""知识图谱数据层的完整性测试（2026-09-23）。

盯住四件事：

1. **声明数 == 边数（防静默覆盖）** —— networkx 的 ``add_edge`` 对同一
   ``(source, target)`` 是**覆盖**而不是并行。YAML 里一旦出现同向重复，
   后加的那条会**静默吃掉**先加的，而且**不报错、不降级、日志也正常**。
   实测已经发生过两次（都不是我造的，是数据本身）：
     * ``dp → shortest_path``：``applies`` 段在后，吃掉了 ``prerequisite``
       → 「最短路径」静默失去「动态规划」这个前置；
     * ``tree_basic → graph_basic``：``related`` 段在后，差点吃掉
       我要写入的 ``prerequisite``（写入前手工核对才发现）。
   所以这条不变量必须有自动化闸门 —— 靠人核对是靠不住的。

2. **元数据与实际一致** —— ``total_nodes`` / ``total_relations`` 是给人读的。
   本次修正前写着 55 / 62，实际 48 / 61（条目）/ 59（边）。数字对不上时，
   读的人会以为「有节点丢了」，反而掩盖真正的丢失。

3. **无悬空引用** —— 关系的 source/target 必须是真实存在的节点 id。
   写错一个字母的后果不是报错，而是**那条边消失**（networkx 会为未知端点
   自动建一个空节点），依赖判断随之失准。

4. **依赖图无环** —— ``prerequisite`` 子图必须是有向无环图。
   成环会让教学序退化（``sequencing`` 只能把环里的节点追加到末尾）。
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import networkx as nx
import pytest
import yaml

from src.config import settings
from src.knowledge_graph.builder import kg_builder

GRAPH_YAML = settings.data_dir / "knowledge" / "knowledge_graph.yaml"

#: 真实节点（多处用例共用）
TREE = "tree_basic"
GRAPH = "graph_basic"
DP = "dp"
SHORTEST = "shortest_path"


def _declared_edges(doc: dict) -> list[tuple[str, str]]:
    """从 YAML 里取全部关系声明，归一化成 (source, target)。

    v1 用 ``relations`` + ``source/target``，v2 用 ``edges`` + ``from/to``，
    两个都认 —— 数据格式迁移不该让完整性闸门失效。
    """
    rows = doc.get("relations") or doc.get("edges") or []
    return [
        (str(r.get("source") or r.get("from")), str(r.get("target") or r.get("to")))
        for r in rows
        if isinstance(r, dict)
    ]


@pytest.fixture(scope="module")
def declared() -> dict:
    """YAML 里**声明**的原始数据（未经 builder 处理）。"""
    return yaml.safe_load(GRAPH_YAML.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def numbered() -> None:
    """触发图谱懒加载 —— 直接访问 ``kg_builder.graph`` 会拿到**空图且不报错**。"""
    kg_builder.get_all_nodes()


# ═══════════════════════════════════════
# 1. 声明数 == 边数（防静默覆盖）
# ═══════════════════════════════════════


def test_no_duplicate_relation_declarations(declared):
    """同向重复会让**后加者覆盖先加者** —— 先加的那条静默消失。"""
    pairs = Counter(_declared_edges(declared))
    dup = {f"{s} → {t}": n for (s, t), n in pairs.items() if n > 1}

    assert not dup, (
        f"YAML 里有同向重复的关系声明 {dup} —— 加载时后者会静默覆盖前者。"
        "同一对节点若要表达多种语义，请合并为一条并把次要语义写进 description。"
    )


def test_graph_edge_count_equals_declarations(declared, numbered):
    """加载后的边数必须**等于**声明的唯一有序对数 —— 不等就说明有边被吃掉了。"""
    expected = len(set(_declared_edges(declared)))
    actual = kg_builder.graph.number_of_edges()

    assert actual == expected, (
        f"图里 {actual} 条边，但 YAML 声明了 {expected} 个唯一有序对 —— "
        "差额就是被覆盖掉的边"
    )


def test_metadata_matches_actual(declared, numbered):
    """诊断口给出的节点/边数必须与实际一致（它们长期没人维护）。

    v1 数据文件里带 ``total_nodes``/``total_relations`` 元数据；v2 迁移后
    元数据挪到 ``kg_builder.stats()``（单一来源），这里改锁 stats 与图、
    与声明数三方一致。
    """
    stats = kg_builder.stats()
    assert stats["nodes"] == len(declared["nodes"])
    assert stats["nodes"] == kg_builder.graph.number_of_nodes()
    assert stats["edges"] == len(_declared_edges(declared))
    assert stats["edges"] == kg_builder.graph.number_of_edges()


# ═══════════════════════════════════════
# 2. 无悬空引用 / 无环
# ═══════════════════════════════════════


def test_relations_reference_existing_nodes(declared):
    """悬空引用的后果不是报错，而是那条边消失 + 多一个空节点。"""
    ids = {n["id"] for n in declared["nodes"]}
    dangling = [
        (s, t) for (s, t) in _declared_edges(declared)
        if s not in ids or t not in ids
    ]

    assert not dangling, f"关系引用了不存在的节点：{dangling}"


def test_prerequisite_subgraph_is_acyclic(numbered):
    """依赖成环 → 教学序退化（环里的节点只能追加到末尾，顺序失去意义）。"""
    dag = nx.DiGraph()
    dag.add_nodes_from(n.id for n in kg_builder.get_all_nodes())
    for u, v, data in kg_builder.graph.edges(data=True):
        if data.get("relation_type") == "prerequisite":
            dag.add_edge(u, v)

    cycles = list(nx.simple_cycles(dag))
    assert not cycles, f"前置依赖成环：{cycles[:3]}"


# ═══════════════════════════════════════
# 冲突取舍：依赖关系必须胜过展示关系
# ═══════════════════════════════════════

_KG_TEMPLATE = """\
version: "1.0"
subject: "测试图谱"
total_nodes: 2
total_relations: 2
nodes:
  - id: "a"
    name: "A"
    description: "d"
    difficulty: 1
    chapter: "01-章"
    tags: []
    estimated_hours: 1.0
  - id: "b"
    name: "B"
    description: "d"
    difficulty: 1
    chapter: "02-章"
    tags: []
    estimated_hours: 1.0
relations:
"""


def _build(tmp_path, relations_yaml: str):
    from src.knowledge_graph.builder import KnowledgeGraphBuilder

    yml = tmp_path / "kg.yaml"
    yml.write_text(_KG_TEMPLATE + relations_yaml, encoding="utf-8")
    b = KnowledgeGraphBuilder(yaml_path=yml)
    b.load()
    return b


def test_prerequisite_wins_when_declared_last(tmp_path):
    """``applies`` 在前、``prerequisite`` 在后 → **prerequisite 胜出**。

    这正是 ``dp → shortest_path`` 那条边的形态（数据里写反了，靠这条优先级兜住）。
    """
    b = _build(tmp_path, """\
  - source: "a"
    target: "b"
    relation_type: "applies"
    description: "工程上用到"
  - source: "a"
    target: "b"
    relation_type: "prerequisite"
    description: "必须先学"
""")

    assert b.graph.get_edge_data("a", "b")["relation_type"] == "prerequisite"
    assert b._overwritten_relations, "冲突必须留痕，不能静默"


def test_prerequisite_wins_when_declared_first(tmp_path):
    """``prerequisite`` 在前、``related`` 在后 → **仍是 prerequisite 胜出**。

    旧行为是「后者无条件胜出」，于是把展示关系写在后面就能**无声地抹掉一条依赖**。
    这条用例就是防那个。
    """
    b = _build(tmp_path, """\
  - source: "a"
    target: "b"
    relation_type: "prerequisite"
    description: "必须先学"
  - source: "a"
    target: "b"
    relation_type: "related"
    description: "顺带相关"
""")

    assert b.graph.get_edge_data("a", "b")["relation_type"] == "prerequisite"


def test_same_type_duplicate_keeps_first(tmp_path):
    """同类型重复 → 保留先声明的，并留痕（不静默）。"""
    b = _build(tmp_path, """\
  - source: "a"
    target: "b"
    relation_type: "related"
    description: "第一条"
  - source: "a"
    target: "b"
    relation_type: "related"
    description: "第二条"
""")

    assert b.graph.get_edge_data("a", "b")["description"] == "第一条"
    assert b._overwritten_relations


# ═══════════════════════════════════════
# 3. 两处已修数据的回归钉
# ═══════════════════════════════════════


def test_dp_prerequisite_survived_applies(numbered):
    """``dp → shortest_path`` 必须是 **prerequisite**（Floyd 是 DP）。

    2026-09-23 修正：YAML 里这条被声明了两次（prerequisite 与 applies），
    applies 段在后把它覆盖掉 → 图里只剩 applies →「最短路径」静默失去动态规划前置。
    这里钉住「prerequisite 胜出」。
    """
    data = kg_builder.graph.get_edge_data(DP, SHORTEST)

    assert data is not None, "dp → shortest_path 这条边整个不见了"
    assert data.get("relation_type") == "prerequisite", (
        f"这条边应当是 prerequisite，实际是 {data.get('relation_type')} —— "
        "applies 又把它覆盖了？"
    )


def test_textbook_order_is_tree_then_graph(numbered):
    """教材顺序（严蔚敏：第 6 章树 / 第 7 章图）—— 先树后图。"""
    prereqs_of_graph = {
        u for u, v, d in kg_builder.graph.edges(data=True)
        if v == GRAPH and d.get("relation_type") == "prerequisite"
    }
    prereqs_of_tree = {
        u for u, v, d in kg_builder.graph.edges(data=True)
        if v == TREE and d.get("relation_type") == "prerequisite"
    }

    assert TREE in prereqs_of_graph, "图的基本概念应当以树为前置"
    assert GRAPH not in prereqs_of_tree, "树不应当以图为前置（方向与教材相反）"
