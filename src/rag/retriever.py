"""
RAG 检索引擎 — 语义检索 + 重排序 + 上下文组装
"""

from __future__ import annotations
from typing import Optional

from loguru import logger

from src.rag.store import vector_store


class Retriever:
    """RAG 检索引擎"""

    def __init__(self):
        self.store = vector_store
        #: 最近一次检索失败的原因（空串 = 没出错）。
        #: 检索返回 ``[]`` 有两种截然不同的原因 ——「语料里确实没有相关内容」
        #: 与「嵌入/向量库坏了」。不区分的话，界面会把故障显示成「没找到」，
        #: 学生以为知识库没这块内容，实际问题在服务端。
        self.last_error: str = ""

    def search(
        self,
        query: str,
        top_k: int = 5,
        chapter: Optional[str] = None,
        min_similarity: float = 0.0,
    ) -> list[dict]:
        """
        语义检索

        Args:
            query: 检索查询
            top_k: 返回数量
            chapter: 限定章节
            min_similarity: 最低距离阈值（越小越相似，0=不过滤）

        Returns:
            文档片段列表，按距离升序（越相似越靠前）
        """
        where = None
        if chapter:
            where = {"chapter": chapter}

        self.last_error = ""
        if not str(query or "").strip():
            return []

        try:
            results = self.store.query(
                query_text=query,
                n_results=top_k * 2,  # 多取一些做重排序
                where=where,
            )
        except Exception as e:
            # 嵌入不可用 / 维度不符 / 库不可读 —— 记下原因并如实抛出到
            # ``last_error``，由端点与技能把它带到界面上（不假装成「没找到」）。
            self.last_error = f"{type(e).__name__}: {e}"
            logger.error(f"向量检索失败：{self.last_error}")
            return []

        # 过滤：距离越小越相似
        filtered = [
            r for r in results
            if r.get("distance", 1.0) <= max(min_similarity, 1.0)
        ] if min_similarity > 0 else results

        # 按距离升序（越小越相似）
        filtered.sort(key=lambda x: x.get("distance", 1.0))

        return filtered[:top_k]

    def search_for_lesson(
        self, topic: str, chapter: Optional[str] = None
    ) -> str:
        """
        为教案生成检索上下文

        Args:
            topic: 教学知识点
            chapter: 限定章节

        Returns:
            组装好的上下文字符串
        """
        results = self.search(topic, top_k=5, chapter=chapter)

        if not results:
            return ""

        context_parts = ["## 相关教学资料\n"]
        for i, r in enumerate(results):
            meta = r.get("metadata", {})
            source = meta.get("source", "unknown")
            title = meta.get("title", "")
            title_str = f" ({title})" if title else ""
            context_parts.append(
                f"### 参考资料 {i+1}: {source}{title_str}\n"
                f"{r['content'][:800]}\n"
            )

        return "\n".join(context_parts)

    def search_for_exercise(
        self, topic: str, count: int = 3
    ) -> str:
        """
        为习题生成检索参考

        Args:
            topic: 知识点
            count: 参考片段数

        Returns:
            上下文字符串
        """
        results = self.search(topic, top_k=count)

        if not results:
            return ""

        parts = ["## 习题参考资料\n"]
        for i, r in enumerate(results):
            parts.append(
                f"### 参考 {i+1}\n{r['content'][:500]}\n"
            )

        return "\n".join(parts)

    def get_stats(self) -> dict:
        """获取检索统计（含当前嵌入后端 —— 「在用哪种检索」必须可核对）"""
        stats = dict(self.store.get_stats())
        if self.last_error:
            stats["last_error"] = self.last_error
        return stats


# 全局单例
retriever = Retriever()
