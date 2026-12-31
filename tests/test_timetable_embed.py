"""课表内嵌（P2 一体化）—— 回归锁。

守的是**最容易漂移**的那件事：挂载前缀。

`/timetable` 这个字面量出现在三个地方，任何一处改了而别处没跟上，症状都是
「页面能打开但没有样式」或者「点进去掉到错误的地方」—— 都属于要靠肉眼才发现的
一类问题，所以用断言把它钉死：

1. `src/timetable_embed.py` 的 `MOUNT_PREFIX`（挂载层）
2. `schedule_system/settings_embed.py` 的 `_PATH_PREFIX`（Django 侧 URL 生成）
3. `src/api/guard.py` 的 `PROTECTED_PAGES`（门控）

另外守两条行为：未登录时课表子路径必须被门控挡住；静态挂载点必须落在前缀之下。
"""

from __future__ import annotations

import pytest

from src import timetable_embed


@pytest.fixture(scope="module")
def settings_embed():
    """拿到课表侧嵌入模式的 settings 模块。

    先把课表项目挂进 ``sys.path`` 并完成 Django 初始化 —— 走的是**真实的嵌入
    初始化路径**（`timetable_embed._do_setup`），而不是测试自建一套，
    否则"两边各初始化一次"本身就会让断言失真。
    """
    timetable_embed._do_setup()
    if not timetable_embed.is_ready():
        pytest.skip(f"课表子系统不可用（{timetable_embed.setup_error()}）—— 需合并环境")
    import schedule_system.settings_embed as module  # noqa: PLC0415

    return module


class TestMountPrefixConsistency:
    def test_prefix_constant(self):
        assert timetable_embed.MOUNT_PREFIX == "/timetable"

    def test_guard_protects_the_mount(self):
        """挂载点必须在受保护页面清单里 —— 否则整个课表（含笔记、聊天）会裸奔。"""
        from src.api.guard import PROTECTED_PAGES

        assert timetable_embed.MOUNT_PREFIX in PROTECTED_PAGES

    def test_static_mounts_live_under_prefix(self):
        """两个 StaticFiles 必须在前缀之下，否则会撞上智能体自己的 /static。"""
        mounts = timetable_embed.static_mounts()
        assert len(mounts) == 2
        for path, _directory in mounts:
            assert path.startswith(timetable_embed.MOUNT_PREFIX + "/")

    def test_django_settings_embed_agrees(self, settings_embed):
        """Django 侧的 settings_embed 必须与挂载层用同一个前缀。"""
        prefix = timetable_embed.MOUNT_PREFIX
        assert settings_embed.STATIC_URL.startswith(prefix + "/")
        assert settings_embed.MEDIA_URL.startswith(prefix + "/")
        assert settings_embed.LOGIN_URL.startswith(prefix + "/")
        assert settings_embed.LOGIN_REDIRECT_URL.startswith(prefix + "/")

    def test_agent_urls_are_same_origin(self, settings_embed):
        """同源之后不该再把 :8000 写进页面。"""
        assert "127.0.0.1" not in settings_embed.AGENT_HOME_URL
        assert "127.0.0.1" not in settings_embed.AGENT_API_URL


class TestEmbedHardening:
    """内嵌模式下的暴露面收敛（2026-10-14 P5）。"""

    def test_django_debug_is_off(self, settings_embed):
        """嵌入模式**不得**继承 settings.py 的 ``DEBUG=True``。

        内嵌之后 Django 活在公网域名后面；一旦某个视图报错，
        ``DEBUG=True`` 会把完整 traceback、源码片段与 settings 摘要回给访客。
        这条断言就是"调试页不许上公网"的锁。
        """
        assert settings_embed.DEBUG is False

    def test_allowed_hosts_not_empty(self, settings_embed):
        """``DEBUG=False`` 的前提之一是 ALLOWED_HOSTS 非空 —— 顺手守住。"""
        assert settings_embed.ALLOWED_HOSTS


class TestGateOnTimetableSubpaths:
    """未登录时，课表的**子路径**也必须被挡住（不能只挡入口）。"""

    def _client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app

        return TestClient(app)

    @pytest.mark.parametrize("path", [
        "/timetable",
        "/timetable/schedule/",
        "/timetable/notes/",
        "/timetable/chat/",
    ])
    def test_anonymous_gets_redirected_to_login(self, path):
        r = self._client().get(path, follow_redirects=False)
        assert r.status_code == 302
        assert "/login" in r.headers.get("location", "")


class TestInProcessBridge:
    """P5：课表**数据桥**也要走进程内。

    这条锁的由来是实测踩到的：P2 只把 SSO 票据改成了进程内，`TimetableClient`
    仍在往 ``127.0.0.1:8080`` 发 HTTP。一体化部署里根本没有 8080，
    于是学习方案的「落进真实课表空闲格」一律读不到课表
    （表现为 ``timetable_ok=false``）。这里把"必须走进程内"钉死。
    """

    def _require_embed(self):
        timetable_embed._do_setup()
        if not timetable_embed.is_ready():
            pytest.skip("需要合并环境（Django 可用），双进程形态走 HTTP 属正常")

    def test_client_goes_in_process_when_embedded(self, monkeypatch):
        self._require_embed()
        import asyncio

        from src.connectors.timetable import TimetableClient

        seen: list[tuple] = []

        def fake_call_bridge(method, path, *, params=None, json_body=None, token=""):
            seen.append((method, path, dict(params or {}), token))
            return 200, {"ok": True, "courses": []}

        monkeypatch.setattr(timetable_embed, "call_bridge", fake_call_bridge)

        client = TimetableClient(token="T0KEN")
        courses = asyncio.run(client.list_courses("alice"))

        assert courses == []
        assert seen, "没有走进程内桥接 —— 说明仍在发 HTTP"
        method, path, params, token = seen[0]
        assert (method, path) == ("GET", "courses/")
        assert params.get("username") == "alice"
        assert token == "T0KEN", "token 必须透传给桥接（否则鉴权链断掉）"

    def test_http_error_codes_still_translated(self, monkeypatch):
        """进程内路径的错误转译必须与 HTTP 路径一致（调用方不该感知差别）。"""
        self._require_embed()
        import asyncio

        from src.connectors.timetable import TimetableBridgeError, TimetableClient

        monkeypatch.setattr(
            timetable_embed,
            "call_bridge",
            lambda *a, **k: (404, {"error": "user_not_found", "detail": "没有这个学生"}),
        )
        client = TimetableClient(token="T")
        with pytest.raises(TimetableBridgeError) as exc:
            asyncio.run(client.list_courses("nobody"))
        assert exc.value.code == "user_not_found"
        assert exc.value.status == 404

    def test_injected_transport_forces_http(self):
        """注入了 transport 就强制走 HTTP —— 否则单测会被自动切到进程内而失真。"""
        import httpx

        from src.connectors.timetable import TimetableClient

        client = TimetableClient(
            base_url="http://timetable.local",
            token="T",
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})),
        )
        assert client.force_http is True

    def test_username_prefers_current_account(self):
        """用户名解析优先用**当前登录账户**，而不是 .env 的全局值。"""
        from src.connectors.timetable import TimetableClient
        from src.context import current_account

        with current_account("alice"):
            assert TimetableClient._resolve_username(None) == "alice"
            # 显式入参最高优先
            assert TimetableClient._resolve_username("bob") == "bob"

        # 无上下文时退回 .env（离线脚本/单测仍可用这条）
        from src.config import settings

        assert TimetableClient._resolve_username(None) == settings.timetable_username
