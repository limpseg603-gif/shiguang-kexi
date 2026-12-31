"""凭据加密存储测试（2026-09-20 P3-3）。

覆盖：
  * 加解密往返、密文不含明文痕迹、同一明文两次加密结果不同（nonce 每次都新）
  * 篡改检测（密文 / MAC / 算法字段）、错密钥、缺密钥 —— 都必须**抛错**，
    不能返回空值（生产路径禁止静默降级，见 src/security/secret_store.py 模块头）
  * 明文兼容读（迁移期的关键：不能让老凭据读不出来）
  * 明文迁移：在用凭据升级后删明文、历史凭据加密归档、老环境接管、幂等
  * 原子写不残留 .tmp

测试全部用 tmp 目录传 ``directory=``，**绝不触碰 data/chaoxing_session 下的真实凭据**。
"""

from __future__ import annotations

import json

import pytest

from src.security import secret_store as ss


@pytest.fixture()
def keydir(tmp_path):
    """独立密钥目录（避免测试互相干扰、也避免碰到真实密钥）。"""
    return tmp_path / "credentials"


# ═══════════════════════════════════════
# 原语
# ═══════════════════════════════════════


def test_roundtrip_and_no_plaintext_leak(keydir):
    secret = b"cookie=SECRET_TOKEN_VALUE; uid=20240001"
    env = ss.encrypt_bytes(secret, directory=keydir)

    assert ss.decrypt_bytes(env, directory=keydir) == secret

    blob = json.dumps(env, ensure_ascii=False)
    assert "SECRET_TOKEN_VALUE" not in blob
    assert "20240001" not in blob
    # 信封要能自证身份，否则读的时候无法判断该不该解密
    assert env["format"] == ss.FORMAT
    assert ss.is_envelope(env)


def test_same_plaintext_encrypts_differently_each_time(keydir):
    """nonce/salt 每次新生成 —— 否则相同明文会产生相同密文，可被比对。"""
    a = ss.encrypt_bytes(b"same", directory=keydir)
    b = ss.encrypt_bytes(b"same", directory=keydir)
    assert a["ciphertext"] != b["ciphertext"]
    assert a["nonce"] != b["nonce"]


def test_empty_plaintext_roundtrip(keydir):
    env = ss.encrypt_bytes(b"", directory=keydir)
    assert ss.decrypt_bytes(env, directory=keydir) == b""


def test_large_payload_roundtrip(keydir):
    """跨多个密钥流分块（每块 32 字节）的路径。"""
    payload = bytes(range(256)) * 200  # 51200 字节
    env = ss.encrypt_bytes(payload, directory=keydir)
    assert ss.decrypt_bytes(env, directory=keydir) == payload


# ═══════════════════════════════════════
# 必须失败的情形
# ═══════════════════════════════════════


def test_tampered_ciphertext_rejected(keydir):
    env = ss.encrypt_bytes(b"original", directory=keydir)
    env["ciphertext"] = ss._b64(b"\x00" * 16)
    with pytest.raises(ss.SecretStoreError):
        ss.decrypt_bytes(env, directory=keydir)


def test_tampered_mac_rejected(keydir):
    env = ss.encrypt_bytes(b"original", directory=keydir)
    env["mac"] = ss._b64(b"\x00" * 32)
    with pytest.raises(ss.SecretStoreError):
        ss.decrypt_bytes(env, directory=keydir)


def test_downgraded_algorithm_rejected(keydir):
    """算法字段参与 MAC 之外还要显式校验 —— 否则可被改成弱算法。"""
    env = ss.encrypt_bytes(b"original", directory=keydir)
    env["alg"] = "none"
    with pytest.raises(ss.SecretStoreError, match="不支持的加密参数"):
        ss.decrypt_bytes(env, directory=keydir)


def test_wrong_key_rejected(keydir, tmp_path):
    env = ss.encrypt_bytes(b"original", directory=keydir)
    other = tmp_path / "other_keys"
    with pytest.raises(ss.SecretStoreError):
        ss.decrypt_bytes(env, directory=other)


def test_missing_key_raises_and_creates_nothing(keydir):
    """探测不该凭空造密钥 —— 否则「本该报错」会变成「静默新建」。"""
    with pytest.raises(ss.SecretStoreError):
        ss._master_key(directory=keydir, create=False)
    assert not ss.key_path(keydir).exists()


