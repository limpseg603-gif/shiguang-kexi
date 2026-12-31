"""P1 账户体系 —— 回归锁（2026-10-14 一体化重构）。

守住三件事：

1. **口令**：自建 scrypt 与 Django ``pbkdf2_sha256$...`` 两种格式都能校验，
   且未知格式**一律拒绝**（不允许静默通过）。
2. **账户库**：增删改查与校验的基本行为，以及「新账户必须带口令」这条底线。
3. **登录端点不再依赖课表**：这是 P1 的核心命题 —— 用例里**不启动课表服务**，
   登录依然成功；且空账户库给出可操作的错误码而不是笼统的「密码错误」。
"""

from __future__ import annotations

import base64
import hashlib

import pytest

from src.auth import legacy, passwords, store

# ═══════════════════════════════════════
# 隔离：每个用例一份独立账户库
# ═══════════════════════════════════════


@pytest.fixture(autouse=True)
def _isolated_accounts_db(tmp_path, monkeypatch):
    """把账户库指到临时文件，避免污染真实 data/accounts.db。"""
    monkeypatch.setenv("ACCOUNTS_DB", str(tmp_path / "accounts.db"))
    yield


# ═══════════════════════════════════════
# 一、口令
# ═══════════════════════════════════════


def _django_hash(password: str, *, algorithm="pbkdf2_sha256", iterations=260000, salt="s4lt"):
    """按 Django 的算法手搓一个哈希，用来验证本模块的兼容分支。"""
    digest = algorithm.replace("pbkdf2_", "")
    raw = hashlib.pbkdf2_hmac(digest, password.encode(), salt.encode(), iterations)
    return f"{algorithm}${iterations}${salt}${base64.b64encode(raw).decode()}"


class TestPasswords:
    def test_scrypt_roundtrip(self):
        stored = passwords.hash_password("正确口令123")
        assert stored.startswith("scrypt$")
        assert passwords.verify_password("正确口令123", stored) is True

    def test_scrypt_rejects_wrong_password(self):
        stored = passwords.hash_password("正确口令123")
        assert passwords.verify_password("错误口令", stored) is False

    def test_salt_is_random(self):
        """同一口令两次哈希必须不同（否则盐没起作用）。"""
        assert passwords.hash_password("same") != passwords.hash_password("same")

    def test_django_pbkdf2_compat(self):
        stored = _django_hash("mypassword")
        assert passwords.verify_password("mypassword", stored) is True
        assert passwords.verify_password("notmypassword", stored) is False

    def test_django_pbkdf2_sha1_compat(self):
        stored = _django_hash("old", algorithm="pbkdf2_sha1", iterations=100000)
        assert passwords.verify_password("old", stored) is True

    def test_django_iterations_are_read_from_hash(self):
        """迭代次数取自哈希本身 —— 不同 Django 版本的默认值都能对上。"""
        for iters in (120000, 600000, 720000):
            stored = _django_hash("pw", iterations=iters)
            assert passwords.verify_password("pw", stored) is True

    @pytest.mark.parametrize("bad", ["", "  ", "明文口令", "md5$abc", "scrypt$坏参数$1$1$a$b"])
    def test_unknown_or_broken_format_is_rejected(self, bad):
        assert passwords.verify_password("任意", bad) is False

    def test_hash_password_rejects_empty(self):
        with pytest.raises(ValueError):
            passwords.hash_password("")

    def test_needs_rehash(self):
        assert passwords.needs_rehash(_django_hash("x")) is True
        assert passwords.needs_rehash(passwords.hash_password("x")) is False

    def test_is_valid_hash_is_stricter_than_needs_rehash(self):
        """needs_rehash 只答"是不是 scrypt"，is_valid_hash 才答"是不是哈希"。

        这个区别是回归测试抓出来的真实缺陷：迁移时若用 needs_rehash 把关，
        明文会被当成 Django 哈希写进库，表现为「账号存在但永远登不上」。
        """
        assert passwords.needs_rehash("一段明文") is True      # 宽松
        assert passwords.is_valid_hash("一段明文") is False    # 严格
        assert passwords.is_valid_hash(passwords.hash_password("x")) is True
        assert passwords.is_valid_hash(_django_hash("x")) is True
        assert passwords.is_valid_hash("pbkdf2_sha256$260000$salt$!!!!") is False
        assert passwords.is_valid_hash("scrypt$16384$8$1$onlyfiveparts") is False
        assert passwords.is_valid_hash("") is False


