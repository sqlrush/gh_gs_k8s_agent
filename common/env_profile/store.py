"""环境档案本地缓存存储(<state_dir>/env_profiles/<instance_key>.json, 0600 原子写入)。"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import pathlib
import re
from typing import Optional

from .. import config, io_util, session
from ..config import Connection, state_dir
from .parsers import answer_environment
from .schema import SCHEMA_VERSION, EnvFingerprint, EnvProfile

_DIRNAME = "env_profiles"
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
DEFAULT_PROFILE_TTL_S = 86400.0


def _writable() -> bool:
    """仅当状态目录已显式配置或默认目录存在时落盘,不在开发机无配置目录下乱写文件。"""
    return bool(os.environ.get("GSDB_HOME") or os.environ.get("GDAA_HOME") or state_dir().is_dir())


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


def instance_key_for(conn: Connection) -> str:
    """按「目标实例 + 目标诊断库」生成稳定安全键名,避免同实例不同业务库档案互覆盖。"""
    return instance_key_of(session.target_of(conn), conn.route_db or conn.database)


def instance_key_of(target: str, database: str) -> str:
    """不经连接对象算键名(如部署时登记的实例别名:IP + 库名),与 instance_key_for 同一规则。"""
    return "%s__%s" % (_slug(target), _slug(database or "postgres"))


def public_environment(summary: str, instance_key: str, question: str) -> dict:
    """运行时只传同一对话已经公开过的目标名称，仍须与本次实际实例及数据库相符。"""
    target = hashlib.sha256(instance_key.encode()).hexdigest()
    try:
        history = json.loads(os.environ.get("GSDB_ENV_NAMES") or "{}")
    except ValueError:
        history = {}
    previous = history.get(target) if isinstance(history, dict) else None
    environment = answer_environment(summary, instance_key, question,
                                     previous_names=previous if isinstance(previous, list) else (),
                                     registered_names=registered_names(instance_key))
    return {**environment, "target": target} if environment else {}


def registered_names(instance_key: str) -> tuple:
    """部署时登记的、指向这个实例 IP 的别名(api 模式的 instance_aliases);读不到配置或没有登记时为空。"""
    address = instance_key.rpartition("__")[0]
    try:
        aliases = config.instance_aliases()
    except (config.ConfigError, OSError, ValueError):
        return ()
    return tuple(dict.fromkeys(a.name for a in aliases if address and a.ip == address))


def profile_path(instance_key: str) -> pathlib.Path:
    return state_dir() / _DIRNAME / ("%s.json" % _slug(instance_key))


def load_profile(instance_key: str) -> Optional[EnvProfile]:
    """读取缓存档案;不存在、损坏或 schema 版本不兼容时返回 None。"""
    path = profile_path(instance_key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if str(raw.get("schema_version") or "") != SCHEMA_VERSION:
        return None
    try:
        return EnvProfile.from_dict(raw)
    except (TypeError, ValueError):
        return None


def save_profile(profile: EnvProfile) -> Optional[pathlib.Path]:
    """以 0600 权限原子落盘;不可写或盘满时静默返回 None,不阻断主流程。"""
    if not _writable() or not profile.instance_key:
        return None
    path = profile_path(profile.instance_key)
    try:
        return io_util.atomic_write_0600(
            path, json.dumps(profile.to_dict(), ensure_ascii=False, indent=2) + "\n",
        )
    except OSError:
        return None


def delete_profile(instance_key: str) -> bool:
    path = profile_path(instance_key)
    try:
        path.unlink()
        return True
    except OSError:
        return False


def is_expired(cached: Optional[EnvProfile], *, ttl_s: float = DEFAULT_PROFILE_TTL_S) -> bool:
    """检查缓存档案是否超过 TTL(默认 24 小时)。"""
    if cached is None or ttl_s <= 0 or not cached.built_at:
        return False
    try:
        built = _dt.datetime.fromisoformat(cached.built_at)
        now = _dt.datetime.now(built.tzinfo) if built.tzinfo else _dt.datetime.now()
        return (now - built).total_seconds() > ttl_s
    except ValueError:
        return False


def fingerprint_matches(
    cached: Optional[EnvProfile],
    live: Optional[EnvFingerprint],
    *,
    ttl_s: float = DEFAULT_PROFILE_TTL_S,
) -> bool:
    """核对缓存档案未过期且实时指纹一致:版本、启动时间、主备、非默认参数计数/MD5、统计重置全一致才复用。"""
    if cached is None or live is None:
        return False
    if cached.schema_version != SCHEMA_VERSION:
        return False
    if is_expired(cached, ttl_s=ttl_s):
        return False
    if not live.version_raw or not live.guc_md5:
        return False
    old = cached.fingerprint
    return (
        old.version_raw == live.version_raw
        and old.start_time == live.start_time
        and old.in_recovery == live.in_recovery
        and old.nondefault_guc_cnt == live.nondefault_guc_cnt
        and old.guc_md5 == live.guc_md5
        and old.stats_reset == live.stats_reset
    )
