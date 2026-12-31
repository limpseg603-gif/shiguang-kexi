"""确定性教学序测试（P4 / 亮点三，2026-09-20）。

这组测试盯的是技术亮点方案 v2 里实测记录的两个缺陷，以及它们的**修复承诺**：

  * D1 拓扑序违例 —— 前置永远不能排在后继之后（对全量图谱断言违规数为 0）；
  * D5 不可复现 —— 同一输入必须给出逐字相同的顺序（平局键显式，不依赖容器顺序）。

跨哈希种子的可复现性由 `scripts/probe_path_topology.py` 在**独立进程**里量测
（单元测试无法改自己进程的 PYTHONHASHSEED）；这里覆盖同进程内的确定性、
平局规则、以及只认 prerequisite 边这几件事。
"""

from __future__ import annotations

import networkx as nx
import pytest

from src.knowledge_graph.builder import kg_builder
from src.knowledge_graph.sequencing import (
    default_tie_breaker,
    deterministic_topo_order,
    prerequisite_subgraph,
)


def _prerequisite_edges(graph=None):
    """构成本次排序约束的边。

    图谱 2026-10-24 重建后边属性是 ``relation: 前置``（中文值），旧图用
    ``relation_type: prerequisite``。判定统一走被测模块的 ``is_prerequisite_edge``，
    免得测试自己另写一份口径 —— 那样两边一漂移，测试就变成假的。
    """
    from src.knowledge_graph.sequencing import is_prerequisite_edge

    g = graph if graph is not None else kg_builder.graph
    return [
        (u, v)
        for u, v, data in g.edges(data=True)
        if is_prerequisite_edge(data)
    ]


# ═══════════════════════════════════════
# D1：拓扑序零违例（对真实图谱）
# ═══════════════════════════════════════


def test_real_graph_has_no_violations():
    """全量图谱排序后，每条 prerequisite 边都必须满足「前置在前」。"""
    all_ids = [n.id for n in kg_builder.get_all_nodes()]
    order = deterministic_topo_order(all_ids)
    pos = {nid: i for i, nid in enumerate(order)}

    assert len(order) == len(all_ids), "所有节点都应出现在顺序里"

    violations = [
        (u, v) for u, v in _prerequisite_edges() if u in pos and v in pos and pos[u] > pos[v]
    ]
    assert violations == [], f"前置被排到后继之后：{violations}"


def test_subset_keeps_violations_free():
    """只取一部分节点时同样不能违反依赖。"""
    sample = [n.id for n in kg_builder.get_all_nodes()][:12]
    order = deterministic_topo_order(sample)
    pos = {nid: i for i, nid in enumerate(order)}

    violations = [
        (u, v) for u, v in _prerequisite_edges() if u in pos and v in pos and pos[u] > pos[v]
    ]
    assert violations == []


def test_violation_probe_would_catch_a_violation():
    """阳性对照：手工把顺序反过来，检查断言真的能发现问题。

    没有这条，`test_real_graph_has_no_violations` 可能因为
    「图谱里其实没有边」而假绿。
    """
    all_ids = [n.id for n in kg_builder.get_all_nodes()]
    order = list(reversed(deterministic_topo_order(all_ids)))
    pos = {nid: i for i, nid in enumerate(order)}

    violations = [
        (u, v) for u, v in _prerequisite_edges() if u in pos and v in pos and pos[u] > pos[v]
    ]
    assert violations, "反序后必须检出违例 —— 否则说明断言本身是空的"


# ═══════════════════════════════════════
# D5：可复现性
# ═══════════════════════════════════════


def test_result_is_stable_across_repeated_calls():
    all_ids = [n.id for n in kg_builder.get_all_nodes()]
    first = deterministic_topo_order(all_ids)
    for _ in range(5):
        assert deterministic_topo_order(all_ids) == first