# ═══════════════════════════════════════
# 二、账户库
# ═══════════════════════════════════════


class TestStore:
    def test_upsert_and_get(self):
        store.upsert("alice", password="pw1", nickname="爱丽丝", role="student")
        acc = store.get("alice")
        assert acc["username"] == "alice"
        assert acc["nickname"] == "爱丽丝"
        assert "password" not in acc          # 默认不吐口令
        assert "password" in store.get("alice", with_password=True)

    def test_verify_ok_and_fail(self):
        store.upsert("bob", password="pw2")
        ok = store.verify("bob", "pw2")
        assert ok and ok["username"] == "bob" and "password" not in ok
        assert store.verify("bob", "wrong") is None
        assert store.verify("nobody", "pw2") is None
        assert store.verify("bob", "") is None

    def test_new_account_requires_password(self):
        with pytest.raises(store.AccountError):
            store.upsert("carol")

    def test_upsert_rejects_unverifiable_hash(self):
        with pytest.raises(store.AccountError):
            store.upsert("bad", password_hash="一段明文")
        assert store.get("bad") is None

    def test_upsert_can_keep_existing_password(self):
        store.upsert("dave", password="orig")
        store.upsert("dave", nickname="新昵称", overwrite_password=False)
        assert store.verify("dave", "orig") is not None
        assert store.get("dave")["nickname"] == "新昵称"

    def test_set_password_and_delete(self):
        store.upsert("erin", password="old")
        store.set_password("erin", "new")
        assert store.verify("erin", "new") is not None
        assert store.verify("erin", "old") is None
        assert store.delete("erin") is True
        assert store.delete("erin") is False
        assert store.get("erin") is None

    def test_verify_upgrades_legacy_hash(self):
        """登录成功时把 Django 哈希升级为 scrypt —— 只做一次，且不破坏登录。"""
        store.upsert("frank", password_hash=_django_hash("legacy"))
        acc = store.verify("frank", "legacy", upgrade_hash=True)
        assert acc is not None
        stored = store.get("frank", with_password=True)["password"]
        assert stored.startswith("scrypt$")
        assert store.verify("frank", "legacy") is not None   # 升级后原口令仍可登

    def test_count_and_list(self):
        assert store.count() == 0
        store.upsert("u1", password="p")
        store.upsert("u2", password="p")
        assert store.count() == 2
        assert [a["username"] for a in store.list_all()] == ["u1", "u2"]


# ═══════════════════════════════════════
# 三、存量迁移
# ═══════════════════════════════════════


class TestLegacyImport:
    def test_import_creates_accounts(self):
        recs = [
            {"username": "s1", "nickname": "学生一", "role": "student",
             "password": _django_hash("pw")},
            {"username": "s2", "nickname": "学生二", "role": "admin",
             "password": _django_hash("pw")},
        ]
        stats = legacy.import_records(recs)
        assert stats["created"] == 2 and stats["unusable"] == 0
        assert store.verify("s1", "pw") is not None
        assert store.get("s2")["role"] == "admin"

    def test_import_is_idempotent(self):
        recs = [{"username": "s1", "role": "student", "password": _django_hash("pw")}]
        legacy.import_records(recs)
        stats = legacy.import_records(recs)
        assert stats["created"] == 0 and stats["kept"] == 1
        assert store.count() == 1

    def test_import_reports_unusable(self):
        """缺字段/坏哈希必须**如实计数**，不静默丢弃。"""
        recs = [
            {"username": "", "password": _django_hash("x")},
            {"username": "nopw"},
            {"username": "weird", "password": "plaintext-not-a-hash"},
            {"username": "good", "password": _django_hash("x")},
        ]
        stats = legacy.import_records(recs)
        assert stats["total"] == 4
        assert stats["created"] == 1
        assert stats["unusable"] == 3
        assert {r["reason"] for r in stats["reasons"]} == {
            "缺 username", "缺口令哈希", "口令格式无法识别",
        }

    def test_dry_run_writes_nothing(self):
        recs = [{"username": "s1", "password": _django_hash("pw")}]
        stats = legacy.import_records(recs, dry_run=True)
        assert stats["created"] == 1 and stats["dry_run"] is True
        assert store.count() == 0

    def test_load_dump_shapes(self, tmp_path):
        import json

        p = tmp_path / "dump.json"
        p.write_text(json.dumps({"accounts": [{"username": "a"}]}), encoding="utf-8")
        assert legacy.load_dump(p) == [{"username": "a"}]
        p.write_text(json.dumps([{"username": "b"}]), encoding="utf-8")
        assert legacy.load_dump(p) == [{"username": "b"}]
        p.write_text("not json", encoding="utf-8")
        with pytest.raises(legacy.LegacyImportError):
            legacy.load_dump(p)

    def test_load_dump_missing_file(self, tmp_path):
        with pytest.raises(legacy.LegacyImportError):
            legacy.load_dump(tmp_path / "nope.json")


