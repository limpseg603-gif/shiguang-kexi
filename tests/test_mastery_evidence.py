"""成绩录入 / 学习推荐两块面板的**契约锁**（2026-10-26）。

## 为什么要有这个文件

工作台的三块面板（risk / track / rec）在 2026-10-25 的磁盘事故里连同标记一起
丢了，重新写标记时发现**前后端契约已经各自漂移**，而且漂移是静默的：

1. 界面发 ``{items:[{label, score, source}]}``，端点只认 ``{node_id, score}``
   → 整块「成绩录入」一点就 400，但界面上只显示"请求参数有误"，看不出根因。
2. 端点把课程放在 ``units[i].unit.courses``（外面还套了一层 ``unit``），
   而前端按 ``units[i].courses`` 读 → 永远显示"课表里没有直接对应这一章的课"。

这两件事都不是"崩了"，是"看起来能点、结果不对"，最难被发现。
所以这里把**形状**钉死：谁改形状，谁就得同时改这里。
"""

from __future__ import annotations

import pytest

from src.api import main as api_main
from src.api import session as kexi_session
from src.personalization import recommender
from tests.authkit import session_token


@pytest.fixture
def mastery_tmp(tmp_path, monkeypatch):
    """把掌握度状态指到临时文件（端点会写盘，不许污染 data/mastery.json）。"""
    target = tmp_path / "mastery.json"
    monkeypatch.setenv("KEXI_MASTERY_FILE", str(target))
    return target


# ═══════════════════════════════════════
# 一、分数口径
# ═══════════════════════════════════════


class TestEvidenceScore:
    def test_percentage_is_divided(self):
        assert api_main._evidence_score(85, "t") == 0.85
        assert api_main._evidence_score("60", "t") == 0.6

    def test_ratio_is_kept(self):
        assert api_main._evidence_score(0.85, "t") == 0.85
        assert api_main._evidence_score(0, "t") == 0.0
        assert api_main._evidence_score(1, "t") == 1.0
        assert api_main._evidence_score(100, "t") == 1.0

    @pytest.mark.parametrize("bad", ["abc", None, "", [], {}])
    def test_non_number_is_rejected(self, bad):
        with pytest.raises(Exception) as ei:
            api_main._evidence_score(bad, "第 1 条")
        assert "数字" in str(ei.value)

    def test_out_of_range_is_rejected(self):
        for bad in (-5, 150):
            with pytest.raises(Exception) as ei:
                api_main._evidence_score(bad, "第 1 条")
            assert "第 1 条" in str(ei.value), "报错要能指到具体哪一条"


# ═══════════════════════════════════════
# 二、知识点名解析
# ═══════════════════════════════════════


class TestResolveKgNode:
    def _any_node(self):
        from src.knowledge_graph.builder import kg_builder

        nodes = kg_builder.get_all_nodes()
        assert nodes, "知识图谱为空，本组用例前提不成立"
        return nodes[0]

    def test_exact_name(self):
        node = self._any_node()
        got, _ = api_main._resolve_kg_node(node.name)
        assert got is not None and got.id == node.id

    def test_node_id(self):
        node = self._any_node()
        got, _ = api_main._resolve_kg_node(node.id)
        assert got is not None and got.id == node.id

    def test_garbage_returns_suggestion_not_a_node(self):
        got, suggest = api_main._resolve_kg_node("完全不存在的知识点ZZZ")
        assert got is None, "认不出就必须返回 None，不许猜一个写进去"


# ═══════════════════════════════════════
# 三、批量录入（界面真实载荷）
# ═══════════════════════════════════════


