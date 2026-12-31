"""课表导入摘要的测试（2026-09-21）。

只盯一件事：**摘要里不能有窟窿**。

触发这次改动的真实场景：课表里有 16 门课，其中 1 门是「无上课时间的课程卡」
（一键建课产物），排不进周视图而被跳过。摘要原为
「导入 16 门：新建课程 0、新建选课 0、已存在 15」——

``16 − 0 − 15 = 1``，读的人**不知道少的那门怎么了**，得自己去翻 ``errors``
才发现。本项目明令禁止静默丢弃，所以差额必须写在摘要里。
"""

from __future__ import annotations

from src.harness.builtin_handlers import summarize_import


def test_no_gap_means_no_extra_clause():
    d = summarize_import({
        "received": 15, "created_courses": 0,
        "created_schedules": 0, "already_present": 15,
    })
    assert d["unwritten"] == 0
    assert "未写入" not in d["summary"]


def test_gap_is_stated_with_reason():
    """16 门里 1 门被跳过 —— 必须写明「1 门未写入」并带上原因。"""
    d = summarize_import({
        "received": 16, "created_courses": 0, "created_schedules": 0,
        "already_present": 15,
        "errors": [{"index": 9, "reason": "time_slot 不能为空"}],
    })
    assert d["unwritten"] == 1
    assert "1 门未写入" in d["summary"]
    assert "time_slot 不能为空" in d["summary"]


def test_new_courses_count_toward_accounting():
    """新建的课程也算「已落账」—— 别把新建的那几门当成被跳过。"""
    d = summarize_import({
        "received": 3, "created_courses": 2,
        "created_schedules": 2, "already_present": 1,
    })
    assert d["unwritten"] == 0


def test_missing_fields_do_not_produce_negative_gap():
    """上游字段缺失时算 0，不能算出负数（否则摘要会写「-2 门未写入」）。"""
    d = summarize_import({"received": 5})
    assert d["unwritten"] == 5
    assert "-" not in d["summary"].split("；")[-1], d["summary"]


def test_reason_is_optional():
    """有差额但没给原因时，差额仍要写出来（不能因为没原因就整句吞掉）。"""
    d = summarize_import({
        "received": 2, "created_courses": 0, "already_present": 1, "errors": [],
    })
    assert d["unwritten"] == 1
    assert "1 门未写入" in d["summary"]
