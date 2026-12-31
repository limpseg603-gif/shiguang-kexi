"""大模型额度 —— 回归锁（2026-10-14 P5-E）。

守四件事，每条对应 `src/llm/quota.py` 里的一条口径：

1. **本机来源不计入** —— 离线脚本、本地浏览器、单测不该被公网额度管住；
   否则操作者自己会被自己的限额挡住。
2. **单来源两层（小时 / 天）** —— 防单个来源猛刷。
3. **全站每日上限** —— 单来源限额**可以被换 IP 绕过**，所以必须有这一层；
   它是"带 Key 演示"这件事真正的成本上界。
4. **入口给 429、读端点不受影响** —— 额度耗尽要是**明确拒绝**，
   而不是让执行链跑到一半报错、界面显示一个糊状的"部分完成"。
"""

from __future__ import annotations

import pytest

from src.config import settings
from src.llm.quota import QuotaExceeded, quota

#: 文档保留段用地址（RFC 5737），确定不是回环
OUTSIDE_A = "203.0.113.9"
OUTSIDE_B = "198.51.100.7"


@pytest.fixture
def limits(monkeypatch):
    """按用例设定额度。未列出的层保持不动（由调用方显式写 0 表示不设限）。"""

    def _set(**kwargs):
        for key, value in kwargs.items():
            monkeypatch.setattr(settings, key, value)

    return _set


@pytest.fixture
def tight(limits):
    """一个"小额度但每层都开着"的默认配置。"""
    limits(
        llm_quota_enabled=True,
        llm_quota_per_hour=2,
        llm_quota_per_day=100,
        llm_quota_global_per_day=100,
    )


# ═══════════════════════════════════════
# 一、本机来源免费
# ═══════════════════════════════════════


class TestLocalSourcesAreFree:
    def test_loopback_is_not_counted(self, limits):
        limits(llm_quota_enabled=True, llm_quota_per_hour=1, llm_quota_per_day=1,
               llm_quota_global_per_day=1)
        for _ in range(5):
            assert quota.consume("127.0.0.1").allowed
            assert quota.consume("::1").allowed
            assert quota.consume("127.0.0.5").allowed

    def test_missing_ip_is_treated_as_local(self, limits):
        """没有请求上下文（离线脚本 / 后台任务）→ 不计入。

        这条是刻意的：限额要防的是"链接被转发出去之后"，不是防操作者自己。
        """
        limits(llm_quota_enabled=True, llm_quota_per_hour=1, llm_quota_per_day=1,
               llm_quota_global_per_day=1)
        for _ in range(5):
            assert quota.consume("").allowed

    def test_unparsable_ip_is_treated_as_outside(self, limits):
        """解析不出来的值按**外部**处理 —— 宁可多记一次，也别因解析失败而漏记。"""
        limits(llm_quota_enabled=True, llm_quota_per_hour=1, llm_quota_per_day=100,
               llm_quota_global_per_day=100)
        assert quota.consume("not-an-ip").allowed
        assert not quota.consume("not-an-ip").allowed


# ═══════════════════════════════════════
# 二、单来源两层
# ═══════════════════════════════════════


class TestPerSourceLimits:
    def test_hour_limit_blocks_with_usable_message(self, tight):
        assert quota.consume(OUTSIDE_A).allowed
        assert quota.consume(OUTSIDE_A).allowed
        decision = quota.consume(OUTSIDE_A)

        assert decision.allowed is False
        assert decision.scope == "per_hour"
        assert decision.retry_after > 0
        # 这句话会原样进 429 响应、直接显示给学生 —— 不能是英文异常
        assert "额度" in decision.detail and "重试" in decision.detail

    def test_day_limit_blocks(self, limits):
        limits(llm_quota_enabled=True, llm_quota_per_hour=0, llm_quota_per_day=2,
               llm_quota_global_per_day=100)  # 小时层 0 = 不设限
        quota.consume(OUTSIDE_A)
        quota.consume(OUTSIDE_A)
        decision = quota.consume(OUTSIDE_A)
        assert decision.allowed is False
        assert decision.scope == "per_day"

    def test_sources_are_isolated(self, tight):
        # tight 是每小时 2 次 → 把 A 用完需要两次
        assert quota.consume(OUTSIDE_A).allowed
        assert quota.consume(OUTSIDE_A).allowed
        assert not quota.consume(OUTSIDE_A).allowed  # A 用完
        assert quota.consume(OUTSIDE_B).allowed, "另一个来源不该被 A 的消耗牵连"


