"""模板卫生检查 —— 拦住「多行 {# #} 失效」这类只在页面上才暴露的错误。

## 为什么必须有这一条

Django 的 `{# ... #}` **只吃单行**。写成多行时，它不会被当成注释，
而是整段原样输出到页面上；更糟的是块内的 `{% %}` 会被**真正解析**：

  · 2026-10-26 第一次：base.html 顶部多行注释里含普通文字 → 注释原文渲染在页面顶端；
  · 同一天第二次：`_field.html` 的注释里写了 `{% include "_field.html" %}` →
    模板 include 自身 → `RecursionError`，`/courses/add/`、`/notes/create/` 双双 500；
  · 同一天第三、四次：`login.html`、`register.html`、`schedule_list.html` 的
    多行说明性注释再次漏到页面上。

四次都是同一个根因，靠人眼复核显然不可靠 —— 所以做成静态检查：
不需要起服务、不需要浏览器，扫文件即可，跑得比任何 e2e 都早。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TEMPLATE_ROOTS = [
    Path("timetable_system/templates"),
    Path("timetable_system/schedule_app/templates"),
    Path("frontend"),
]


def _iter_templates():
    for root in TEMPLATE_ROOTS:
        if not root.exists():
            continue
        for path in root.rglob("*.html"):
            yield path


def _multiline_hash_comments(text: str) -> list[tuple[int, str]]:
    """返回所有「跨行的 {# ... #}」，附行号与片段，便于定位。"""
    bad: list[tuple[int, str]] = []
    for m in re.finditer(r"\{#", text):
        start = m.start()
        end = text.find("#}", start + 2)
        line_end = text.find("\n", start + 2)
        # 结束标记不在同一行（或压根没有）→ 这条注释是坏的
        if end == -1 or (line_end != -1 and end > line_end):
            lineno = text.count("\n", 0, start) + 1
            snippet = text[start : start + 60].replace("\n", " ")
            bad.append((lineno, snippet))
    return bad


def test_no_multiline_hash_comments():
    """任何模板都不得出现跨行的 {# ... #}。"""
    offenders = []
    for path in _iter_templates():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, snippet in _multiline_hash_comments(text):
            offenders.append(f"{path}:{lineno}  {snippet}…")
    assert not offenders, (
        "发现跨行的 {# #} 注释（Django 不认，会漏到页面上；请改用 {% comment %}）：\n  "
        + "\n  ".join(offenders)
    )


def test_no_unclosed_block_tags():
    """粗检 {% %} 是否成对：只数总开关，不解析语义。

    不做完整语法分析（那是模板引擎的事），只拦「明显少一个 end」这类
    手改模板时的低级失误。运行期真有语法错，`manage.py check` 与页面渲染都会报。
    """
    openers = {"if", "for", "block", "comment", "with", "spaceless", "autoescape", "filter"}
    offenders = []
    for path in _iter_templates():
        text = path.read_text(encoding="utf-8", errors="ignore")
        depth = 0
        for m in re.finditer(r"\{%-?\s*(\w+)", text):
            tag = m.group(1)
            if tag in openers and tag != "comment":
                depth += 1
            elif tag in ("endif", "endfor", "endblock", "endwith", "endspaceless",
                         "endautoescape", "endfilter"):
                depth -= 1
            elif tag == "comment":
                depth += 1
            elif tag == "endcomment":
                depth -= 1
            if depth < 0:
                offenders.append(f"{path}: 多余的 end 标签")
                break
        if depth > 0:
            offenders.append(f"{path}: 有 {depth} 个标签未闭合")
    assert not offenders, "模板标签不成对：\n  " + "\n  ".join(offenders)