def test_not_an_envelope_rejected(keydir):
    with pytest.raises(ss.SecretStoreError, match="信封"):
        ss.decrypt_bytes({"cookies": []}, directory=keydir)


def test_broken_base64_rejected(keydir):
    env = ss.encrypt_bytes(b"original", directory=keydir)
    env["salt"] = "这不是 base64!!!"
    with pytest.raises(ss.SecretStoreError, match="编码损坏"):
        ss.decrypt_bytes(env, directory=keydir)


def test_corrupt_json_raises(keydir):
    path = ss.credential_path(keydir / "state_student.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ 不是合法 json", encoding="utf-8")
    with pytest.raises(ss.SecretStoreError, match="不是合法 JSON"):
        ss.read_json(path, directory=keydir)


# ═══════════════════════════════════════
# 文件读写与明文兼容
# ═══════════════════════════════════════


def test_write_read_encrypted_json(keydir):
    base = keydir / "state_student.json"
    obj = {"cookies": [{"name": "a", "value": "b"}], "origins": []}

    ss.write_json(ss.credential_path(base), obj, directory=keydir)
    raw = ss.credential_path(base).read_text(encoding="utf-8")
    assert "cookies" not in raw  # 键名都不该出现

    got, was_plain = ss.read_json(ss.credential_path(base), directory=keydir)
    assert got == obj
    assert was_plain is False


def test_atomic_write_leaves_no_tmp(keydir):
    base = keydir / "state_student.json"
    ss.write_json(ss.credential_path(base), {"a": 1}, directory=keydir)
    assert not list(keydir.glob("*.tmp"))


def test_plaintext_is_readable_for_migration(keydir):
    """迁移期的核心保证：老明文凭据必须照样读得出来，且被标记为明文。"""
    base = keydir / "state_student.json"
    base.parent.mkdir(parents=True, exist_ok=True)
    obj = {"cookies": [{"name": "x"}], "origins": []}
    base.write_text(json.dumps(obj), encoding="utf-8")

    got, was_plain, used = ss.read_credential(base, directory=keydir)
    assert got == obj
    assert was_plain is True
    assert used == base


def test_encrypted_takes_priority_over_plaintext(keydir):
    base = keydir / "state_student.json"
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text(json.dumps({"from": "plain"}), encoding="utf-8")
    ss.write_json(ss.credential_path(base), {"from": "enc"}, directory=keydir)

    got, was_plain, used = ss.read_credential(base, directory=keydir)
    assert got == {"from": "enc"}
    assert was_plain is False
    assert used.name == "state_student.json.enc"


def test_credential_exists_covers_both_forms(keydir):
    base = keydir / "state_student.json"
    assert ss.credential_exists(base) is False
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text("{}", encoding="utf-8")
    assert ss.credential_exists(base) is True
    base.unlink()
    ss.write_json(ss.credential_path(base), {}, directory=keydir)
    assert ss.credential_exists(base) is True


def test_missing_credential_raises(keydir):
    with pytest.raises(ss.SecretStoreError, match="不存在"):
        ss.read_credential(keydir / "state_student.json", directory=keydir)


# ═══════════════════════════════════════
# 明文迁移
# ═══════════════════════════════════════