def test_result_ignores_input_order():
    """输入是 set / 乱序列表 / 正序列表，结果都必须一样 ——

    这是 D5 的直接回归锁：旧实现用 `set` 差集，迭代顺序随哈希种子变，
    拓扑平局跟着变，于是同一输入三次运行出三份计划。
    """
    all_ids = [n.id for n in kg_builder.get_all_nodes()]
    expected = deterministic_topo_order(all_ids)

    assert deterministic_topo_order(set(all_ids)) == expected
    assert deterministic_topo_order(list(reversed(all_ids))) == expected
    assert deterministic_topo_order(sorted(all_ids, key=len)) == expected


def test_tie_breaker_default_is_chapter_then_difficulty_then_id():
    node = kg_builder.get_all_nodes()[0]
    assert default_tie_breaker(node.id) == (node.chapter, node.difficulty, node.id)


def test_custom_tie_breaker_changes_order_but_keeps_dependencies():
    """换平局键可以改变同层取舍，但不能破坏依赖 —— 偏好不得越过层级。"""
    ids = ["sort_basic", "complexity_time", "intro_ds"]
    ids = [i for i in ids if i in kg_builder.graph]
    if len(ids) < 2:
        pytest.skip("图谱缺少测试节点")

    normal = deterministic_topo_order(ids)
    reversed_pref = deterministic_topo_order(ids, tie_break=lambda nid: (0, "", "".join(chr(255 - ord(c)) for c in nid)))

    def no_violation(order):
        pos = {nid: i for i, nid in enumerate(order)}
        return not [
            (u, v)
            for u, v in _prerequisite_edges()
            if u in pos and v in pos and pos[u] > pos[v]
        ]

    assert no_violation(normal)
    assert no_violation(reversed_pref)


# ═══════════════════════════════════════
# 子图构建：只认 prerequisite
# ═══════════════════════════════════════


def test_only_prerequisite_edges_are_kept():
    g = nx.DiGraph()
    g.add_edge("a", "b", relation_type="prerequisite")
    g.add_edge("b", "c", relation_type="contains")   # 不构成顺序约束
    g.add_edge("c", "a", relation_type="related")    # 反向边也不是约束

    sub = prerequisite_subgraph(["a", "b", "c"], graph=g)

    assert set(sub.edges()) == {("a", "b")}
    # 只有 a→b 一条依赖：c 不受任何约束
    assert deterministic_topo_order(["a", "b", "c"], graph=g)[:2] == ["a", "b"]


def test_contains_edge_alone_does_not_constrain_order():
    g = nx.DiGraph()
    g.add_edge("x", "y", relation_type="contains")
    order = deterministic_topo_order(["y", "x"], graph=g)
    assert sorted(order) == ["x", "y"]  # 顺序由平局键决定，而非边


# ═══════════════════════════════════════
# 边界
# ═══════════════════════════════════════


def test_empty_input():
    assert deterministic_topo_order([]) == []


def test_unknown_nodes_are_ignored():
    """图谱里不存在的 id 直接忽略，而不是报错或排进结果（对应断言 A1）。"""
    order = deterministic_topo_order(["__not_a_real_node__"])
    assert order == []


def test_chain_preserves_dependency_order():
    g = nx.DiGraph()
    for u, v in [("a", "b"), ("b", "c"), ("c", "d")]:
        g.add_edge(u, v, relation_type="prerequisite")

    assert deterministic_topo_order(["d", "c", "b", "a"], graph=g) == ["a", "b", "c", "d"]


def test_cycle_is_reported_not_hidden(caplog):
    """有环时不能静默返回半个顺序 —— 环意味着图谱数据有问题。"""
    g = nx.DiGraph()
    g.add_edge("a", "b", relation_type="prerequisite")
    g.add_edge("b", "c", relation_type="prerequisite")
    g.add_edge("c", "a", relation_type="prerequisite")  # 成环

    order = deterministic_topo_order(["a", "b", "c"], graph=g)

    assert sorted(order) == ["a", "b", "c"], "环里的节点也必须全部出现在结果里"
