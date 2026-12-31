"""知识图谱查询 —— 面向教学语义的只读查询。

## 为什么单独一层

``builder`` 只认识「图」，不认识「课」。而教学上有几个专门概念
（前置闭包、可学 frontier、章节进度）需要组装多次图操作才能得到，
且这些组装逻辑会被多处复用（内置技能、学习方案、推荐）。
放在这里，调用方拿到的就是**教学语义**，不必自己拼 networkx。

## 确定性

所有返回列表都按 (章、难度、id) 排序，不用 set 迭代顺序 ——
同一份输入必须得出同一份结果，否则「同一份计划两次生成不一样」，
学生就无法复现自己昨天看到的学习安排。
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

import networkx as nx

from src.knowledge_graph.builder import KGNode, kg_builder

__all__ = ["KnowledgeGraphQuery", "kg_query"]


def _sort_key(node: KGNode) -> tuple[str, int, str]:
    return (node.chapter, node.difficulty, node.id)


class KnowledgeGraphQuery:
    """图谱查询门面。所有方法都容忍「节点不存在」，返回空结果而不抛错。"""

    def __init__(self, builder=None) -> None:
        self._builder = builder if builder is not None else kg_builder

    # ── 内部 ──

    def _graph(self) -> nx.DiGraph:
        return self._builder.graph

    def _nodes_of(self, ids: Iterable[str]) -> list[KGNode]:
        out = [self._builder.get_node(i) for i in ids]
        return sorted([n for n in out if n is not None], key=_sort_key)

    def _nodes_in_order(self, ids: Iterable[str]) -> list[KGNode]:
        """按传入顺序取节点 —— **不做二次排序**。

        拓扑序是"先修约束"的表达，一旦按 (章, 难度) 重排就会把前置排到后继之后
        （缺陷 D1 的成因）。凡是"顺序本身有语义"的调用都必须走这里。
        """
        out: list[KGNode] = []
        for nid in ids:
            node = self._builder.get_node(nid)
            if node is not None:
                out.append(node)
        return out

    # ── 前置关系 ──

    def get_prerequisites(self, node_id: str) -> list[KGNode]:
        """**直接**前置知识点（不含传递闭包）。"""
        g = self._graph()
        if node_id not in g:
            return []
        return self._nodes_of(g.predecessors(node_id))

    def get_successors(self, node_id: str) -> list[KGNode]:
        """**直接**后继知识点。"""
        g = self._graph()
        if node_id not in g:
            return []
        return self._nodes_of(g.successors(node_id))

    def get_ancestors(self, node_id: str) -> list[KGNode]:
        """传递前置闭包（不含自身）。"""
        g = self._graph()
        if node_id not in g:
            return []
        return self._nodes_of(nx.ancestors(g, node_id))

    # ── 学习路径 ──

    def get_learning_path(self, mastered: set[str], node_id: str) -> list[KGNode]:
        """到目标知识点的学习路径：前置闭包 + 目标，按教学序排列，去掉已掌握。

        ``mastered`` 里的知识点不再出现在路径中 —— 已经会的东西不该占课时。
        """
        g = self._graph()
        if node_id not in g:
            return []
        scope = set(nx.ancestors(g, node_id)) | {node_id}
        scope -= set(mastered or set())
        order = self._topo_order(scope)
        return self._nodes_in_order(order)

    def get_next_to_learn(
        self, mastered: set[str], limit: int = 5
    ) -> list[KGNode]:
        """「现在就能学」的 frontier：前置已全部掌握、自己还没掌握。

        这是学生最常问的「我下一步学什么」的确定性答案 ——
        不调大模型，因此可复现、零额度。
        """
        g = self._graph()
        done = set(mastered or set())
        ready = [
            nid
            for nid in g.nodes
            if nid not in done and set(g.predecessors(nid)) <= done
        ]
        return self._nodes_of(ready)[: max(0, int(limit))]

    def get_related(self, node_id: str) -> list[tuple[KGNode, str]]:
        """相关知识点（前后都算），返回 ``(节点, 关系)`` 便于序列化。"""
        g = self._graph()
        if node_id not in g:
            return []
        out: list[tuple[KGNode, str]] = []
        for src in g.predecessors(node_id):
            node = self._builder.get_node(src)
            if node is not None:
                out.append((node, "前置"))
        for dst in g.successors(node_id):
            node = self._builder.get_node(dst)
            if node is not None:
                out.append((node, "后继"))
        out.sort(key=lambda pair: _sort_key(pair[0]))
        return out

    # ── 进度与传播 ──

    def get_chapter_progress(self, mastered: set[str]) -> dict[str, Any]:
        """按章节统计掌握进度。

        返回 ``{chapter: {"total", "mastered", "ratio", "next"}}``；
        ``next`` 是该章内「前置已满足」的下一知识点名（没有则为空串），
        这样界面不必再做一次推断就能给出「接着学什么」。
        """
        g = self._graph()
        done = set(mastered or set())
        chapters: dict[str, dict[str, Any]] = {}
        for node in self._builder.get_all_nodes():
            bucket = chapters.setdefault(
                node.chapter or "(未分章)", {"total": 0, "mastered": 0, "ratio": 0.0, "next": ""}
            )
            bucket["total"] += 1
            if node.id in done:
                bucket["mastered"] += 1
            elif not bucket["next"] and set(g.predecessors(node.id)) <= done:
                bucket["next"] = node.name
        for bucket in chapters.values():
            total = bucket["total"] or 1
            bucket["ratio"] = round(bucket["mastered"] / total, 4)
        return chapters

    def propagate_mastery(self, mastery: dict[str, float]) -> dict[str, float]:
        """把「已掌握」沿前置边向下游传播出**下界**估计。

        语义：若 A 已掌握且 A 是 B 的前置，则 B 至少有「A 的掌握度 × 衰减」
        的基础（相邻知识点通常共享技能）。衰减随层数指数下降，
        因此不会把深链末端的未知知识点虚报成已掌握。

        ``mastery`` 不被修改；返回新的完整映射（未出现的知识点补 0）。
        """
        g = self._graph()
        out: dict[str, float] = {nid: float(v or 0.0) for nid, v in (mastery or {}).items()}
        decay = 0.3
        for nid in g.nodes:
            base = out.get(nid, 0.0)
            if base <= 0:
                continue
            for depth, desc in enumerate(nx.descendants(g, nid), start=1):
                if desc in (mastery or {}):
                    continue  # 有实测值的不覆盖
                value = base * (decay ** depth)
                out[desc] = max(out.get(desc, 0.0), round(value, 4))
        return out

    # ── 排序（供 sequencing 复用，避免两处各写一套）──

    def _topo_order(self, scope: Iterable[str]) -> list[str]:
        g = self._graph()
        sub = g.subgraph([n for n in scope if n in g])
        if sub.number_of_nodes() == 0:
            return []
        # 确定性：同一层按 (章、难度、id) 出队，而不是 networkx 的插入序
        def key(nid: str):
            node = self._builder.get_node(nid)
            return _sort_key(node) if node else ("", 99, nid)

        return list(nx.lexicographical_topological_sort(sub, key=key))


#: 全局单例
kg_query = KnowledgeGraphQuery()
