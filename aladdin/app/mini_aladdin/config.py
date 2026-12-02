"""配置加载:config.yaml 集中管理股票池、权重、风控阈值、API key、LLM 后端选择。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"

# 本地密钥从 .env 读(gitignore 已忽略)。override=False:已存在的环境变量优先,
# 这样 launchd / 手动 export / CI 注入的值都能覆盖文件,不会被 .env 悄悄压掉。
load_dotenv(PROJECT_ROOT / ".env", override=False)

_config_cache: dict[str, Any] | None = None


def load_config(path: str | Path | None = None, refresh: bool = False) -> dict[str, Any]:
    global _config_cache
    if _config_cache is not None and not refresh and path is None:
        return _config_cache
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(cfg_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if path is None:
        _config_cache = cfg
    return cfg


def db_path(cfg: dict[str, Any] | None = None) -> Path:
    # 公开部署用 ALADDIN_DB 指向不含持仓的评分快照,不改本机 config.yaml。
    override = os.environ.get("ALADDIN_DB")
    if override:
        return Path(override)
    cfg = cfg or load_config()
    p = Path(cfg["db_path"])
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def anthropic_api_key(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    return cfg["llm"]["claude"].get("api_key") or os.environ.get("ANTHROPIC_API_KEY", "")


def deepseek_api_key(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    return cfg["llm"]["deepseek"].get("api_key") or os.environ.get("DEEPSEEK_API_KEY", "")


def tushare_token(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_config()
    return cfg["data"].get("tushare_token") or os.environ.get("TUSHARE_TOKEN", "")