class TestApplyEvidenceBatch:
    def _node(self):
        from src.knowledge_graph.builder import kg_builder

        return kg_builder.get_all_nodes()[0]

    def test_batch_writes_and_reports_change(self, mastery_tmp):
        node = self._node()
        out = api_main._apply_evidence_batch(
            [{"label": node.name, "score": 90, "source": "homework"}], {}, "tester"
        )
        assert out["ok"] is True
        assert out["applied"] == 1
        assert out["unmapped"] == []
        change = out["changes"][0]
        for key in ("node_id", "node_name", "before", "after", "score", "source"):
            assert key in change, f"界面要展示「改了什么」，缺 {key}"
        assert change["node_id"] == node.id
        assert change["score"] == 0.9
        assert 0.0 <= change["before"] <= change["after"] <= 1.0
        assert mastery_tmp.exists(), "录入了就必须落盘"

    def test_unknown_label_is_reported_not_written(self, mastery_tmp):
        out = api_main._apply_evidence_batch(
            [{"label": "完全不存在的知识点ZZZ", "score": 70}], {}, "tester"
        )
        assert out["applied"] == 0
        assert len(out["unmapped"]) == 1
        assert out["unmapped"][0]["label"] == "完全不存在的知识点ZZZ"
        assert "没对上" in out["summary"]
        assert not mastery_tmp.exists(), "一条都没认出来时不该产生写入"

    def test_partial_batch_writes_only_resolved(self, mastery_tmp):
        node = self._node()
        out = api_main._apply_evidence_batch(
            [{"label": node.name, "score": 60},
             {"label": "完全不存在的知识点ZZZ", "score": 70}],
            {}, "tester",
        )
        assert out["applied"] == 1
        assert len(out["unmapped"]) == 1

    def test_empty_items_is_rejected(self):
        with pytest.raises(Exception) as ei:
            api_main._apply_evidence_batch([], {}, "tester")
        assert "items" in str(ei.value)


# ═══════════════════════════════════════
# 四、端点层：界面真实载荷必须 200
# ═══════════════════════════════════════


class TestEvidenceEndpoint:
    def test_frontend_payload_succeeds(self, mastery_tmp):
        """界面发的就是 ``{items:[{label, score, source}]}`` —— 曾经这是 400。"""
        from fastapi.testclient import TestClient

        node = __import__(
            "src.knowledge_graph.builder", fromlist=["kg_builder"]
        ).kg_builder.get_all_nodes()[0]

        client = TestClient(api_main.app)
        client.cookies.set(kexi_session.COOKIE_NAME, session_token())
        r = client.post("/api/student/mastery/apply-evidence", json={
            "items": [{"label": node.name, "score": 85, "source": "homework"}],
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["applied"] == 1
        assert body["changes"][0]["node_id"] == node.id
        assert body["summary"], "界面直接展示这条摘要"

    def test_single_node_contract_still_works(self, mastery_tmp):
        """旧调用方（脚本/CLI）走单条契约，不许因为加批量而失效。"""
        from fastapi.testclient import TestClient

        node = __import__(
            "src.knowledge_graph.builder", fromlist=["kg_builder"]
        ).kg_builder.get_all_nodes()[0]

        client = TestClient(api_main.app)
        client.cookies.set(kexi_session.COOKIE_NAME, session_token())
        r = client.post("/api/student/mastery/apply-evidence",
                        json={"node_id": node.id, "score": 0.5})
        assert r.status_code == 200, r.text
        assert set(r.json()) >= {"ok", "node_id", "before", "after"}

    def test_unknown_node_still_404_in_single_mode(self, mastery_tmp):
        from fastapi.testclient import TestClient

        client = TestClient(api_main.app)
        client.cookies.set(kexi_session.COOKIE_NAME, session_token())
        r = client.post("/api/student/mastery/apply-evidence",
                        json={"node_id": "__没有这个节点__", "score": 0.5})
        assert r.status_code == 404


# ═══════════════════════════════════════
# 五、推荐结果：课程到底挂在哪一层
# ═══════════════════════════════════════


class TestRecommendationShape:
    def test_courses_live_inside_unit_not_on_wrapper(self):
        """``units[i]`` 是**壳**（unit/methods/evidence/plan_position），
        课程在 ``units[i]["unit"]["courses"]``。界面按错的层级读就永远空白。"""
        courses = [{
            "course_name": "算法设计与分析", "semester": "2025-2026-2",
            "week_day": 2, "time_slot": "7-8节",
        }]
        out = recommender.build_recommendations(
            goal_text="期末把算法过了", courses=courses, courses_checked=True,
        )
        units = out.get("units") or []
        assert units, "这条目标应当产出推荐单元"
        wrapper = units[0]
        assert set(wrapper) >= {"unit", "methods", "evidence", "plan_position"}
        assert "courses" not in wrapper, (
            "课程不在壳上；若将来要挪，请同步改 workspace.html 的读取层级与本断言"
        )
        inner = wrapper["unit"]
        assert "courses" in inner and "courses_checked" in inner
        assert inner["courses_checked"] is True
