"""教学序 —— 确定性的拓扑排序与前置子图。

## 为什么不用「难度排序」或「章序排序」

学生的时间是有限的，教学顺序必须满足「先学前置」。单纯按章排会漏掉
跨章前置（例如「图的基本概念」依赖「树的基本概念」），按难度排更会把
「很难但必须先学」的节点推到后面。

## 确定性（缺陷 D5 的教训）

同一份输入必须得出**同一份**顺序。``networkx.topological_sort`` 依赖节点
插入顺序，一旦 YAML 里节点换了行序，学生昨天看到的计划今天就变了。
因此这里统一用 ``lexicographical_topological_sort``，并以
(章、难度、id) 作为同层决胜键。
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable

import networkx as nx
from loguru import logger

from src.knowledge_graph.builder import kg_builder

#: 平局键：必须是可比较、长度一致的元组
TieBreak = Callable[[str], tuple]

#: 「构成学习顺序约束」的边类型。
#:
#: 图谱在 2026-10-24 重建后统一用 ``relation: 前置``（中文值）；更早的图用
#: ``relation_type: prerequisite``。两个都认，是因为读旧图/导出数据的脚本还在。
#: ``contains`` / ``related`` / ``applies`` 不构成顺序约束 —— 混进来会凭空造出
#: 依赖（例如「第 3 章包含第 2 章的小节」会被当成「第 3 章要等第 2 章」）。
_PREREQUISITE_RELATIONS = {"前置", "prerequisite", "pre", "requires"}


def is_prerequisite_edge(data: dict) -> bool:
    """这条边是否表示「前置 → 后继」。未标注类型的一律按前置处理。"""
    rel = data.get("relation_type") or data.get("relation")
    if rel is None:
        return True
    return str(rel).strip().lower() in _PREREQUISITE_RELATIONS


__all__ = [
    "prerequisite_subgraph",
    "deterministic_topo_order",
    "default_tie_breaker",
    "is_prerequisite_edge",
    "TieBreak",
]


def _key(node_id: str) -> tuple[str, int, str]:
    node = kg_builder.get_node(node_id)
    if node is None:
        return ("", 99, node_id)
    return (node.chapter, node.difficulty, node.id)


def default_tie_breaker(node_id: str) -> tuple[str, int, str]:
    """默认平局取舍：**章 → 难度 → 节点 id**。

    三级都是确定的：章节与难度来自图谱文件，节点 id 是字符串。
    取不到节点时用 ``("", 99, node_id)`` 兜底（排在最后但仍确定）。

    为什么章排在难度之前：教学序服务于「按章推进」的学习节奏。若难度优先，
    同一份计划会在章之间来回跳（第 1 章 5 星 → 第 7 章 1 星 → 第 2 章 3 星），
    学生拿到的是一份「按难度排序的散点」，不是能照着学的路径。
    """
    return _key(node_id)



def prerequisite_subgraph(node_ids: Iterable[str], *, graph: nx.DiGraph | None = None) -> nx.DiGraph:
    """取 ``node_ids`` 诱导的前置子图。

    边的方向：**前置 → 后继**。因此

    * ``sub.predecessors(nid)`` = nid 的前置（排课时用来「等前置排完再排我」）；
    * ``sub.in_degree(nid)``    = nid 的前置个数。

    ``graph`` 可注入：单测要构造小图验证边界（环、孤立点、非 prerequisite 边），
    不该为了测一个算法去污染全局图谱。

    返回的是**新图**（节点属性照抄），调用方可以放心修改。只保留
    :func:`is_prerequisite_edge` 认作前置的边。
    """
    g = graph if graph is not None else kg_builder.graph
    keep = [n for n in dict.fromkeys(node_ids) if n in g]
    sub = nx.DiGraph()
    for nid in keep:
        sub.add_node(nid, **dict(g.nodes[nid]))
    for u, v, data in g.edges(data=True):
        if u in sub and v in sub and is_prerequisite_edge(data):
            sub.add_edge(u, v, **dict(data))
    return sub


def deterministic_topo_order(
    node_ids: Iterable[str],
    *,
    graph: nx.DiGraph | None = None,
    tie_break: TieBreak | None = None,
) -> list[str]:
    """对 ``node_ids`` 做确定性拓扑排序。

    同层按 ``tie_break``（默认 :func:`default_tie_breaker`）决胜。自己实现 Kahn +
    优先队列而不是直接用 ``nx.topological_sort``：后者的结果依赖**图的节点插入
    顺序**，而调用方的插入顺序常来自 ``set`` 迭代 —— 同一份输入换台机器就变。

    若子图里存在环（数据错误），**不抛错**：把剩余节点按决胜键追加到末尾，
    并记一条 warning。学习方案仍要能生成，但环必须让人看见 —— 藏起来只会
    变成「计划看着正常、其实少了半章」。
    """
    sub = prerequisite_subgraph(node_ids, graph=graph)
    if sub.number_of_nodes() == 0:
        return []

    key = tie_break or _key
    nodes = sorted(sub.nodes())  # 固定遍历顺序，不依赖调用方传入的容器类型
    indegree = {nid: int(sub.in_degree(nid)) for nid in nodes}

    heap: list[tuple[tuple, str]] = [(key(nid), nid) for nid in nodes if indegree[nid] == 0]
    heapq.heapify(heap)

    order: list[str] = []
    while heap:
        _, nid = heapq.heappop(heap)
        order.append(nid)
        for nxt in sorted(sub.successors(nid)):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(heap, (key(nxt), nxt))

    if len(order) < len(nodes):
        done = set(order)
        cyclic = sorted((nid for nid in nodes if nid not in done), key=key)
        logger.warning(
            f"知识图谱存在环，{len(cyclic)} 个节点无法定序，已按决胜键追加末尾：{cyclic[:5]}"
        )
        order.extend(cyclic)

    return order

