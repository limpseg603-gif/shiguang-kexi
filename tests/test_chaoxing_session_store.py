"""连接器 ↔ 加密凭据存储的接缝测试（2026-09-20 P3-3）。

为什么要单独测这一层：这里出过真 bug。「``read_credential`` 返回
``(对象, 是否明文, 实际文件)``」，而 ``_load_storage_state`` 曾把中间两项解包反了
—— 于是「明文自动升级」分支拿一个 bool 当路径用，日志里只有一句
``'bool' object has no attribute 'unlink'`` 的 warning。

**故障被掩盖的原因值得记住**：``start()`` 会先跑一次 ``migrate_directory``，
明文在那一步就已经升级完，后面的冗余分支即使坏掉也不影响结果 ——
真实链路全绿，但代码里躺着一个坏掉的分支。所以这条接缝必须单独钉住，
不能指望端到端脚本替我们发现它。

测试用 tmp 目录替换 ``SESSION_DIR``（凭据目录同时也是密钥目录），
不碰 data/chaoxing_session 下的真实凭据。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from src.connectors.chaoxing import ChaoxingConnector, ConnectorError
from src.security import secret_store as ss


@pytest.fixture()
def connector(tmp_path, monkeypatch):
    """指向临时目录的连接器（不进浏览器、不碰真实凭据）。

    同时清掉可能存在的 KX_SECRET_KEY，保证走「本地密钥文件」这条主路径。
    """
    monkeypatch.delenv(ss.ENV_KEY_NAME, raising=False)
    conn = ChaoxingConnector()
    conn.SESSION_DIR = tmp_path
    tmp_path.mkdir(parents=True, exist_ok=True)
    return conn


def _plain_state(path, cookies=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"cookies": cookies or [{"name": "t", "value": "v"}], "origins": []}),
        encoding="utf-8",
    )


def test_paths_point_at_encrypted_credential(connector, tmp_path):
    assert connector.session_file == tmp_path / "state_student.json"
    assert connector.session_credential == tmp_path / "state_student.json.enc"


def test_no_credential_returns_none(connector):
    """没有凭据 = 首次使用，返回 None 让上层新建会话（这是正常路径）。"""
    assert connector._session_file_exists() is False
    assert connector._load_storage_state() is None


def test_plaintext_is_loaded_and_upgraded_in_place(connector, tmp_path):
    """明文存在时必须能读出来，并自动升级为密文 + 删除明文。

    这条用例正是上面那个 bug 的回归锁：解包顺序一旦写反，
    ``_upgrade_plaintext_session`` 会收到 bool，明文不会被删。
    """
    _plain_state(connector.session_file)

    state = connector._load_storage_state()

    assert state["cookies"] == [{"name": "t", "value": "v"}]
    assert not connector.session_file.exists(), "明文必须被删除"
    assert connector.session_credential.exists(), "必须生成密文"
    assert "cookies" not in connector.session_credential.read_text(encoding="utf-8")


def test_encrypted_credential_is_loaded(connector):
    ss.write_json(
        connector.session_credential,
        {"cookies": [{"name": "enc", "value": "1"}], "origins": []},
        directory=connector.SESSION_DIR,
    )

    state = connector._load_storage_state()
    assert state["cookies"] == [{"name": "enc", "value": "1"}]


def test_encrypted_credential_is_not_left_as_plaintext(connector):
    """恢复会话不能落明文临时文件 —— 磁盘上任何时刻都该只有密文。"""
    ss.write_json(
        connector.session_credential,
        {"cookies": [{"name": "a", "value": "b"}], "origins": []},
        directory=connector.SESSION_DIR,
    )

    connector._load_storage_state()

    leftovers = sorted(p.name for p in connector.SESSION_DIR.iterdir())
    assert leftovers == sorted(["state_student.json.enc", ss.KEY_FILE_NAME]), leftovers


def test_unreadable_credential_raises_instead_of_returning_none(connector, tmp_path):
    """文件在却解不开（密钥丢了）必须抛 —— 当成「没有会话」会把故障伪装成首次使用。"""
    other = tmp_path / "other_keys"
    ss.write_json(
        connector.session_credential,
        {"cookies": [], "origins": []},
        directory=other,
    )

    with pytest.raises(ConnectorError, match="无法解密"):
        connector._load_storage_state()


def test_missing_cookie_domains_reads_encrypted_credential(connector):
    """这条诊断路径也必须走统一入口 —— 否则永远只会返回「全都缺」。

    2026-10-26 口径更新：域匹配按 RFC 6265 父域覆盖子域（``.chaoxing.com``
    会发给 ``mooc2-ans.chaoxing.com``）。旧断言「有 ``.chaoxing.com`` 仍报缺
    mooc2-ans」锁的是被判定为误报的旧行为，已按新规则改写 —— 只有当
    主干域 cookie 真的不存在时才允许报缺。
    """
    ss.write_json(
        connector.session_credential,
        {
            "cookies": [
                {"name": "a", "domain": "i.chaoxing.com"},
            ],
            "origins": [],
        },
        directory=connector.SESSION_DIR,
    )

    missing = connector._missing_course_cookie_domains()

    assert "i.chaoxing.com" not in missing
    assert "mooc2-ans.chaoxing.com" in missing

    # 父域覆盖：补上 ``.chaoxing.com`` 后，mooc2-ans 不再被误报
    ss.write_json(
        connector.session_credential,
        {
            "cookies": [
                {"name": "a", "domain": "i.chaoxing.com"},
                {"name": "b", "domain": ".chaoxing.com"},
            ],
            "origins": [],
        },
        directory=connector.SESSION_DIR,
    )
    assert connector._missing_course_cookie_domains() == []


# ═══════════════════════════════════════
# 保存路径（真正的写盘行为）
# ═══════════════════════════════════════


class _FakeContext:
    """只实现 ``storage_state()`` 的假上下文 —— 不启动浏览器也能测保存逻辑。"""

    def __init__(self, state):
        self._state = state

    async def storage_state(self):
        return self._state


def test_save_session_writes_encrypted_and_purges_plaintext(connector):
    """保存必须写密文，并把明文时代的残留文件清掉。"""
    state = {"cookies": [{"name": "saved", "value": "SECRET_VALUE"}], "origins": []}
    _plain_state(connector.session_file)  # 模拟尚未迁移的明文残留
    connector._context = _FakeContext(state)

    asyncio.run(connector._save_session())

    assert not connector.session_file.exists(), "明文残留必须被清掉"
    raw = connector.session_credential.read_text(encoding="utf-8")
    assert "SECRET_VALUE" not in raw
    got, was_plain = ss.read_json(connector.session_credential, directory=connector.SESSION_DIR)
    assert got == state
    assert was_plain is False


def test_save_session_without_context_is_noop(connector):
    """没有上下文（未启动浏览器）时不该凭空生成凭据文件。"""
    asyncio.run(connector._save_session())
    assert not connector.session_credential.exists()
    assert not connector.session_file.exists()
