"""全局配置 —— 所有模块的唯一配置来源。

设计约定（沿用项目既有风格）：
- 只定义一个 :class:`Settings`，字段名与环境变量同名（大小写不敏感），
  因此 `.env` 里的 ``CHAOXING_USERNAME`` 自动映射到 ``chaoxing_username``。
- 对外暴露两个访问名：``settings`` 与 ``config``（历史上两种写法都在用，
  保持别名以免改动调用方）。
- 路径类字段一律用 :class:`pathlib.Path`，相对路径以项目根为基准解析，
  避免"从哪个目录启动就解析到哪里"的老问题。

安全约定：
- 本文件**不**写入任何真实凭据；所有密钥只从环境变量 / `.env` 读取。

⚠️ **`.env` 必须同时灌进 `os.environ`（2026-10-14 的坑）**：
pydantic-settings 只把值放进 ``Settings`` 对象，**不会**写进 ``os.environ``；
而课表侧（Django）的 ``expected_token()`` 直接读 ``os.environ``。
若不显式加载，同一份 ``.env`` 会得出两个答案 —— 智能体侧看到 token，
课表侧看到空串，表现为「桥接一直 401，但配置看起来是对的」。
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: 仓库根目录（本文件位于 <root>/src/config.py）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: 把 `.env` 灌进进程环境变量（课表侧与任何 `os.environ` 读者都靠它）
#: ``override=False``：真实环境变量优先，便于容器/CI 覆盖。
load_dotenv(PROJECT_ROOT / ".env", override=False)


class Settings(BaseSettings):
    """应用配置。字段名即环境变量名（不区分大小写）。"""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- 项目路径 ----------
    project_root: Path = PROJECT_ROOT
    data_dir: Path = PROJECT_ROOT / "data"
    chroma_dir: Path = PROJECT_ROOT / "data" / "chroma_db"
    accounts_db_path: Path = PROJECT_ROOT / "data" / "accounts.db"

    #: `.env` 里叫 CHROMA_PERSIST_DIR，这里做别名兼容
    chroma_persist_dir: Path | None = None

    # ---------- 服务 ----------
    host: str = "0.0.0.0"
    port: int = 8000
    debug: bool = False
    log_level: str = "INFO"

    # ---------- LLM ----------
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    kimi_api_key: str = ""
    kimi_base_url: str = "https://api.moonshot.cn/v1"
    kimi_enabled: bool = False
    #: Kimi 侧的模型名。留空 = 尚未确认可用模型，此时指定 KIMI 的调用会显式回落 DeepSeek
    kimi_model: str = ""
    default_llm_model: str = "deepseek-flash"
    complex_llm_model: str = "deepseek-v4-pro"

    # ---------- LLM 配额 ----------
    llm_quota_enabled: bool = True
    llm_quota_per_hour: int = 60
    llm_quota_per_day: int = 500
    llm_quota_global_per_day: int = 3000

    # ---------- 会话 ----------
    session_secret: str = ""
    session_ttl: int = 86400
    session_cookie_secure: bool = False
    agent_bridge_token: str = ""

    # ---------- 超星学习通 ----------
    chaoxing_username: str = ""
    chaoxing_password: str = ""
    chaoxing_login_url: str = "https://passport2.chaoxing.com/login"
    chaoxing_base_url: str = "https://i.chaoxing.com"
    chaoxing_cookie: str = ""
    chaoxing_api_token: str = ""
    chaoxing_course_id: str = ""

    # ---------- 拾光课表（8080 侧，经 agent_bridge 访问）----------
    timetable_username: str = ""
    timetable_password: str = ""
    timetable_base_url: str = "http://127.0.0.1:8080"
    timetable_timeout: float = 10.0

    # ---------- 教学参数 ----------
    default_hours_per_day: float = 2.0
    period_minutes: int = 45

    # ---------- 审批 ----------
    approval_timeout: int = 300
    auto_approve: bool = False

    @field_validator("data_dir", "chroma_dir", "accounts_db_path", "project_root", mode="after")
    @classmethod
    def _absolutize(cls, v: Path) -> Path:
        """相对路径一律相对项目根解析，保证与启动目录无关。"""
        p = Path(v)
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()

    @property
    def resolved_chroma_dir(self) -> Path:
        """优先使用 CHROMA_PERSIST_DIR，回落到默认目录。"""
        base = self.chroma_persist_dir or self.chroma_dir
        p = Path(base)
        return p if p.is_absolute() else (PROJECT_ROOT / p).resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """返回进程内单例设置。"""
    return Settings()


#: 主访问名
settings: Settings = get_settings()

#: 历史别名（部分旧代码用 config.xxx）
config: Settings = settings

__all__ = ["Settings", "settings", "config", "get_settings", "PROJECT_ROOT"]
