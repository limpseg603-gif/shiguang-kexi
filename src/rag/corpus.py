"""教学语料卡片 —— 从知识图谱导出的可核对文本块。

## 为什么单独成模块

这些卡片原来只活在 ``scripts/build_rag_corpus.py`` 里，于是**只有那个脚本能建库**；
而 ``VectorStore.ensure_index()`` 在换嵌入模型后需要**自己重建索引**
（换模型 = 换维度，旧向量一条都不能用）。脚本 import 不了自己的调用方，
所以把卡片生成上收到 ``src/`` 这一层，脚本与 store 共用同一份实现。

## 纪律（沿用原脚本）

* **不编造内容**：每个字段都来自 ``data/knowledge/knowledge_graph.yaml``，
  没有「我估计这段讲义大概讲什么」这类生成内容。
* 一张卡片 = 一个知识点，``metadata.source = kg_<node_id>``、``chunk_index = 0``，
  重复写入会用相同 id 撞车（幂等由调用方负责）。
"""

from __future__ import annotations

from typing import Any

from src.knowledge_graph.builder import kg_builder
from src.knowledge_graph.query import kg_query

__all__ = ["build_cards", "card_for"]


def card_for(node) -> dict[str, Any]:
    """单个知识点 → 一张卡片（纯函数，便于单测）。"""
    prereqs = [n.name for n in kg_query.get_prerequisites(node.id)]
    nexts = [n.name for n in kg_query.get_successors(node.id)]
    siblings = [
        n.name for n in kg_builder.get_all_nodes()
        if n.chapter == node.chapter and n.id != node.id
    ]

    lines = [
        f"【{node.name}】",
        f"所属章节：{node.chapter}",
        f"难度：{node.difficulty}/5　建议学时：{node.estimated_hours} 小时",
    ]
    if prereqs:
        lines.append("前置知识点：" + "、".join(prereqs))
    else:
        lines.append("前置知识点：无（本课程起点）")
    if nexts:
        lines.append("后续知识点：" + "、".join(nexts))
    if siblings:
        lines.append("同章内容：" + "、".join(siblings))
    lines.append(
        f"复习要点：先确认「{node.name}」的定义与适用场景，"
        f"再对照同章内容区分易混概念，最后按后续知识点检查它在本课程中的用法。"
    )
    return {
        "content": "\n".join(lines),
        "metadata": {
            "source": f"kg_{node.id}",
            "chunk_index": 0,
            "chapter": node.chapter,
            "node_id": node.id,
            "node_name": node.name,
            "difficulty": node.difficulty,
        },
    }


def build_cards() -> list[dict[str, Any]]:
    """整张图谱 → 卡片列表（按图谱节点顺序，稳定）。"""
    kg_builder.load()
    return [card_for(node) for node in kg_builder.get_all_nodes()]
