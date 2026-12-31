"""知识图谱 —— 数据结构与算法的本地静态图谱。

``builder`` 负责「把 YAML 装进 networkx」，
``query`` 负责「按教学语义查询」，
``sequencing`` 负责「先修课式的确定性排序」。

三者刻意分开：查询是易变的（会随教学策略调整），
排序必须确定（同一份输入必须得出同一份计划），装图必须无副作用。
"""

from __future__ import annotations

__all__ = ["builder", "query", "sequencing"]
