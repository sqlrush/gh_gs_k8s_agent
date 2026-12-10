"""实例环境档案(EnvProfile)与行为预期(BehaviorExpectation)数据结构定义。

全部使用不可变 frozen dataclass,支持 JSON 往返序列化。
注:版本行为实测范围当前为 openGauss 5.0.3 与 openGauss 7.0.0-RC3,字段 verified_on 如实标注。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

SCHEMA_VERSION = "1.0"
VERIFIED_ON_NOTE = "openGauss 5.0.3 / 7.0.0-RC3（GaussDB 503/505 实机行为待复核）"


def _as_bool(val: Any) -> bool:
    return val if isinstance(val, bool) else str(val or "").strip().lower() in ("1", "t", "true", "yes", "on")


def _as_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _as_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return default


def _as_opt_int(val: Any) -> Optional[int]:
    return None if (val is None or str(val).strip() == "") else _as_int(val)


def _as_opt_bool(val: Any) -> Optional[bool]:
    return None if (val is None or str(val).strip() == "") else _as_bool(val)


def _str_tuple(raw: Any) -> Tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(x.strip() for x in raw.split(",") if x.strip())
    return tuple(str(x).strip() for x in (raw or ()) if str(x).strip())


def _dict_tuple(raw: Any) -> Tuple[Dict[str, Any], ...]:
    return tuple(dict(x) for x in (raw or ()) if isinstance(x, Mapping))


def _plain(obj: Any) -> Any:
    if isinstance(obj, tuple):
        return [_plain(x) for x in obj]
    if isinstance(obj, list):
        return [_plain(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    return obj


@dataclass(frozen=True)
class EnvFingerprint:
    version_raw: str = ""
    start_time: str = ""
    in_recovery: bool = False
    nondefault_guc_cnt: int = 0
    guc_md5: str = ""
    stats_reset: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EnvFingerprint":
        d = data or {}
        return cls(
            version_raw=str(d.get("version_raw") or ""),
            start_time=str(d.get("start_time") or ""),
            in_recovery=_as_bool(d.get("in_recovery")),
            nondefault_guc_cnt=_as_int(d.get("nondefault_guc_cnt")),
            guc_md5=str(d.get("guc_md5") or ""),
            stats_reset=str(d.get("stats_reset") or ""),
        )


@dataclass(frozen=True)
class AccountPrivs:
    rolname: str = ""
    is_super: bool = False
    sysadmin: bool = False
    monadmin: bool = False
    opradmin: bool = False
    auditadmin: bool = False
    replication: bool = False
    can_dbe_perf: bool = False
    can_snapshot: bool = False
    member_of: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AccountPrivs":
        d = data or {}
        return cls(
            rolname=str(d.get("rolname") or ""),
            is_super=_as_bool(d.get("is_super")),
            sysadmin=_as_bool(d.get("sysadmin")),
            monadmin=_as_bool(d.get("monadmin")),
            opradmin=_as_bool(d.get("opradmin")),
            auditadmin=_as_bool(d.get("auditadmin")),
            replication=_as_bool(d.get("replication")),
            can_dbe_perf=_as_bool(d.get("can_dbe_perf")),
            can_snapshot=_as_bool(d.get("can_snapshot")),
            member_of=_str_tuple(d.get("member_of")),
        )

    def brief_label(self) -> str:
        pairs = (
            (self.is_super, "super"), (self.sysadmin, "sysadmin"), (self.monadmin, "monadmin"),
            (self.opradmin, "opradmin"), (self.auditadmin, "auditadmin"), (self.replication, "replication"),
        )
        role_text = "/".join(name for on, name in pairs if on) or "普通账号"
        schemas = [s for on, s in ((self.can_dbe_perf, "dbe_perf"), (self.can_snapshot, "snapshot")) if on]
        return "%s（%s；可读 %s）" % (self.rolname or "未知", role_text, "、".join(schemas) or "无系统视图授权")


@dataclass(frozen=True)
class VersionLayer:
    product: str = ""
    major: str = ""
    patch: str = ""
    deployment: str = "centralized"
    compat_mode: str = ""
    lctn: str = ""
    role: str = "unknown"
    account: str = ""
    privs: AccountPrivs = field(default_factory=AccountPrivs)
    capabilities: Dict[str, bool] = field(default_factory=dict)
    known_defects: Tuple[str, ...] = ()
    verified_on: str = VERIFIED_ON_NOTE
    db_collate: str = ""
    db_timezone: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out = _plain(asdict(self))
        out["capabilities"] = dict(sorted(self.capabilities.items()))
        return out

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VersionLayer":
        d = data or {}
        return cls(
            product=str(d.get("product") or ""),
            major=str(d.get("major") or ""),
            patch=str(d.get("patch") or ""),
            deployment=str(d.get("deployment") or "centralized"),
            compat_mode=str(d.get("compat_mode") or ""),
            lctn=str(d.get("lctn") or ""),
            role=str(d.get("role") or "unknown"),
            account=str(d.get("account") or ""),
            privs=AccountPrivs.from_dict(d.get("privs") or {}),
            capabilities={str(k): _as_bool(v) for k, v in (d.get("capabilities") or {}).items()},
            known_defects=_str_tuple(d.get("known_defects")),
            verified_on=str(d.get("verified_on") or VERIFIED_ON_NOTE),
            db_collate=str(d.get("db_collate") or ""),
            db_timezone=str(d.get("db_timezone") or ""),
        )


@dataclass(frozen=True)
class ParamLayer:
    groups: Dict[str, Dict[str, str]] = field(default_factory=dict)
    nondefault_params: Tuple[Dict[str, Any], ...] = ()

    def get(self, param_name: str, default: str = "") -> str:
        for grp in self.groups.values():
            if param_name in grp:
                return grp[param_name]
        for item in self.nondefault_params:
            if item.get("name") == param_name:
                return str(item.get("setting") or default)
        return default

    def to_dict(self) -> Dict[str, Any]:
        return {
            "groups": {k: dict(sorted(v.items())) for k, v in sorted(self.groups.items())},
            "nondefault_params": [dict(x) for x in self.nondefault_params],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ParamLayer":
        d = data or {}
        groups = {
            str(g): {str(k): str(v) for k, v in (vals or {}).items()}
            for g, vals in (d.get("groups") or {}).items()
            if isinstance(vals, Mapping)
        }
        return cls(groups=groups, nondefault_params=_dict_tuple(d.get("nondefault_params")))


@dataclass(frozen=True)
class ConfigLayer:
    os_runtime: Dict[str, Any] = field(default_factory=dict)
    replication: Dict[str, Any] = field(default_factory=dict)
    storage: Dict[str, Any] = field(default_factory=dict)
    top_tables: Tuple[Dict[str, Any], ...] = ()
    apps: Tuple[Dict[str, Any], ...] = ()
    scheduled_jobs: Tuple[Dict[str, Any], ...] = ()
    # v1.6.1:apps 是不是这次登录复用缓存时刚重采的(collector._refresh_app_connections)。只在进程内有意义:
    # 不落盘、不参与相等比较 —— 落盘的连接分布永远是建档时的快照,读回来一律当快照(标「不是此刻」)
    apps_live: bool = field(default=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in _plain(asdict(self)).items() if k != "apps_live"}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConfigLayer":
        d = data or {}
        return cls(
            os_runtime=dict(d.get("os_runtime") or {}),
            replication=dict(d.get("replication") or {}),
            storage=dict(d.get("storage") or {}),
            top_tables=_dict_tuple(d.get("top_tables")),
            apps=_dict_tuple(d.get("apps")),
            scheduled_jobs=_dict_tuple(d.get("scheduled_jobs")),
        )


@dataclass(frozen=True)
class MonitorLayer:
    wdr: Dict[str, Any] = field(default_factory=dict)
    statement_history: Dict[str, Any] = field(default_factory=dict)
    gs_asp: Dict[str, Any] = field(default_factory=dict)
    baselines: Dict[str, Any] = field(default_factory=dict)
    skipped_items: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MonitorLayer":
        d = data or {}
        return cls(
            wdr=dict(d.get("wdr") or {}),
            statement_history=dict(d.get("statement_history") or {}),
            gs_asp=dict(d.get("gs_asp") or {}),
            baselines=dict(d.get("baselines") or {}),
            skipped_items=_str_tuple(d.get("skipped_items")),
        )


@dataclass(frozen=True)
class KbContext:
    profile_id: str = ""
    system: str = ""
    applied_rules: Tuple[str, ...] = ()
    matched_baselines: Tuple[str, ...] = ()
    matched_defects: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "KbContext":
        d = data or {}
        return cls(
            profile_id=str(d.get("profile_id") or ""),
            system=str(d.get("system") or ""),
            applied_rules=_str_tuple(d.get("applied_rules")),
            matched_baselines=_str_tuple(d.get("matched_baselines")),
            matched_defects=_str_tuple(d.get("matched_defects")),
        )


@dataclass(frozen=True)
class DbClock:
    """数据库本地时间相对 UTC 的偏移(分钟,按 15 分钟取整)与测量时刻(本机 UTC,ISO 格式)。

    登录建档时用 env.version_probe 的 db_now 测(common/dbclock.measure);没测到时 offset_min 为 None、
    measured_utc 仍记下这次尝试的时刻(复用缓存时不反复重测),读的人(common/dbclock.db_now)退回本机时间并标明口径。
    """
    offset_min: Optional[int] = None
    measured_utc: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"offset_min": self.offset_min, "measured_utc": self.measured_utc}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DbClock":
        d = data or {}
        raw = d.get("offset_min")
        try:
            offset = int(raw) if raw is not None and str(raw).strip() != "" else None
        except (TypeError, ValueError):
            offset = None
        return cls(offset_min=offset, measured_utc=str(d.get("measured_utc") or ""))


@dataclass(frozen=True)
class RecentChangesSummary:
    restarted_within_24h: bool = False
    ddl_count_24h: int = 0
    stats_count_24h: int = 0
    config_diff_24h: Tuple[Dict[str, str], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RecentChangesSummary":
        d = data or {}
        return cls(
            restarted_within_24h=_as_bool(d.get("restarted_within_24h")),
            ddl_count_24h=_as_int(d.get("ddl_count_24h")),
            stats_count_24h=_as_int(d.get("stats_count_24h")),
            config_diff_24h=_dict_tuple(d.get("config_diff_24h")),
        )


@dataclass(frozen=True)
class AutovacuumExpectation:
    table: str
    live_tup: Optional[int]
    threshold: Optional[int]
    scale: Optional[float]
    trigger_dead_tup: Optional[int]
    source: str
    enabled: Optional[bool] = True

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AutovacuumExpectation":
        d = data or {}
        source = str(d.get("source") or "unavailable")
        old_placeholder = source == "unavailable" and d.get("trigger_dead_tup") == 0
        return cls(
            table=str(d.get("table") or ""),
            live_tup=_as_opt_int(d.get("live_tup")),
            threshold=None if old_placeholder else _as_opt_int(d.get("threshold")),
            scale=_as_float(d["scale"]) if not old_placeholder and d.get("scale") not in (None, "") else None,
            trigger_dead_tup=None if source in ("unavailable", "ustore_skip") else _as_opt_int(d.get("trigger_dead_tup")),
            source=source,
            enabled=_as_opt_bool(d.get("enabled")),
        )


@dataclass(frozen=True)
class BehaviorExpectation:
    autovacuum_triggers: Tuple[AutovacuumExpectation, ...] = ()
    sort_spill_threshold_mb: Optional[float] = None
    conn_queue_threshold: Optional[int] = None
    lock_wait_behavior: str = ""
    like_prefix_btree_usable: Optional[bool] = None
    lc_collate: str = ""
    can_answer: Tuple[str, ...] = ()
    cannot_answer: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return _plain(asdict(self))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BehaviorExpectation":
        d = data or {}
        raw_sort = d.get("sort_spill_threshold_mb")
        return cls(
            autovacuum_triggers=tuple(
                AutovacuumExpectation.from_dict(x)
                for x in (d.get("autovacuum_triggers") or ())
                if isinstance(x, Mapping)
            ),
            sort_spill_threshold_mb=None if raw_sort is None else _as_float(raw_sort),
            conn_queue_threshold=_as_opt_int(d.get("conn_queue_threshold")),
            lock_wait_behavior=str(d.get("lock_wait_behavior") or ""),
            like_prefix_btree_usable=_as_opt_bool(d.get("like_prefix_btree_usable")),
            lc_collate=str(d.get("lc_collate") or ""),
            can_answer=_str_tuple(d.get("can_answer")),
            cannot_answer=_str_tuple(d.get("cannot_answer")),
        )


@dataclass(frozen=True)
class EnvProfile:
    schema_version: str = SCHEMA_VERSION
    instance_key: str = ""
    built_at: str = ""
    fingerprint: EnvFingerprint = field(default_factory=EnvFingerprint)
    version_layer: VersionLayer = field(default_factory=VersionLayer)
    param_layer: ParamLayer = field(default_factory=ParamLayer)
    config_layer: ConfigLayer = field(default_factory=ConfigLayer)
    monitor_layer: MonitorLayer = field(default_factory=MonitorLayer)
    kb_context: KbContext = field(default_factory=KbContext)
    recent_changes_summary: RecentChangesSummary = field(default_factory=RecentChangesSummary)
    expectations: BehaviorExpectation = field(default_factory=BehaviorExpectation)
    summary_line: str = ""
    db_clock: DbClock = field(default_factory=DbClock)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "instance_key": self.instance_key,
            "built_at": self.built_at,
            "fingerprint": self.fingerprint.to_dict(),
            "version_layer": self.version_layer.to_dict(),
            "param_layer": self.param_layer.to_dict(),
            "config_layer": self.config_layer.to_dict(),
            "monitor_layer": self.monitor_layer.to_dict(),
            "kb_context": self.kb_context.to_dict(),
            "recent_changes_summary": self.recent_changes_summary.to_dict(),
            "expectations": self.expectations.to_dict(),
            "summary_line": self.summary_line,
            "db_clock": self.db_clock.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EnvProfile":
        d = data or {}
        return cls(
            schema_version=str(d.get("schema_version") or SCHEMA_VERSION),
            instance_key=str(d.get("instance_key") or ""),
            built_at=str(d.get("built_at") or ""),
            fingerprint=EnvFingerprint.from_dict(d.get("fingerprint") or {}),
            version_layer=VersionLayer.from_dict(d.get("version_layer") or {}),
            param_layer=ParamLayer.from_dict(d.get("param_layer") or {}),
            config_layer=ConfigLayer.from_dict(d.get("config_layer") or {}),
            monitor_layer=MonitorLayer.from_dict(d.get("monitor_layer") or {}),
            kb_context=KbContext.from_dict(d.get("kb_context") or {}),
            recent_changes_summary=RecentChangesSummary.from_dict(d.get("recent_changes_summary") or {}),
            expectations=BehaviorExpectation.from_dict(d.get("expectations") or {}),
            summary_line=str(d.get("summary_line") or ""),
            db_clock=DbClock.from_dict(d.get("db_clock") or {}),
        )
