"""配置加载。"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

from .logging import get_logger

logger = get_logger(__name__)

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def yaml_load(text: str):
    """使用 libyaml C 加速解析器（CSafeLoader）解析 YAML，不可用时自动退回 SafeLoader。"""
    return yaml.load(text, Loader=_YAML_LOADER)

# src/pansearch/core/config.py -> parents[3] 为仓库根目录
PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _resolve_config_dir() -> Path:
    env = os.environ.get("PANSEARCH_CONFIG")
    if env:
        return Path(env)
    primary = PROJECT_ROOT / "config"
    if primary.is_dir():
        return primary
    cwd_cfg = Path.cwd() / "config"
    if cwd_cfg.is_dir():
        return cwd_cfg
    return primary


def _resolve_cache_dir() -> Path:
    env = os.environ.get("PANSEARCH_CACHE")
    if env:
        return Path(env)
    return PROJECT_ROOT / ".cache"


CONFIG_DIR = _resolve_config_dir()
_INITIAL_CONFIG_DIR = CONFIG_DIR
CACHE_DIR = _resolve_cache_dir()
_INITIAL_CACHE_DIR = CACHE_DIR
DEFAULT_DB = CACHE_DIR / "index.sqlite3"


def config_dir() -> Path:
    """动态解析配置目录：PANSEARCH_CONFIG -> PROJECT_ROOT/config -> Path.cwd()/config。"""
    env = os.environ.get("PANSEARCH_CONFIG")
    if env:
        return Path(env)
    if CONFIG_DIR != _INITIAL_CONFIG_DIR:
        return Path(CONFIG_DIR)
    primary = PROJECT_ROOT / "config"
    if primary.is_dir():
        return primary
    cwd_cfg = Path.cwd() / "config"
    if cwd_cfg.is_dir():
        return cwd_cfg
    return primary


def cache_dir() -> Path:
    """动态解析缓存目录：读取 PANSEARCH_CACHE，否则回落到 PROJECT_ROOT/.cache。"""
    env = os.environ.get("PANSEARCH_CACHE")
    if env:
        return Path(env)
    if CACHE_DIR != _INITIAL_CACHE_DIR:
        return Path(CACHE_DIR)
    return PROJECT_ROOT / ".cache"


def verify_db_path() -> Path:
    return cache_dir() / "index.sqlite3"


def tg_index_db_path() -> Path:
    return cache_dir() / "tg_index.sqlite3"


def site_health_db_path() -> Path:
    return cache_dir() / "site_health.sqlite3"


def _load(name: str) -> dict:
    path = config_dir() / name
    if not path.exists():
        if name == "sources.yaml":
            logger.warning("配置文件不存在，将使用内置默认值：%s", path)
        return {}
    return yaml_load(path.read_text(encoding="utf-8")) or {}


@lru_cache(maxsize=1)
def sources_config() -> dict:
    return _load("sources.yaml")


@lru_cache(maxsize=1)
def errno_config() -> dict:
    return _load("baidu_errno.yaml")


@lru_cache(maxsize=1)
def pan_errno_config() -> dict:
    return _load("pan_errno.yaml")


@lru_cache(maxsize=1)
def alias_config() -> dict:
    return (_load("aliases.yaml").get("aliases") or {})


def reload_config() -> None:
    sources_config.cache_clear()
    errno_config.cache_clear()
    pan_errno_config.cache_clear()
    alias_config.cache_clear()


def source_cfg(name: str) -> dict:
    return (sources_config().get("sources") or {}).get(name, {})


def pan_priority() -> list[str]:
    return sources_config().get("pan_priority") or []


def verify_cfg() -> dict:
    return sources_config().get("verify") or {}


def scoring_cfg() -> dict:
    return sources_config().get("scoring") or {}


def errno_map(endpoint: str) -> dict[int, str]:
    raw = errno_config().get(endpoint) or {}
    out: dict[int, str] = {}
    for k, v in raw.items():
        try:
            out[int(k)] = str(v)
        except (TypeError, ValueError):
            continue
    return out


def errno_default() -> str:
    return errno_config().get("default", "unknown")


# --------------------------------------------------------------- 数值 / 布尔配置
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


def cfg_float(cfg: dict | None, key: str, default: float) -> float:
    """读数值配置：**只有"没配"才回落到默认值**，显式配的 0 是合法值。

    为什么要有这个统一入口：Python 里 0 / 0.0 是 falsy，`cfg.get(key) or default`
    会把用户显式写的 0 悄悄换成默认值。项目里已经踩到两次，症状都是"改了配置但不
    生效、也不报错"：
      * verify.retries: 0 被吃成 2（关不掉重试）
      * scoring.relaxed_penalty: 0 被吃成 0.5（想让补搜结果彻底垫底，实际只是降权）
    这类 bug 不崩溃、不写日志、测试也测不到，所以统一走这一个函数，而不是一处处
    补 `is None` 判断 —— 补漏一处就复发一次。
    """
    value = (cfg or {}).get(key)
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        # 配了非法值（比如 "abc"）时退回默认：宁可少一个配置生效，也不要整个搜索挂掉，但必须留痕。
        logger.warning("配置项 %r=%r 无法解析为数值，回落到默认值 %r", key, value, default)
        return float(default)


def cfg_int(cfg: dict | None, key: str, default: int) -> int:
    return int(cfg_float(cfg, key, default))


def cfg_bool(cfg: dict | None, key: str, default: bool = False) -> bool:
    """读布尔配置：只有 None / 空串才算"没配"（False 同样是显式选择）。"""
    value = (cfg or {}).get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    token = str(value).strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    logger.warning("配置项 %r=%r 无法解析为布尔值，回落到默认值 %r", key, value, default)
    return default


def verify_ttl_hours() -> float:
    """验活缓存 TTL（小时）：Web / CLI / 定时复验共用同一份默认值。"""
    return cfg_float(verify_cfg(), "cache_ttl_hours", 6.0)


__all__ = [
    "CACHE_DIR",
    "CONFIG_DIR",
    "DEFAULT_DB",
    "PROJECT_ROOT",
    "alias_config",
    "cache_dir",
    "cfg_bool",
    "cfg_float",
    "cfg_int",
    "config_dir",
    "errno_config",
    "errno_default",
    "errno_map",
    "pan_errno_config",
    "pan_priority",
    "reload_config",
    "scoring_cfg",
    "site_health_db_path",
    "source_cfg",
    "sources_config",
    "tg_index_db_path",
    "verify_cfg",
    "verify_db_path",
    "verify_ttl_hours",
    "yaml_load",
]
