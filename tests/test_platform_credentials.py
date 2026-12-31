"""P3 学习通账户化 —— 回归锁（2026-10-14 一体化）。

守四件事：

1. **请求上下文**：账户能设、能取、能还原；空身份要么返回空串、要么显式报错。
2. **账户级凭据**：加密落盘、按账户隔离、未绑定返回 ``None``（不回落全局）。
3. **连接器**：按账户取凭据与会话文件；**未绑定就报错，绝不回落到 .env**；
   不同账户的会话文件必须不同名（否则 A 登录后 B 直接复用 A 的 cookie）。
4. **PlatformAgent 缓存键**：必须含账户 —— 长生命周期单例只按 role 缓存会串号。
"""

from __future__ import annotations

import pytest

from src.auth import platform_credentials as pc
from src.context import (
    current_account,
    get_current_account,
    require_current_account,
    reset_current_account,
    set_current_account,
)
from src.security import secret_store


@pytest.fixture
def creds_dir(tmp_path, monkeypatch):
    """把凭据目录指到临时目录（密钥文件也随之隔离）。"""
    monkeypatch.setattr(secret_store, "session_dir", lambda: tmp_path)
    return tmp_path


# ═══════════════════════════════════════
# 一、请求上下文
# ═══════════════════════════════════════


class TestContext:
    def test_default_is_empty(self):
        assert get_current_account() == ""

    def test_set_get_reset(self):
        token = set_current_account("alice")
        assert get_current_account() == "alice"
        reset_current_account(token)
        assert get_current_account() == ""

    def test_context_manager(self):
        with current_account("bob"):
            assert get_current_account() == "bob"
        assert get_current_account() == ""

    def test_require_raises_on_empty(self):
        with pytest.raises(RuntimeError):
            require_current_account()

    def test_require_returns_account(self):
        with current_account("carol"):
            assert require_current_account() == "carol"


class TestMiddlewareSetsContext:
    """门控中间件是身份的唯一来源 —— 它必须把账户放进上下文，并在请求后还原。"""

    def _scope(self, path: str, token: str | None = None):
        headers = []
        if token:
            from src.api import session as kexi_session

            headers.append((b"cookie", f"{kexi_session.COOKIE_NAME}={token}".encode()))
        return {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("test", 123),
            "server": ("test", 80),
        }

    def _run(self, scope):
        import anyio

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def run():
            sent: list[dict] = []

            async def send(message):
                sent.append(message)

            await self._mw(scope, receive, send)
            return sent

        return anyio.run(run)

    def test_account_visible_to_inner_app_and_restored(self):
        from src.api import session as kexi_session
        from src.api.guard import SessionGateMiddleware

        seen: dict[str, str] = {}
        outer = self

        async def inner_app(scope, receive, send):
            seen["account"] = get_current_account()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        outer._mw = SessionGateMiddleware(inner_app)
        token = kexi_session.issue("alice", "昵称", "student")
        self._run(self._scope("/api/system/stats", token))

        assert seen.get("account") == "alice"
        assert get_current_account() == ""      # 请求结束后必须还原，不能泄漏给下一次

    def test_anonymous_request_leaves_context_empty(self):
        from src.api.guard import SessionGateMiddleware

        seen: dict[str, str] = {}

        async def inner_app(scope, receive, send):
            seen["account"] = get_current_account()
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        self._mw = SessionGateMiddleware(inner_app)
        self._run(self._scope("/api/system/stats"))   # 无会话 → 门控直接 401，不进内层
        assert seen == {}


# ═══════════════════════════════════════
# 二、账户级凭据
# ═══════════════════════════════════════


