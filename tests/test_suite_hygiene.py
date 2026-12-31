"""测试套件自身的卫生检查（2026-11-03 起）。

## 为什么需要

10-25 磁盘事故后，``tests/`` 是用 ``scripts/restore_lost_tests.py`` 从
WorkBuddy 文件历史库恢复的。恢复出的 ``test_result_validator.py`` 有 **1259 行**，
看着像 36 个用例，实际只有 **3 个**：同一个函数被重复定义了 32 遍。

Python 里后定义覆盖前定义，pytest 只收集最后一个 —— 于是另外 31 份**静默失效**，
而「36 个用例全绿」这个观感是假的。这种问题没有任何运行期症状：
测试照样绿、数量照样够，只有人去数 ``def test_`` 才会发现。

## 判据

1. 同一个作用域内不得重名用例（重名 = 后者吃掉前者）；
2. ``def test_xxx`` 不得嵌套在**函数体内**（定义在函数里就永远不会被收集）。

用 AST 而不是「按缩进猜」：``class TestXxx`` 里的方法本来就是缩进的，pytest
照样收集 —— 按缩进判定会把它们全误报成「嵌套」。第一版这么写过，白红一次。
"""
from __future__ import annotations

import ast
import collections
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def _test_files() -> list[Path]:
    return sorted(p for p in TESTS_DIR.glob("test_*.py"))


def _module_tests(tree: ast.Module) -> list[str]:
    """模块级与类级的 ``test_*`` 函数名（这两类 pytest 都会收集）。"""
    names: list[str] = []

    def take(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name.startswith("test_"):
                    names.append(child.name)
            elif isinstance(child, ast.ClassDef) and child.name.startswith("Test"):
                take(child)

    take(tree)
    return names


def _nested_tests(tree: ast.Module) -> list[str]:
    """定义在**函数体内**的 ``test_*`` —— 永远不会被收集。"""
    found: list[str] = []

    def walk(node: ast.AST, inside_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if inside_function and child.name.startswith("test_"):
                    found.append(child.name)
                walk(child, True)
            else:
                walk(child, inside_function)

    walk(tree, False)
    return found


def test_no_duplicate_test_names() -> None:
    """同一作用域内不得重名 —— 重名会让前面的用例静默失效。"""
    offenders: dict[str, dict[str, int]] = {}
    for path in _test_files():
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        dup = {k: v for k, v in collections.Counter(_module_tests(tree)).items() if v > 1}
        if dup:
            offenders[path.name] = dup

    assert not offenders, (
        "这些测试文件里有用例重名（后者覆盖前者，等于静默丢测试）："
        + "；".join(f"{f} → {d}" for f, d in offenders.items())
    )


def test_no_test_function_nested_in_a_function() -> None:
    """``def test_xxx`` 不能写在别的函数体里 —— 那样它只是一段普通代码。"""
    offenders: dict[str, list[str]] = {}
    for path in _test_files():
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        names = _nested_tests(tree)
        if names:
            offenders[path.name] = names

    assert not offenders, (
        "这些用例定义在函数内部，永远不会被收集："
        + "；".join(f"{f} → {n}" for f, n in offenders.items())
    )