def _write_plain(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def test_migrate_upgrades_active_and_removes_plaintext(keydir, tmp_path):
    d = tmp_path / "creds"
    _write_plain(d / "state_student.json", {"cookies": [{"name": "t"}], "origins": []})

    report = ss.migrate_directory(d)

    assert report["errors"] == []
    assert report["migrated"] == ["state_student.json → state_student.json.enc"]
    assert not (d / "state_student.json").exists()  # 明文必须消失
    got, was_plain = ss.read_json(d / "state_student.json.enc", directory=d)
    assert got["cookies"] == [{"name": "t"}]
    assert was_plain is False


def test_migrate_archives_historical_files_without_deleting_data(tmp_path):
    d = tmp_path / "creds"
    _write_plain(d / "state_student.json", {"cookies": []})
    _write_plain(d / "state.json", {"cookies": [{"name": "legacy"}], "origins": []})
    _write_plain(d / "state_teacher.json", {"cookies": [{"name": "teacher"}], "origins": []})

    report = ss.migrate_directory(d)

    assert sorted(x.split(" → ")[0] for x in report["archived"]) == [
        "state.json",
        "state_teacher.json",
    ]
    assert not (d / "state.json").exists()
    # 数据本身不删 —— 只把明文风险消掉，处置权留给用户
    archived = json.loads(
        (d / ss.RETIRED_DIR_NAME / "state_teacher.json.enc").read_text(encoding="utf-8")
    )
    assert ss.is_envelope(archived)
    got, _ = ss.read_json(d / ss.RETIRED_DIR_NAME / "state_teacher.json.enc", directory=d)
    assert got["cookies"] == [{"name": "teacher"}]


def test_migrate_adopts_legacy_when_no_active_credential(tmp_path):
    """老环境只有 state.json 时，它就是在用凭据 —— 不能被当历史件归档。"""
    d = tmp_path / "creds"
    _write_plain(d / "state.json", {"cookies": [{"name": "only-one"}], "origins": []})

    report = ss.migrate_directory(d)

    assert report["adopted"] == ["state.json → state_student.json.enc（该环境只有这一份会话）"]
    assert report["archived"] == []
    got, _ = ss.read_json(d / "state_student.json.enc", directory=d)
    assert got["cookies"] == [{"name": "only-one"}]


def test_migrate_is_idempotent(tmp_path):
    d = tmp_path / "creds"
    _write_plain(d / "state_student.json", {"cookies": []})
    _write_plain(d / "state_teacher.json", {"cookies": []})

    first = ss.migrate_directory(d)
    second = ss.migrate_directory(d)

    assert first["migrated"] and first["archived"]
    assert second["migrated"] == [] and second["archived"] == [] and second["errors"] == []
    assert not list(d.glob("*.json"))  # 顶层不允许再出现明文


def test_migrate_ignores_subdirectories(tmp_path):
    """只扫顶层 —— 不能误伤 browser_data/ 里 Chrome 自己的文件。"""
    d = tmp_path / "creds"
    nested = d / "browser_data" / "Default"
    _write_plain(nested / "state_student.json", {"cookies": [{"name": "chrome"}]})

    report = ss.migrate_directory(d)

    assert report["migrated"] == []
    assert (nested / "state_student.json").exists()


def test_migrate_missing_dir_is_noop(tmp_path):
    report = ss.migrate_directory(tmp_path / "not-there")
    assert report["migrated"] == [] and report["errors"] == []


def test_migrate_keeps_plaintext_when_roundtrip_fails(tmp_path, monkeypatch):
    """往返校验失败时必须保留明文 —— 宁可留一个已知问题，也不能弄丢唯一凭据。

    构造方式：让「读明文」正常、「读回密文核对」返回不同内容 ——
    这正是真实故障（写坏了/加解密不一致）在代码里的样子。
    """
    d = tmp_path / "creds"
    _write_plain(d / "state_student.json", {"cookies": [{"name": "t"}]})

    original_read = ss.read_json
    calls = {"n": 0}

    def fake_read(path, *, directory=None):
        calls["n"] += 1
        obj, was_plain = original_read(path, directory=directory)
        if calls["n"] == 1:
            return obj, was_plain
        return {"不一样的内容": True}, False

    monkeypatch.setattr(ss, "read_json", fake_read)
    report = ss.migrate_directory(d)

    assert report["errors"], "往返校验失败必须记录为错误"
    assert (d / "state_student.json").exists(), "明文必须保留"
    assert not (d / "state_student.json.enc").exists(), "写坏的密文必须清掉"


# ═══════════════════════════════════════
# 密钥来源
# ═══════════════════════════════════════


def test_key_source_reports_env_file_none(keydir, monkeypatch):
    monkeypatch.delenv(ss.ENV_KEY_NAME, raising=False)
    assert ss.key_source(keydir) == "none"

    ss._master_key(directory=keydir)  # 生成
    assert ss.key_source(keydir) == "file"
    assert ss.key_fingerprint(keydir)

    monkeypatch.setenv(ss.ENV_KEY_NAME, "a-passphrase-from-env")
    assert ss.key_source(keydir) == "env"


def test_env_key_decrypts_what_env_key_encrypted(keydir, monkeypatch):
    monkeypatch.setenv(ss.ENV_KEY_NAME, "passphrase-1")
    env = ss.encrypt_bytes(b"x", directory=keydir)
    monkeypatch.setenv(ss.ENV_KEY_NAME, "passphrase-2")
    with pytest.raises(ss.SecretStoreError):
        ss.decrypt_bytes(env, directory=keydir)