class TestPlatformCredentials:
    def test_unbound_returns_none(self, creds_dir):
        assert pc.load("nobody") is None
        assert pc.exists("nobody") is False

    def test_save_and_load_roundtrip(self, creds_dir):
        pc.save("alice", "13800000000", "s3cret")
        assert pc.exists("alice") is True
        assert pc.load("alice") == ("13800000000", "s3cret")

    def test_ciphertext_is_not_plaintext(self, creds_dir):
        """落盘必须是密文 —— 明文出现在磁盘上就等于凭据泄漏。"""
        target = pc.save("alice", "13800000000", "s3cret")
        raw = target.read_bytes()
        assert b"s3cret" not in raw
        assert b"13800000000" not in raw

    def test_accounts_are_isolated(self, creds_dir):
        pc.save("alice", "u-alice", "p-alice")
        pc.save("bob", "u-bob", "p-bob")
        assert pc.load("alice") == ("u-alice", "p-alice")
        assert pc.load("bob") == ("u-bob", "p-bob")
        assert pc.path_for("alice") != pc.path_for("bob")

    def test_bound_accounts_lists_names_only(self, creds_dir):
        pc.save("alice", "u", "p")
        pc.save("bob", "u", "p")
        assert pc.bound_accounts() == ["alice", "bob"]

    def test_delete(self, creds_dir):
        pc.save("alice", "u", "p")
        assert pc.delete("alice") is True
        assert pc.delete("alice") is False
        assert pc.load("alice") is None

    def test_empty_values_rejected(self, creds_dir):
        with pytest.raises(pc.PlatformCredentialError):
            pc.save("alice", "", "p")
        with pytest.raises(pc.PlatformCredentialError):
            pc.save("alice", "u", "")

    @pytest.mark.parametrize("bad", ["../evil", "a/b", "a\\b", "c:", ""])
    def test_account_name_is_sanitised(self, bad, creds_dir):
        """账户名会进文件名 —— 必须挡住路径穿越。"""
        with pytest.raises(pc.PlatformCredentialError):
            pc.path_for(bad)


# ═══════════════════════════════════════
# 三、连接器按账户取用
# ═══════════════════════════════════════


class TestConnectorScoping:
    def _connector(self, account):
        from src.connectors.chaoxing import ChaoxingConnector

        return ChaoxingConnector(account=account)

    def test_bound_account_uses_its_own_credentials(self, creds_dir, monkeypatch):
        from src.connectors import chaoxing as cx_mod

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        pc.save("alice", "u-alice", "p-alice")
        assert self._connector("alice").credentials == ("u-alice", "p-alice")

    def test_unbound_account_raises_and_does_not_fall_back(self, creds_dir, monkeypatch):
        """核心命题：没绑就报错，**不许**悄悄用 .env 的全局账号。"""
        from src.config import settings
        from src.connectors import chaoxing as cx_mod
        from src.connectors.chaoxing import ConnectorError

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        # 全局账号是配好的 —— 正是要证明它**不会**被拿来顶替
        monkeypatch.setattr(settings, "chaoxing_username", "global-user")
        monkeypatch.setattr(settings, "chaoxing_password", "global-pass")

        with pytest.raises(ConnectorError) as ei:
            self._connector("unbound").credentials
        assert "尚未绑定" in str(ei.value)

    def test_global_path_still_works_without_account(self, creds_dir, monkeypatch):
        """脚本/CLI 路径（不指定账户）仍用 .env 全局账号 —— 显式保留，非静默。"""
        from src.config import settings
        from src.connectors import chaoxing as cx_mod

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        monkeypatch.setattr(settings, "chaoxing_username", "global-user")
        monkeypatch.setattr(settings, "chaoxing_password", "global-pass")
        assert self._connector(None).credentials == ("global-user", "global-pass")

    def test_session_files_are_isolated_per_account(self, creds_dir, monkeypatch):
        from src.connectors import chaoxing as cx_mod

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        a = self._connector("alice").session_file
        b = self._connector("bob").session_file
        g = self._connector(None).session_file
        assert a != b
        assert a.name == "state_alice.json"
        assert g.name == "state_student.json"      # 全局路径保持历史行为


# ═══════════════════════════════════════
# 四、PlatformAgent 连接器缓存
# ═══════════════════════════════════════


class TestPlatformAgentCacheKey:
    def test_cache_is_keyed_by_account(self):
        """长生命周期单例：不同账户必须拿到**不同**连接器实例。"""
        from src.agents.platform_agent import PlatformAgent

        agent = PlatformAgent()
        with current_account("alice"):
            c1 = agent._get_role_connector("student")
        with current_account("bob"):
            c2 = agent._get_role_connector("student")
        with current_account("alice"):
            c3 = agent._get_role_connector("student")

        assert c1 is c3            # 同账户复用
        assert c1 is not c2        # 跨账户隔离
        assert c1.account == "alice"
        assert c2.account == "bob"


