"""凭据加密存储 —— scrypt 派生 + HMAC 认证加密（纯标准库）。

## 为什么是这套方案

项目要求「离线可跑、零外部依赖」，因此不引 ``cryptography``。凭据是
**低熵、短小、一次性写入**的数据，用标准库拼一个认证加密足够：

1. **密钥派生**：``hashlib.scrypt`` 以每个文件独立的 salt 派生 64 字节，
   前 32 字节作加密密钥、后 32 字节作认证密钥。scrypt 内存硬，能显著抬高
   离线爆破成本 —— 这是选择它而不是 PBKDF2 的原因。
2. **加密**：以 HMAC-SHA256 生成的密钥流做 CTR 式异或。凭据是小文件，
   不需要分组模式与填充，异或流足够且实现上不留填充侧信道。
3. **认证**：对「版本头 + 密文」计算 HMAC-SHA256（Encrypt-then-MAC）。
   校验失败**抛错**，绝不返回半截明文 —— 否则「密文损坏」会被伪装成
   「没有登录态」，进而静默新建空会话。

## 密钥存放在哪

优先级：**环境变量 > 目录密钥文件**。

* 环境变量 ``KEXI_STORE_KEY``（:data:`ENV_KEY_NAME`）：口令经 SHA-256 定长化
  成 32 字节主密钥，**不落盘**。同一口令才能解开同一批密文 —— 换口令即解不开，
  这是测试锁定的行为（``test_env_key_decrypts_what_env_key_encrypted``）。
* 否则**按目录一份**：``<directory>/.store_key``（32 字节，十六进制文本）。
  之所以按目录而不是全局一份，是因为凭据目录本身已经是隔离边界 ——
  测试把目录指到临时路径时，密钥也随之隔离，不会污染真实凭据。

## 磁盘上允许出现的东西

* ``.enc`` 密文（v2 信封：``format``/``alg``/``salt``/``nonce``/``ciphertext``/``mac``，
  base64 编码；``alg`` 参与 MAC 之外还要**显式校验**，防被改成弱算法）；
* 尚未迁移的**历史明文**（v1 信封 ``_enc`` 与裸 JSON 都保留读取兼容，
  下次保存即升级为 v2）；
* ``retired/`` 子目录：历史遗留命名的凭据（``state.json`` 等）加密归档于此，
  数据不删，处置权留给用户。

:func:`migrate_directory` 负责把明文升级为密文（往返校验通过才删明文），
升级失败时**保留明文并如实报告**，不静默丢数据。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from src.config import settings

__all__ = [
    "SecretStoreError",
    "FORMAT",
    "ENV_KEY_NAME",
    "RETIRED_FILES",
    "RETIRED_DIR_NAME",
    "ENCRYPTED_SUFFIX",
    "session_dir",
    "key_path",
    "key_source",
    "key_fingerprint",
    "credential_path",
    "credential_exists",
    "is_envelope",
    "encrypt_bytes",
    "decrypt_bytes",
    "write_json",
    "read_json",
    "read_credential",
    "migrate_directory",
]

#: 密文文件后缀。``state_student.json`` → ``state_student.json.enc``
ENCRYPTED_SUFFIX = ".enc"

#: 历史遗留、已被新命名取代的文件名。迁移时加密归档到 :data:`RETIRED_DIR_NAME`，
#: 不再作为活动凭据。索引 0 被 ``src.connectors.chaoxing`` 直接引用为
#: 「T6a 学生会话文件」，改名前先改调用方。
RETIRED_FILES: tuple[str, ...] = ("state.json", "state_teacher.json")

#: 历史遗留文件归档子目录（相对凭据目录）
RETIRED_DIR_NAME = "retired"

#: v2 信封标记。用于识别「这是密文」（不依赖文件后缀，避免改名即失配）。
FORMAT = "kexi-enc-v2"
#: v1 信封标记（历史数据读取兼容；新写入一律 v2）
_LEGACY_MARK = "kexi-enc-v1"

#: 环境变量密钥的口令来源
ENV_KEY_NAME = "KEXI_STORE_KEY"

#: v2 信封的算法标识。解密前显式校验 —— 它同时参与 MAC，但 MAC 只证明
#: 「没被改过」，不证明「算法是允许的」；两道都要有。
_ALG = "scrypt-hmac-ctr"

#: 密钥文件名与长度
_KEY_NAME = ".store_key"
#: :data:`_KEY_NAME` 的公开别名（诊断/测试用：目录里应当出现哪些文件）
KEY_FILE_NAME = _KEY_NAME
_KEY_BYTES = 32

#: scrypt 参数：n=2^14 约 16 MB 内存，单次约 30 ms —— 交互可接受，
#: 又能把暴力破解成本抬高约四个数量级。
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1


class SecretStoreError(RuntimeError):
    """凭据无法加密/解密（密钥缺失、密文损坏、被篡改）。"""


# ═══════════════════════════════════════
# 编码原语
# ═══════════════════════════════════════

def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any) -> bytes:
    """base64 解码；坏编码**抛错**（调用方统一包装成「编码损坏」）。"""
    try:
        return base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"base64 编码损坏：{value!r}") from exc


# ═══════════════════════════════════════
# 目录与密钥
# ═══════════════════════════════════════

def session_dir() -> Path:
    """凭据目录。派生自 ``settings.data_dir``，与启动目录无关。

    刻意每次调用都重新读 ``settings``：测试会 monkeypatch 本函数把目录
    指到临时路径，若在这里缓存结果，替换就会失效。
    """
    return Path(settings.data_dir) / "chaoxing_session"


def key_path(directory: Path) -> Path:
    """该目录的密钥文件路径。"""
    return Path(directory) / _KEY_NAME


def key_source(directory: Path) -> str:
    """当前生效的主密钥来源：``"env"`` > ``"file"`` > ``"none"``。

    供诊断与界面展示 —— 「这批密文是拿什么加密的」必须问得出答案，
    否则换环境时没人知道为什么凭据突然解不开。
    """
    if (os.environ.get(ENV_KEY_NAME) or "").strip():
        return "env"
    if key_path(directory).exists():
        return "file"
    return "none"


def key_fingerprint(directory: Path) -> str:
    """主密钥的指纹（SHA-256 前 16 位十六进制）。

    用途：不泄露密钥本身的前提下，让两处环境可以比对「是不是同一把钥匙」。
    没有可用密钥时返回空串。
    """
    try:
        master = _master_key(directory, create=False)
    except SecretStoreError:
        return ""
    return hashlib.sha256(master).hexdigest()[:16]


def _master_key(directory: Path, create: bool = True) -> bytes:
    """取该目录的主密钥。

    * 环境变量 ``ENV_KEY_NAME`` 有口令 → 口令 SHA-256 定长化（不落盘、
      不生成密钥文件 —— 探测模式 ``create=False`` 也绝不造东西）；
    * 否则读目录密钥文件（损坏即抛错，**不静默换新** —— 换新密钥等于把
      所有既有密文变成永久垃圾，且现场无人知道）；
    * 都没有：``create=True`` 生成并落盘；``create=False`` 抛错。
    """
    passphrase = (os.environ.get(ENV_KEY_NAME) or "").strip()
    if passphrase:
        return hashlib.sha256(passphrase.encode("utf-8")).digest()

    directory = Path(directory)
    path = key_path(directory)
    if path.exists():
        raw = path.read_text(encoding="utf-8").strip()
        try:
            key = bytes.fromhex(raw)
        except ValueError as exc:
            raise SecretStoreError(
                f"密钥文件损坏（非十六进制）：{path}"
            ) from exc
        if len(key) != _KEY_BYTES:
            raise SecretStoreError(
                f"密钥文件长度不对：{path}（期望 {_KEY_BYTES} 字节，实际 {len(key)}）"
            )
        return key

    if not create:
        raise SecretStoreError(f"凭据目录还没有密钥：{path}")

    directory.mkdir(parents=True, exist_ok=True)
    key = os.urandom(_KEY_BYTES)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(key.hex(), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # pragma: no cover - Windows ACL 走另一套机制
        pass
    os.replace(tmp, path)
    logger.info(f"已生成凭据目录密钥：{path.name}")
    return key


# ═══════════════════════════════════════
# 加解密原语
# ═══════════════════════════════════════

def _derive(master: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """scrypt 派生 (加密密钥, 认证密钥)。"""
    material = hashlib.scrypt(
        master,
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=64,
    )
    return material[:32], material[32:]


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 计数器模式密钥流。"""
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def is_envelope(value: Any) -> bool:
    """判断 ``value`` 是不是 v2 加密信封。"""
    return isinstance(value, dict) and value.get("format") == FORMAT