# ═══════════════════════════════════════
# 三、全站上限（换 IP 也绕不过去）
# ═══════════════════════════════════════


class TestGlobalCeiling:
    def test_global_limit_catches_ip_rotation(self, limits):
        """**这条是全局上限存在的唯一理由**：单来源限额换个 IP 就绕过去了。"""
        limits(llm_quota_enabled=True, llm_quota_per_hour=0, llm_quota_per_day=0,
               llm_quota_global_per_day=3)
        for ip in ("203.0.113.1", "203.0.113.2", "203.0.113.3"):
            assert quota.consume(ip).allowed, f"{ip} 本该被放行"
        decision = quota.consume("203.0.113.4")  # 全新的 IP 也进不来
        assert decision.allowed is False
        assert decision.scope == "global"
        assert "全站" in decision.detail


# ═══════════════════════════════════════
# 四、peek / 拒绝 / 开关
# ═══════════════════════════════════════


class TestPeekAndRefusal:
    def test_peek_never_consumes(self, limits):
        """入口的快速失败用 peek —— 只查不记，否则"看一眼"也会花掉额度。"""
        limits(llm_quota_enabled=True, llm_quota_per_hour=1, llm_quota_per_day=100,
               llm_quota_global_per_day=100)
        for _ in range(5):
            assert quota.peek(OUTSIDE_A).allowed
        assert quota.consume(OUTSIDE_A).allowed  # 额度仍在
        assert not quota.peek(OUTSIDE_A).allowed

    def test_check_and_consume_raises(self, tight):
        quota.check_and_consume(OUTSIDE_A)
        quota.check_and_consume(OUTSIDE_A)
        with pytest.raises(QuotaExceeded) as exc:
            quota.check_and_consume(OUTSIDE_A)
        assert exc.value.decision.scope == "per_hour"
        assert str(exc.value)  # 异常信息本身就是那句人话

    def test_rejection_does_not_extend_the_window(self, tight):
        """被拒的调用**不记账**。

        否则反复重试会把"最早那次"的时间戳一直往后推 —— 窗口永远等不到，
        额度一旦触顶就再也解不开了。
        """
        quota.consume(OUTSIDE_A)
        quota.consume(OUTSIDE_A)
        first = quota.consume(OUTSIDE_A).retry_after
        for _ in range(20):
            quota.consume(OUTSIDE_A)
        assert quota.consume(OUTSIDE_A).retry_after <= first

    def test_disabled_switch_allows_everything(self, limits):
        limits(llm_quota_enabled=False, llm_quota_per_hour=1, llm_quota_per_day=1,
               llm_quota_global_per_day=1)
        for _ in range(5):
            assert quota.consume(OUTSIDE_A).allowed


# ═══════════════════════════════════════
# 五、HTTP 边界
# ═══════════════════════════════════════


class TestHttpBoundary:
    """额度耗尽时入口要给出**明确的 429**。

    TestClient 的对端是 ``"testclient"``（不是合法 IP）→ 会被判为外部来源、
    正常计入额度，因此这里可以直接用 ``quota.consume("testclient")`` 铺底。
    """

    def _exhaust(self, monkeypatch):
        monkeypatch.setattr(settings, "llm_quota_enabled", True)
        monkeypatch.setattr(settings, "llm_quota_per_hour", 1)
        monkeypatch.setattr(settings, "llm_quota_per_day", 100)
        monkeypatch.setattr(settings, "llm_quota_global_per_day", 100)
        quota.consume("testclient")

    def test_generative_entry_gets_429(self, auth_client, monkeypatch):
        self._exhaust(monkeypatch)
        r = auth_client.post("/api/harness/execute", json={"input": "帮我出 3 道题"})

        assert r.status_code == 429
        body = r.json()
        assert body["error"] == "quota_exceeded"
        assert body["friendly"], "前端统一取 detail/friendly 当文案，缺了界面只会显示 HTTP 429"
        assert r.headers.get("Retry-After")

    def test_gate_runs_before_quota(self, anon_client, monkeypatch):
        """没登录的人该拿 401 —— 不该被告知"额度用完"（那是误导）。"""
        self._exhaust(monkeypatch)
        r = anon_client.post("/api/harness/execute", json={"input": "x"})
        assert r.status_code == 401

    def test_read_only_endpoints_unaffected(self, auth_client, monkeypatch):
        """额度只管"花钱的那部分"：确定性计算与读取照常可用。"""
        self._exhaust(monkeypatch)
        assert auth_client.get("/api/system/stats").status_code == 200
        assert auth_client.get("/api/kg/stats").status_code == 200
