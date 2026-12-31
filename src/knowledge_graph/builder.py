"""知识图谱构建 —— 把 ``data/knowledge/knowledge_graph.yaml`` 装进 networkx。

## 三条约束（都是踩过的坑）

1. **懒加载**：模块导入时不读盘。图谱文件可能缺失/损坏，导入期抛错会连累
   所有依赖导入它的模块（包括不需要图谱的纯 SQL 接口）。
2. **幂等**：``load()`` 可重复调用，只在首次真正读盘；``reload()`` 强制重读。
3. **不静默降级**：文件不存在或格式不对就抛 :class:`KnowledgeGraphError`，
   绝不返回一张空图 —— 空图会让「图谱没加载」看起来像「这门课没有知识点」，
   后者会一路传导成「学情分析结论：你什么都还没学」。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import networkx as nx
import yaml
from loguru import logger

from src.config import settings

__all__ = ["KGNode", "KnowledgeGraphError", "KnowledgeGraphBuilder", "kg_builder"]

#: 关系类型的规范化映射：v1 数据用英文 ``relation_type``，v2 用中文 ``relation``。
#: 图上**两个键都写**（``relation`` = 中文、``relation_type`` = 英文规范名），
#: 新旧消费方（sequencing / 导出脚本）都能直接读。
_REL_CANON = {
    "prerequisite": "prerequisite", "前置": "prerequisite",
    "applies": "applies", "应用": "applies",
    "related": "related", "相关": "related",
}
_REL_ZH = {"prerequisite": "前置", "applies": "应用", "related": "相关"}
#: 同向冲突时的优先级：依赖关系必须胜过展示关系（后者会无声抹掉依赖）
_REL_PRIORITY = {"prerequisite": 2, "applies": 1, "related": 0}


class KnowledgeGraphError(RuntimeError):
    """图谱数据缺失或非法。"""


@dataclass
class KGNode:
    """图谱节点（知识点）。

    ``difficulty`` 取 1–5：1 最易、5 最难。**缺失时按 3（中性）处理**，
    而不是按 1 —— 按 1 会把未知难度的知识点排到最前面，等于用「不知道」
    伪装成「很简单」。
    """

    id: str
    name: str
    chapter: str = ""
    difficulty: int = 3
    estimated_hours: float = 1.0
    aliases: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    description: str = ""

    def __repr__(self) -> str:  # 日志里可读
        return f"KGNode({self.id}, {self.name}, ch={self.chapter})"


def _default_graph_file() -> Path:
    """图谱数据文件路径（相对项目根解析，与启动目录无关）。"""
    return Path(settings.project_root) / "data" / "knowledge" / "knowledge_graph.yaml"


class KnowledgeGraphBuilder:
    """图谱容器：持有 ``graph``（nx.DiGraph）与节点索引。"""

    def __init__(self, path: Optional[Path] = None, yaml_path: Optional[Path] = None) -> None:
        # ``yaml_path`` 是旧调用的别名，两个都认
        self._path = Path(path or yaml_path or _default_graph_file())
        self._graph: Optional[nx.DiGraph] = None
        self._nodes: dict[str, KGNode] = {}
        self._by_name: dict[str, str] = {}
        self._loaded_from: Optional[Path] = None
        #: 同向重复声明被丢弃的那几条（防静默覆盖：丢了什么必须可查）
        self._overwritten_relations: list[dict[str, Any]] = []

    # ── 载入 ──

    @property
    def graph(self) -> nx.DiGraph:
        """邻接图（首次访问触发加载）。"""
        self.load()
        assert self._graph is not None
        return self._graph

    def load(self, force: bool = False) -> "KnowledgeGraphBuilder":
        """载入图谱（默认只做一次）。"""
        if self._graph is not None and not force:
            return self
        self._build()
        return self

    def reload(self) -> "KnowledgeGraphBuilder":
        """强制重读（改过 YAML 后用）。"""
        return self.load(force=True)

    def _build(self) -> None:
        path = self._path
        if not path.exists():
            raise KnowledgeGraphError(f"知识图谱文件不存在：{path}")

        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise KnowledgeGraphError(f"知识图谱文件无法解析：{path}（{exc}）") from exc

        nodes_raw = raw.get("nodes") or []
        edges_raw = raw.get("edges") or raw.get("relations") or []
        if not isinstance(nodes_raw, list) or not nodes_raw:
            raise KnowledgeGraphError(f"知识图谱没有任何节点：{path}")

        graph = nx.DiGraph()
        nodes: dict[str, KGNode] = {}
        by_name: dict[str, str] = {}

        for item in nodes_raw:
            if not isinstance(item, dict) or not item.get("id"):
                raise KnowledgeGraphError(f"节点缺少 id：{item!r}")
            node = KGNode(
                id=str(item["id"]),
                name=str(item.get("name") or item["id"]),
                chapter=str(item.get("chapter") or ""),
                difficulty=int(item.get("difficulty", 3) or 3),
                estimated_hours=float(item.get("estimated_hours", 1.0) or 1.0),
                aliases=[str(a) for a in (item.get("aliases") or [])],
                tags=[str(x) for x in (item.get("tags") or [])],
                description=str(item.get("description") or ""),
            )
            nodes[node.id] = node
            by_name[node.name.strip().lower()] = node.id
            graph.add_node(
                node.id,
                name=node.name,
                chapter=node.chapter,
                difficulty=node.difficulty,
                estimated_hours=node.estimated_hours,
            )
            for alias in node.aliases:
                by_name.setdefault(alias.strip().lower(), node.id)

        skipped = 0
        self._overwritten_relations = []
        for item in edges_raw:
            if not isinstance(item, dict):
                skipped += 1
                continue
            src = item.get("from") or item.get("source")
            dst = item.get("to") or item.get("target")
            if not src or not dst:
                skipped += 1
                continue
            if src not in nodes or dst not in nodes:
                # 端点不存在的边一定是数据错，必须报出来（否则图谱会静默缺边）
                raise KnowledgeGraphError(
                    f"边 {src} → {dst} 的端点不在节点表中"
                )
            rel_raw = str(item.get("relation") or item.get("relation_type") or "前置")
            canon = _REL_CANON.get(rel_raw.strip(), rel_raw.strip().lower())
            rel_zh = _REL_ZH.get(canon, rel_raw)
            existing = graph.get_edge_data(src, dst)
            if existing is not None:
                # 同向重复：networkx 的 add_edge 是**覆盖**不是并行 ——
                # 谁胜出按优先级（prerequisite > applies > related），
                # 同级保留先声明的；无论哪种，被丢掉的都要留痕。
                old_canon = _REL_CANON.get(
                    str(existing.get("relation_type") or existing.get("relation") or "").strip(),
                    "related",
                )
                winner = item if _REL_PRIORITY.get(canon, 0) > _REL_PRIORITY.get(old_canon, 0) else None
                self._overwritten_relations.append({
                    "source": src,
                    "target": dst,
                    "kept": (item.get("relation") or item.get("relation_type")) if winner
                    else existing.get("relation") or existing.get("relation_type"),
                    "dropped": (existing.get("relation") or existing.get("relation_type")) if winner
                    else (item.get("relation") or item.get("relation_type")),
                })
                if winner is None:
                    skipped += 1
                    continue
            graph.add_edge(
                src, dst,
                relation=rel_zh,
                relation_type=canon,
                description=str(item.get("description") or ""),
            )

        self._graph = graph
        self._nodes = nodes
        self._by_name = by_name
        self._loaded_from = path
        logger.info(
            f"知识图谱已加载：{len(nodes)} 节点 / {graph.number_of_edges()} 边"
            f"（{path.name}）"
            + (f"，跳过 {skipped} 条非法边" if skipped else "")
        )

    # ── 查询辅助 ──

    def get_node(self, node_id: str) -> Optional[KGNode]:
        """按 id 取节点；不存在返回 ``None``（查询层用「取不到」表达未命中）。"""
        self.load()
        return self._nodes.get(node_id)

    def get_all_nodes(self) -> list[KGNode]:
        """全部节点，按 (章、id) 稳定排序。"""
        self.load()
        return sorted(self._nodes.values(), key=lambda n: (n.chapter, n.id))

    def find_by_name(self, name: str) -> Optional[KGNode]:
        """按名称/别名精确匹配（不区分大小写与首尾空白）。"""
        self.load()
        key = (name or "").strip().lower()
        nid = self._by_name.get(key)
        return self._nodes.get(nid) if nid else None

    def chapter_names(self) -> list[str]:
        """章节名列表（按图谱中出现顺序去重）。"""
        self.load()
        seen: list[str] = []
        for node in self._nodes.values():
            if node.chapter and node.chapter not in seen:
                seen.append(node.chapter)
        return seen

    # ── 诊断 ──

    @property
    def loaded_from(self) -> Optional[Path]:
        """实际读取的文件（诊断用）。"""
        return self._loaded_from

    def stats(self) -> dict[str, Any]:
        """节点/边/章节统计（``/api/kg/stats`` 用）。"""
        self.load()
        return {
            "nodes": len(self._nodes),
            "edges": self.graph.number_of_edges(),
            "chapters": len(self.chapter_names()),
            "source": self._loaded_from.name if self._loaded_from else "",
        }


#: 全局单例（懒加载：首次访问 ``.graph`` / ``.get_node`` 才读盘）
kg_builder = KnowledgeGraphBuilder()