# ═══════════════════════════════════════
# 五、会话新鲜度：用户重新登录后必须自我重建
# ═══════════════════════════════════════


class TestSessionFreshness:
    """2026-10-26 实测缺陷的回归锁。

    连接器只在 ``_start()`` 时载入一次 cookie。用户重新登录只是**改写文件**，
    进程内缓存的浏览器上下文仍是旧 cookie → 所有学习通调用继续报
    「会话过期」，非重启服务不可。产品上不能要求用户「重新登录后再重启」。
    """

    def _conn(self, creds_dir, monkeypatch, account="alice"):
        from src.connectors import chaoxing as cx_mod

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        return cx_mod.ChaoxingConnector(account=account)

    @pytest.fixture(autouse=True)
    def _isolate_session_dir(self, creds_dir, monkeypatch):
        """``SESSION_DIR`` 是**类常量**（import 时取值），只 patch
        ``secret_store.session_dir`` 是不够的 —— 本组用例会真的构造连接器，
        不隔离就会把测试会话写进 ``data/chaoxing_session/``（2026-10-26 踩到：
        跑完 pytest 多出一个 ``state_alice.json.enc``）。"""
        from src.connectors import chaoxing as cx_mod

        monkeypatch.setattr(cx_mod.ChaoxingConnector, "SESSION_DIR", creds_dir)
        return creds_dir

    def test_no_session_at_all_is_not_stale(self, creds_dir, monkeypatch):
        c = self._conn(creds_dir, monkeypatch)
        assert c.state_stamp() is None
        assert c.session_stale() is False

    def test_rewritten_session_file_makes_connector_stale(self, creds_dir, monkeypatch):
        c = self._conn(creds_dir, monkeypatch)
        secret_store.write_json(c.session_credential, {"cookies": []}, directory=creds_dir)
        c._load_storage_state()               # 模拟一次真实载入
        assert c.session_stale() is False     # 刚载入 = 与磁盘同步

        # 用户重新登录：同一路径被换了一版内容
        secret_store.write_json(
            c.session_credential,
            {"cookies": [{"name": "x", "value": "y", "domain": ".chaoxing.com"}]},
            directory=creds_dir,
        )
        assert c.session_stale() is True

    def test_self_saved_session_is_not_stale(self, creds_dir, monkeypatch):
        """自己写盘的那一版不算「被别人换掉」，否则每次保存后都要重建。"""
        c = self._conn(creds_dir, monkeypatch)
        secret_store.write_json(c.session_credential, {"cookies": []}, directory=creds_dir)
        c._load_storage_state()
        c._loaded_stamp = c.state_stamp()     # _save_session 的等价收尾动作
        assert c.session_stale() is False

    def test_agent_rebuilds_connector_when_session_replaced(self, creds_dir, monkeypatch):
        from src.agents.platform_agent import PlatformAgent

        agent = PlatformAgent()
        with current_account("alice"):
            first = agent._get_role_connector("student")
            # 假装它已经起过浏览器并载入过一版会话
            first._context = object()
            first._loaded_stamp = first.state_stamp()
            assert agent._get_role_connector("student") is first   # 未变化 → 复用

            secret_store.write_json(
                first.session_credential,
                {"cookies": [{"name": "fresh", "value": "1", "domain": ".chaoxing.com"}]},
                directory=creds_dir,
            )
            second = agent._get_role_connector("student")

        assert second is not first            # 会话被换 → 重建
        assert second.account == "alice"
        assert second._loaded_stamp is None   # 新实例，等首次 _start 再载入新 cookie

    def test_not_stale_before_browser_started(self, creds_dir, monkeypatch):
        """还没起浏览器时无需重建：下次 ``_start()`` 自己就会读到新文件。"""
        from src.agents.platform_agent import PlatformAgent

        agent = PlatformAgent()
        with current_account("alice"):
            first = agent._get_role_connector("student")
            secret_store.write_json(
                first.session_credential, {"cookies": []}, directory=creds_dir
            )
            assert agent._get_role_connector("student") is first

