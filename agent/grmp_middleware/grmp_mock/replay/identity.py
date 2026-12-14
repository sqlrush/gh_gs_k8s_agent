"""全局身份:版本号、节点名、系统标识、启动 / 统计重置时刻、参数现值。所有脚本的结果里处处一致。

世界文件:
  identity: {version: "gaussdb (GaussDB Kernel 505.2.1.SPC0800 build 3c7e9a1f) compiled at ...",
             kernel: "505.2.1.SPC0800", system_identifier: 7311046284170553821, initial_user: rdsAdmin,
             grmp_user: dbmon_agent, grmp_app: "PostgreSQL JDBC Driver", grmp_client: 10.20.8.41}
  params: {max_connections: "1000", shared_buffers: "16777216", ...}      # 现值,按 pg_settings.setting 的写法(带单位的写原生单位数)
  param_meta: {shared_buffers: {unit: 8kB, vartype: integer, context: postmaster, category: ..., boot_val: ...}}
  param_changes: [{at: T-3h, name: work_mem, value: "2097152", scope: role, role: batch_user}]
                  # 实例级的变更可加 instance: db-standby2,只改那一台
备库与主库版本一致,参数默认一致;某台不同的写在 instances[].params(如 {max_standby_streaming_delay: "-1"})。
各实例的启动时刻可在 instances[].instance_start 单独给。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import noise
from .world import WorldDoc

DEFAULT_VERSION = ("gaussdb (GaussDB Kernel 505.2.1.SPC0800 build 3c7e9a1f) compiled at 2025-09-12 21:04:37 "
                   "commit 9381 last mr 21705 release")


@dataclass(frozen=True)
class ParamChange:
    at: float
    name: str
    value: str
    scope: str            # instance / database / role
    db: str = ""
    role: str = ""
    instance: str = ""    # 实例级变更只作用于这一台(空 = 全部)


@dataclass(frozen=True)
class Identity:
    version: str
    kernel: str
    system_identifier: int
    initial_user: str
    grmp_user: str
    grmp_app: str
    grmp_client: str
    params: Mapping[str, str]
    meta: Mapping[str, Mapping[str, Any]]
    changes: Tuple[ParamChange, ...]
    starts: Mapping[str, float]
    stats_reset: float
    inst_params: Mapping[str, Mapping[str, str]] = None     # 实例名 → 与全局不同的参数

    def _applies(self, ch: ParamChange, instance: str) -> bool:
        return ch.scope == "instance" and (not ch.instance or not instance or ch.instance == instance)

    def instance_start(self, instance: str) -> float:
        return self.starts[instance]

    def param(self, name: str, t: float, default: Optional[str] = None, instance: str = "") -> Optional[str]:
        """实例级参数在 t 时刻的现值(不含库级 / 账号级覆盖);instance 给了就先看那台自己的设定。"""
        return self.params_at(t, instance).get(name, default)

    def params_at(self, t: float, instance: str = "") -> Dict[str, str]:
        out = dict(self.params)
        out.update((self.inst_params or {}).get(instance, {}))
        for ch in sorted(self.changes, key=lambda c: c.at):
            if self._applies(ch, instance) and ch.at <= t:
                out[ch.name] = ch.value
        return out

    def overrides_at(self, t: float) -> List[ParamChange]:
        """库级 / 账号级覆盖(pg_db_role_setting),同一对象同一参数取最后一次。"""
        latest: Dict[Tuple[str, str, str], ParamChange] = {}
        for ch in sorted(self.changes, key=lambda c: c.at):
            if ch.scope != "instance" and ch.at <= t:
                latest[(ch.db, ch.role, ch.name)] = ch
        return [c for c in latest.values() if c.value != ""]

    def last_change(self, name: str, t: float) -> Optional[ParamChange]:
        hits = [c for c in self.changes if c.name == name and c.at <= t]
        return max(hits, key=lambda c: c.at) if hits else None


def build(doc: WorldDoc) -> Identity:
    ident = doc.section("identity") or {}
    changes = tuple(ParamChange(at=doc.at(c["at"]), name=str(c["name"]), value=str(c.get("value", "")),
                                scope=str(c.get("scope", "instance")), db=str(c.get("db", "")), role=str(c.get("role", "")),
                                instance=str(c.get("instance", "")))
                    for c in doc.section("param_changes") or [])
    starts, inst_params = {}, {}
    for spec, inst in zip(doc.section("instances") or [], doc.instances):
        starts[inst.name] = doc.at(spec["instance_start"]) if spec.get("instance_start") else doc.instance_start
        inst_params[inst.name] = {str(k): str(v) for k, v in (spec.get("params") or {}).items()}
    return Identity(
        version=str(ident.get("version", DEFAULT_VERSION)), kernel=str(ident.get("kernel", "505.2.1.SPC0800")),
        system_identifier=int(ident.get("system_identifier", 7311046284170553821)),
        initial_user=str(ident.get("initial_user", doc.raw.get("initial_user", "rdsAdmin"))),
        grmp_user=str(ident.get("grmp_user", "dbmon_agent")), grmp_app=str(ident.get("grmp_app", "PostgreSQL JDBC Driver")),
        grmp_client=str(ident.get("grmp_client", "10.20.8.41")),
        params={str(k): str(v) for k, v in (doc.section("params") or {}).items()},
        meta={str(k): dict(v or {}) for k, v in (doc.section("param_meta") or {}).items()}, changes=changes,
        starts=starts, stats_reset=doc.stats_reset, inst_params=inst_params)


def guc_md5(params: Mapping[str, str]) -> str:
    """参数指纹(env.fingerprint 一类脚本用):参数现值拼起来的确定性摘要,参数一变就变。"""
    import hashlib
    text = ";".join("%s=%s" % (k, params[k]) for k in sorted(params))
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def oid_for(*parts: object) -> int:
    """世界里没写 OID 的对象(函数、作业等)的确定性 OID,落在用户对象区间。"""
    return 40000 + int(noise.unit("oid", *parts) * 900000)