def encrypt_bytes(plaintext: bytes, *, directory: Path) -> dict[str, Any]:
    """把任意字节串加密成 v2 信封（主密钥取自 ``directory``）。"""
    master = _master_key(Path(directory))
    return _encrypt(bytes(plaintext), master)


def decrypt_bytes(envelope: dict[str, Any], *, directory: Path) -> bytes:
    """解出 v2 信封的明文字节串。篡改 / 错密钥 / 弱算法一律**抛错**。"""
    directory = Path(directory)
    if not is_envelope(envelope):
        if isinstance(envelope, dict) and envelope.get("_enc") == _LEGACY_MARK:
            # 历史 v1 信封：读取兼容，密钥同样取自该目录
            return _decrypt_legacy(envelope, _master_key(directory), str(directory))
        raise SecretStoreError("不是加密信封：缺少 format 标记")
    return _decrypt_v2(envelope, _master_key(directory), str(directory))


def _encrypt(plaintext: bytes, master: bytes) -> dict[str, Any]:
    salt = os.urandom(16)
    nonce = os.urandom(16)
    enc_key, mac_key = _derive(master, salt)
    stream = _keystream(enc_key, nonce, len(plaintext))
    cipher = bytes(a ^ b for a, b in zip(plaintext, stream))
    salt_b64, nonce_b64, ct_b64 = _b64(salt), _b64(nonce), _b64(cipher)
    header = f"{FORMAT}|{_ALG}|{salt_b64}|{nonce_b64}".encode()
    mac = hmac.new(mac_key, header + cipher, hashlib.sha256).digest()
    return {
        "format": FORMAT,
        "alg": _ALG,
        "salt": salt_b64,
        "nonce": nonce_b64,
        "ciphertext": ct_b64,
        "mac": _b64(mac),
    }