# ═══════════════════════════════════════
# 四、登录端点：**不再依赖课表**
# ═══════════════════════════════════════


class TestLoginEndpoint:
    """这些用例全程不启动课表服务（8080）—— 这正是 P1 要证明的命题。"""

    def _client(self):
        from fastapi.testclient import TestClient
        from src.api.main import app

        return TestClient(app)

    def test_login_succeeds_without_timetable(self):
        store.upsert("stu", password="pw123", nickname="学生", role="student")
        r = self._client().post(
            "/api/auth/login", json={"username": "stu", "password": "pw123"}
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["username"] == "stu"
        from src.api import session as kexi_session
        assert kexi_session.COOKIE_NAME in r.cookies

    def test_wrong_password_does_not_leak_account_existence(self):
        store.upsert("stu", password="pw123")
        client = self._client()
        bad_pw = client.post("/api/auth/login", json={"username": "stu", "password": "x"})
        no_user = client.post("/api/auth/login", json={"username": "ghost", "password": "x"})
        assert bad_pw.json()["error"] == no_user.json()["error"] == "invalid_credentials"
        assert bad_pw.json()["detail"] == no_user.json()["detail"]

    def test_missing_credentials(self):
        r = self._client().post("/api/auth/login", json={"username": "", "password": ""})
        assert r.json()["error"] == "missing_credentials"

    def test_empty_account_db_says_so(self):
        """空账户库要给出可操作的错误码，不能笼统报「密码错误」。"""
        r = self._client().post("/api/auth/login", json={"username": "a", "password": "b"})
        assert r.json()["error"] == "accounts_empty"
        assert "migrate_accounts" in r.json()["detail"]

    def test_login_works_when_timetable_unreachable(self, monkeypatch):
        """**P1 的核心命题**：课表桥接不可达时，登录仍然成功。

        把桥接地址指到一个必然连不上的端口（127.0.0.1:9，discard 服务，
        本机不会监听）—— 若登录链路还有任何一处回落到课表，这条就会红。
        """
        from src.config import settings

        monkeypatch.setattr(settings, "timetable_base_url", "http://127.0.0.1:9")
        store.upsert("offline_stu", password="pw")
        r = self._client().post(
            "/api/auth/login", json={"username": "offline_stu", "password": "pw"}
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_gate_unchanged_by_p1(self):
        """门控不许被改松：未登录的业务端点仍然 401，受保护页面仍然 302。"""
        client = self._client()
        assert client.get("/api/system/stats").status_code == 401
        assert client.get("/console", follow_redirects=False).status_code == 302


# ═══════════════════════════════════════
# 四、会话 cookie 加固（2026-10-14 P5）
# ═══════════════════════════════════════


class TestSessionCookieHardening:
    """cookie 的三个标志必须各司其职，且 ``Secure`` **可配**。

    为什么 ``Secure`` 不能写死：本地是 ``http://127.0.0.1``，写死 true 会
    **直接登不进去**；公网是 HTTPS，写死 false 又让 cookie 有机会走明文。
    所以它必须跟随配置 —— 这里把"跟随"这件事钉住。
    """

    def _cookie_header(self, monkeypatch, *, secure: bool) -> str:
        from starlette.responses import Response

        from src.api import session as kexi_session
        from src.config import settings

        monkeypatch.setattr(settings, "session_cookie_secure", secure)
        resp = Response()
        kexi_session.set_cookie(resp, "dummy-token")
        return resp.headers.get("set-cookie", "").lower()

    def test_secure_follows_setting(self, monkeypatch):
        assert "secure" in self._cookie_header(monkeypatch, secure=True)
        assert "secure" not in self._cookie_header(monkeypatch, secure=False)

    def test_httponly_and_samesite_always_on(self, monkeypatch):
        for flag in (True, False):
            header = self._cookie_header(monkeypatch, secure=flag)
            assert "httponly" in header, f"Secure={flag} 时丢了 HttpOnly"
            assert "samesite=lax" in header, f"Secure={flag} 时丢了 SameSite"
