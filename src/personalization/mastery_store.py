"""掌握度持久化 —— ``data/mastery.json`` 的**唯一**读写入口。

## 为什么单独成模块

掌握度是「学情 / 学习方案 / 推荐 / 风险预测 / 掌握度回写」五处共用的状态。
2026-10-26 之前这套读写逻辑写在 ``src/api/main.py`` 里，于是
**Harness 的 ``student.analyze_progress`` handler 想读掌握度只能复制一份路径逻辑**
（两份路径一漂移，就会出现「接口说有掌握度、智能体说没有」）。

现在路径、原子写、0~1 夹取都只在这里定义一次；API 层与 handler 层都调它。

## 文件形状（保持既有契约，勿改）

```json
{"mastery": {"<node_id>": 0.0~1.0}, "applied": [{"node_id": ..., "at": ...}]}
```

* ``mastery`` —— 节点 id → 掌握度；缺省 ``{}``
* ``applied`` —— 证据回写留痕（谁、什么时候、按什么来源改的），用于复盘
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src.config import settings

__all__ = ["MasteryFileCorrupt", "as_map", "load", "path", "save"]


class MasteryFileCorrupt(Exception):
    """掌握度文件损坏/结构不对。**抛错而不是当成空**：空掌握度会静默改写学情。"""


def path() -> Path:
    """掌握度文件路径。``KEXI_MASTERY_FILE`` 优先（测试/容器把状态指到别处）。"""
    override = (os.environ.get("KEXI_MASTERY_FILE") or "").strip()
    return Path(override) if override else Path(settings.data_dir) / "mastery.json"


def load() -> dict[str, Any]:
    """读掌握度；文件不存在 → 空结构（首次使用是正常状态，不是错误）。"""
    file = path()
    if not file.exists():
        return {"mastery": {}, "applied": []}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MasteryFileCorrupt(f"掌握度文件损坏：{exc}") from exc
    if not isinstance(data, dict):
        raise MasteryFileCorrupt("掌握度文件结构不对（顶层应为对象）")
    data.setdefault("mastery", {})
    data.setdefault("applied", [])
    return data


def save(data: dict[str, Any]) -> None:
    """原子写（临时文件 + replace），避免中断留下半个 JSON。"""
    file = path()
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(file)


def as_map() -> dict[str, float]:
    """``node_id → 掌握度``，值夹在 0~1；非法值跳过（不让一个脏值毁掉整张表）。"""
    raw = load().get("mastery") or {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            continue
    return out