def _decrypt_v2(envelope: dict[str, Any], master: bytes, where: str) -> bytes:
    alg = envelope.get("alg")
    if alg != _ALG:
        raise SecretStoreError(f"不支持的加密参数：{alg!r}（期望 {_ALG}）—— {where}")
    try:
        salt = _unb64(envelope["salt"])
        nonce = _unb64(envelope["nonce"])
        cipher = _unb64(envelope["ciphertext"])
        mac = _unb64(envelope["mac"])
    except KeyError as exc:
        raise SecretStoreError(f"密文信封结构不完整：{where}") from exc
    except ValueError as exc:
        raise SecretStoreError(f"密文字段编码损坏：{exc} —— {where}") from exc

    enc_key, mac_key = _derive(master, salt)
    header = f"{FORMAT}|{_ALG}|{_b64(salt)}|{_b64(nonce)}".encode()
    expect = hmac.new(mac_key, header + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(expect, mac):
        raise SecretStoreError(
            f"密文认证失败（密钥不匹配或被篡改）：{where}"
        )
    stream = _keystream(enc_key, nonce, len(cipher))
    return bytes(a ^ b for a, b in zip(cipher, stream))


def _decrypt_legacy(envelope: dict[str, Any], master: bytes, where: str) -> bytes:
    """v1 信封（``_enc: kexi-enc-v1``，hex 编码字段）的读取兼容路径。"""
    try:
        salt = bytes.fromhex(str(envelope["salt"]))
        nonce = bytes.fromhex(str(envelope["nonce"]))
        cipher = bytes.fromhex(str(envelope["ct"]))
        mac = bytes.fromhex(str(envelope["mac"]))
    except (KeyError, ValueError) as exc:
        raise SecretStoreError(f"密文信封结构不完整：{where}") from exc

    enc_key, mac_key = _derive(master, salt)
    header = f"{_LEGACY_MARK}|{salt.hex()}|{nonce.hex()}".encode()
    expect = hmac.new(mac_key, header + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(expect, mac):
        raise SecretStoreError(
            f"密文认证失败（密钥不匹配或被篡改）：{where}"
        )
    stream = _keystream(enc_key, nonce, len(cipher))
    return bytes(a ^ b for a, b in zip(cipher, stream))


# ═══════════════════════════════════════
# 路径推导
# ═══════════════════════════════════════

def credential_path(base: Path) -> Path:
    """逻辑基名 → 密文路径（``x.json`` → ``x.json.enc``）。"""
    base = Path(base)
    if base.name.endswith(ENCRYPTED_SUFFIX):
        return base
    return base.with_name(base.name + ENCRYPTED_SUFFIX)


def credential_exists(base: Path) -> bool:
    """密文或尚未迁移的明文，任一存在即算「有凭据」。"""
    base = Path(base)
    return credential_path(base).exists() or base.exists()


# ═══════════════════════════════════════
# 读写
# ═══════════════════════════════════════

def write_json(path: Path, payload: Any, directory: Optional[Path] = None) -> Path:
    """把 ``payload`` 加密写入 ``path``（原子替换），返回实际路径。"""
    path = Path(path)
    directory = Path(directory) if directory is not None else path.parent
    master = _master_key(directory)
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    envelope = _encrypt(plaintext, master)

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(envelope), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:  # pragma: no cover
        pass
    os.replace(tmp, path)
    return path


def read_json(path: Path, directory: Optional[Path] = None) -> tuple[Any, bool]:
    """读出 ``path``。

    返回 ``(payload, was_plain)``：

    * 密文（v2 或 v1 信封）→ ``was_plain=False``；
    * 历史明文 → ``was_plain=True``，调用方据此触发加密升级。

    文件不存在 → :class:`SecretStoreError`（「文件在不在」应由
    :func:`credential_exists` 判断，走到这里还缺就是真的缺失）。
    """
    path = Path(path)
    if not path.exists():
        raise SecretStoreError(f"凭据文件不存在：{path}")
    raw = path.read_text(encoding="utf-8")
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SecretStoreError(f"凭据文件不是合法 JSON：{path}") from exc

    if isinstance(loaded, dict) and (
        loaded.get("format") == FORMAT or loaded.get("_enc") == _LEGACY_MARK
    ):
        directory = Path(directory) if directory is not None else path.parent
        master = _master_key(directory)
        if loaded.get("format") == FORMAT:
            plain = _decrypt_v2(loaded, master, str(path))
        else:
            plain = _decrypt_legacy(loaded, master, str(path))
        try:
            return json.loads(plain.decode("utf-8")), False
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SecretStoreError(f"密文解出的内容不是合法 JSON：{path}") from exc
    return loaded, True


def read_credential(
    base: Path, directory: Optional[Path] = None
) -> tuple[Any, bool, Path]:
    """按**逻辑基名**读凭据，返回 ``(payload, was_plain, 实际文件)``。

    优先密文；没有密文再看明文（为 T6a 时代遗留文件保留读路径）。
    两者都没有 → :class:`SecretStoreError`。
    """
    base = Path(base)
    enc = credential_path(base)
    if enc.exists():
        payload, was_plain = read_json(enc, directory=directory)
        return payload, was_plain, enc
    if base.exists():
        payload, was_plain = read_json(base, directory=directory)
        return payload, was_plain, base
    raise SecretStoreError(f"凭据文件不存在：{enc.name} / {base.name}")


# ═══════════════════════════════════════
# 明文迁移
# ═══════════════════════════════════════

def _migrate_one(plain: Path, directory: Path) -> tuple[str, str]:
    """加密单个明文文件，返回 (归类, 描述)。

    归类 ∈ {``migrated``, ``adopted``, ``errors``}。读明文也走
    :func:`read_json`（而不是直接读文件），保证「读」与「核对」走同一条路。
    """
    enc = credential_path(plain)
    try:
        payload, _was_plain = read_json(plain, directory=directory)
    except SecretStoreError as exc:
        return "errors", f"{plain.name}: 读取失败（{exc}）"

    if enc.exists():
        # 已有密文：只要内容一致就承认它，并清掉明文
        try:
            existing, _ = read_json(enc, directory=directory)
        except SecretStoreError as exc:
            return "errors", f"{plain.name}: 既有密文无法解密（{exc}），保留明文"
        if existing != payload:
            return (
                "errors",
                f"{plain.name}: 既有密文与明文内容不一致，保留两者待人工确认",
            )
        plain.unlink()
        return "adopted", f"{plain.name} → {enc.name}（既有密文一致，已删明文）"

    write_json(enc, payload, directory=directory)
    back, _ = read_json(enc, directory=directory)
    if back != payload:
        enc.unlink(missing_ok=True)
        return "errors", f"{plain.name}: 往返校验不一致，保留明文"
    plain.unlink()
    return "migrated", f"{plain.name} → {enc.name}"


def _archive_one(plain: Path, directory: Path) -> tuple[str, str]:
    """把历史遗留明文加密归档到 ``retired/`` 子目录，返回 (归类, 描述)。

    数据本身不删（密文留在 ``retired/``），只消掉顶层明文风险 ——
    处置权留给用户。
    """
    target_dir = directory / RETIRED_DIR_NAME
    target = target_dir / (plain.name + ENCRYPTED_SUFFIX)
    try:
        payload, _ = read_json(plain, directory=directory)
        write_json(target, payload, directory=directory)
        back, _ = read_json(target, directory=directory)
        if back != payload:
            target.unlink(missing_ok=True)
            return "errors", f"{plain.name}: 归档往返校验不一致，保留明文"
        plain.unlink()
        return "archived", f"{plain.name} → {target.name}"
    except (OSError, json.JSONDecodeError, SecretStoreError) as exc:
        return "errors", f"{plain.name}: 归档失败（{exc}）"


def _adopt_legacy(plain: Path, directory: Path) -> tuple[str, str]:
    """老环境只有 ``state.json`` 时，它就是在用凭据 —— 收养为学生会话。"""
    enc = credential_path(directory / "state_student.json")
    try:
        payload, _ = read_json(plain, directory=directory)
        write_json(enc, payload, directory=directory)
        back, _ = read_json(enc, directory=directory)
        if back != payload:
            enc.unlink(missing_ok=True)
            return "errors", f"{plain.name}: 收养往返校验不一致，保留明文"
        plain.unlink()
        return "adopted", f"{plain.name} → {enc.name}（该环境只有这一份会话）"
    except (OSError, json.JSONDecodeError, SecretStoreError) as exc:
        return "errors", f"{plain.name}: 收养失败（{exc}）"


def migrate_directory(directory: Optional[Path] = None) -> dict[str, list[str]]:
    """把目录下的明文凭据升级为密文（幂等）。

    返回 ``{"migrated": [...], "adopted": [...], "archived": [...], "errors": [...]}``，
    与调用方的日志分支一一对应。**任何单个文件失败都不影响其他文件**，
    失败项写进 ``errors`` 并保留明文，供人工处理。

    * 在用命名的明文 → 升级为同名 ``.enc``（``migrated``）；
    * 目录里**只有** ``state.json`` 一个明文凭据 → 它就是在用凭据，
      收养为 ``state_student.json.enc``（``adopted``）；
    * 其余历史遗留命名（``RETIRED_FILES``）→ 加密归档进 ``retired/``
      （``archived``），数据不删。
    """
    directory = Path(directory) if directory is not None else session_dir()
    report: dict[str, list[str]] = {
        "migrated": [],
        "adopted": [],
        "archived": [],
        "errors": [],
    }
    if not directory.exists():
        return report

    plains = sorted(p for p in directory.glob("*.json") if p.is_file())
    active = [p for p in plains if p.name not in RETIRED_FILES]
    retired = [p for p in plains if p.name in RETIRED_FILES]

    for path in active:
        where, detail = _migrate_one(path, directory)
        report[where].append(detail)

    if retired and not active:
        # 只有遗留文件时，state.json 是「正在用的」学生会话 → 收养，不归档
        state_json = next((p for p in retired if p.name == "state.json"), None)
        if state_json is not None and not credential_path(
            directory / "state_student.json"
        ).exists():
            where, detail = _adopt_legacy(state_json, directory)
            report[where].append(detail)
            retired = [p for p in retired if p is not state_json]

    for path in retired:
        where, detail = _archive_one(path, directory)
        report[where].append(detail)

    return report
