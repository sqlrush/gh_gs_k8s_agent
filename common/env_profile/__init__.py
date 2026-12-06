"""实例环境深挖档案、行为预期推导与本地指纹缓存。"""
from __future__ import annotations

from .collector import build_or_reuse_profile, collect_env_profile
from .expectations import derive_expectations, parse_memory_mb, parse_reloptions
from .parsers import format_login_summary
from .schema import (
    SCHEMA_VERSION,
    VERIFIED_ON_NOTE,
    AccountPrivs,
    AutovacuumExpectation,
    BehaviorExpectation,
    ConfigLayer,
    EnvFingerprint,
    EnvProfile,
    KbContext,
    MonitorLayer,
    ParamLayer,
    RecentChangesSummary,
    VersionLayer,
)
from .store import (
    delete_profile,
    fingerprint_matches,
    instance_key_for,
    load_profile,
    profile_path,
    save_profile,
)

__all__ = [
    "SCHEMA_VERSION",
    "VERIFIED_ON_NOTE",
    "AccountPrivs",
    "AutovacuumExpectation",
    "BehaviorExpectation",
    "ConfigLayer",
    "EnvFingerprint",
    "EnvProfile",
    "KbContext",
    "MonitorLayer",
    "ParamLayer",
    "RecentChangesSummary",
    "VersionLayer",
    "format_login_summary",
    "derive_expectations",
    "parse_memory_mb",
    "parse_reloptions",
    "build_or_reuse_profile",
    "collect_env_profile",
    "instance_key_for",
    "profile_path",
    "load_profile",
    "save_profile",
    "delete_profile",
    "fingerprint_matches",
]
