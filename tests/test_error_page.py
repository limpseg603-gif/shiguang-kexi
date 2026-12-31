"""出错页分流（2026-11-03）。

## 缺陷背景

FastAPI 默认的 404/403/500 一律回 ``{"detail": "Not Found"}``，不管请求来自
浏览器还是脚本。用户在地址栏敲错一个字母（例如想找注册页却访问 ``/register``），
屏幕上就是一坨 JSON —— 没有导航、没有返回入口、也不知道是不是自己弄错了。

## 本文件钉死三条边界

1. **浏览器导航给页面** —— ``Accept: text/html`` 且不是接口/课表路径时，
   4xx/5xx 必须是可读 HTML，且带得回得去的链接。
2. **接口保持 JSON** —— ``/api/`` 下的响应形状一个字都不能变；前端
   ``workspace.js`` / ``console.js`` 全都按 ``detail`` 读错误原因，
   换成 HTML 会让所有失败提示变成 "Unexpected token <"。
3. **课表子站不掺和** —— ``/timetable`` 段有 Django 自己的 404 页，
   这一层如果抢先渲染，用户会看到两套站点的错误页混在一起。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from tests.authkit import anon_client, authed_client

HTML = {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
JSON = {"accept": "application/json"}


@pytest.fixture()
def client() -> TestClient:
    return anon_client()


def test_page_404_is_html(client: TestClient) -> None:
    r = client.get("/__no_such_page__", headers=HTML)
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    body = r.text
    # 说清楚发生了什么 + 给得出下一步
    assert "页面不存在" in body
    assert 'href="/"' in body and 'href="/timetable"' in body
    # 不泄漏内部路径/异常
    assert "Traceback" not in body and "__no_such_page__" not in body


def test_api_404_stays_json() -> None:
    with authed_client() as c:
        r = c.get("/api/__no_such_api__", headers=JSON)
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"detail": "Not Found"}


def test_api_404_stays_json_even_if_browser_headers() -> None:
    """浏览器直接打开 /api/... 也还是 JSON —— 形状由路径决定，不由 Accept 决定。"""
    with authed_client() as c:
        r = c.get("/api/__no_such_api__", headers=HTML)
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")


def test_timetable_segment_not_hijacked(client: TestClient) -> None:
    """课表子站的路径不归这层渲染（它有自己的 Django 404）。"""
    r = client.get("/timetable/__no_such_page__", headers=HTML, follow_redirects=False)
    # 未登录会先被门控 302 到登录页；无论哪种都不是我们这张错误页
    assert "页面不存在" not in r.text


def test_script_client_still_gets_json(client: TestClient) -> None:
    """不带 Accept: text/html 的脚本调用，不受影响。"""
    r = client.get("/__no_such_page__", headers={"accept": "*/*"})
    assert r.headers["content-type"].startswith("application/json")


def test_known_pages_unaffected() -> None:
    with anon_client() as c:
        assert c.get("/login").status_code == 200
    with authed_client() as c:
        assert c.get("/").status_code == 200


def test_error_page_copy_covers_codes() -> None:
    """4xx/5xx 里我们认识的码都要有文案，别出现「出错了 / 这个请求没能完成」的空壳。"""
    from src.api.main import _ERR_COPY, _error_page

    for code in (403, 404, 405, 500):
        assert code in _ERR_COPY, code
        page = _error_page(code)
        assert _ERR_COPY[code][0] in page
        assert 'href="/timetable"' in page
