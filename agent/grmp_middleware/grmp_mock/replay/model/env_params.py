"""参数表(pg_settings 口径):元数据(单位、类型、生效方式、默认值、取值范围)+ 现值 + 来源。

数据来源:
  - 元数据:世界的 param_meta 一节(统一环境 _base/env.yaml 里是真库 pg_settings 的全量行),
    键 unit / vartype / context / boot_val / min_val / max_val / enumvals / category / short_desc;
    另带 setting(来源固定的 override / environment variable,或内核按环境推出来的默认值)、source(固定来源)、
    reset_val(openGauss 对 postmaster 级默认项报的 reset_val 是 0 / off / 空,与现值不同;照真库录像)。
  - 现值:世界 params 是实例级配置文件里的值(source = configuration file);param_changes 按时刻生效
    (instance 级改的是配置文件 + reload;database / role 级是 pg_db_role_setting 覆盖,只对新连接生效)。
    没写的参数取内核默认值(boot_val,source = default)。
  - 每个实例配置文件里各写各的参数(pgxc_node_name):值取本实例(主、备各是自己的节点名),
    source = configuration file;世界 params 里写了也以实例为准。
  - context = postmaster 的参数改了要重启才生效:实例启动之后改的,现值仍是启动时的值。
  - 本条脚本的连接(GRMP 采集账号、postgres 库、JDBC):application_name 是客户端连接参数(source = client,
    与 pg_stat_activity 里 GRMP 连接的应用名一致);GRMP 建连后自己 SET 了 statement_timeout = 60000 与
    default_transaction_read_only = on(source = session,reset_val 仍是实例级的值;真库录像如此);
    作用于 postgres 库或采集账号的库级 / 用户级覆盖在会话里生效(source = database / user / database user)。
元数据里没有的参数(世界写了、录像库内核没有的)按取值猜类型,其余给中性的默认写法。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .. import identity as ident_mod

COLUMNS = ("name", "setting", "unit", "vartype", "boot_val", "reset_val", "context", "source", "min_val", "max_val",
           "enumvals", "category", "short_desc")
# env.fingerprint 的非默认参数口径里排除的名字(与脚本一致)
FP_EXCLUDED = frozenset({"application_name", "client_encoding", "DateStyle", "TimeZone", "lc_messages", "lc_monetary",
                         "lc_numeric", "lc_time"})
FP_EXCLUDED_SOURCES = ("client", "override")
_FIXED_SOURCES = ("override", "environment variable", "command line")
# GRMP 采集连接建连后自己 SET 的两项(真库录像:source = session)
GRMP_SESSION_SETTINGS = (("statement_timeout", "60000"), ("default_transaction_read_only", "on"))
_BOOL_WORDS = ("on", "off", "true", "false")
# 每个实例配置文件里各写各的参数:名字 → 取值函数(按当前实例)
_PER_INSTANCE = {"pgxc_node_name": lambda st: st.inst.node_name}


@dataclass(frozen=True)
class ParamRow:
    name: str
    setting: str
    unit: str
    vartype: str
    boot_val: str
    reset_val: str
    context: str
    source: str
    min_val: str
    max_val: str
    enumvals: str
    category: str
    short_desc: str

    def as_dict(self) -> Dict[str, str]:
        return {c: getattr(self, c) for c in COLUMNS}


def _guess_meta(name: str, value: str) -> Dict[str, str]:
    low = str(value).strip().lower()
    if low in _BOOL_WORDS:
        return {"vartype": "bool", "boot_val": "off", "context": "sighup", "category": "Customized Options"}
    if re.fullmatch(r"-?\d+", low):
        return {"vartype": "integer", "boot_val": "0", "context": "sighup", "min_val": "0", "max_val": "2147483647",
                "category": "Customized Options"}
    if re.fullmatch(r"-?\d+\.\d+", low):
        return {"vartype": "real", "boot_val": "0", "context": "sighup", "category": "Customized Options"}
    return {"vartype": "string", "boot_val": "", "context": "sighup", "category": "Customized Options"}


def meta_of(st, name: str) -> Dict[str, str]:
    meta = st.model.identity.meta.get(name)
    if meta is None:
        return _guess_meta(name, st.model.identity.params.get(name, ""))
    return {k: "" if v is None else str(v) for k, v in meta.items()}


def all_names(st) -> List[str]:
    idn = st.model.identity
    changed = {c.name for c in idn.changes if c.scope == "instance"}
    return sorted(set(idn.meta) | set(idn.params) | changed | set(_PER_INSTANCE))


def _configured(st, name: str) -> bool:
    idn = st.model.identity
    return name in idn.params or any(c.name == name and c.scope == "instance" for c in idn.changes)


def instance_value(st, name: str, meta: Mapping[str, str], t: float) -> Tuple[str, str]:
    """(现值, 来源):实例级,不含库级 / 用户级覆盖与客户端连接参数。"""
    per_inst = _PER_INSTANCE.get(name)
    if per_inst is not None:
        return str(per_inst(st)), "configuration file"
    if _configured(st, name):
        eff_t = min(t, st.instance_start) if meta.get("context") == "postmaster" else t
        val = st.model.identity.param(name, eff_t, None)
        if val is not None:
            return str(val), "configuration file"
    src = meta.get("source", "")
    value = meta.get("setting", meta.get("boot_val", ""))
    return value, (src if src in _FIXED_SOURCES else "default")


def _client_params(st) -> Dict[str, str]:
    """JDBC 建连时带的参数:只有应用名(真库录像里 client_encoding、DateStyle 都不是 client 来源)。"""
    app = st.model.identity.grmp_app
    return {"application_name": app} if app else {}


def session_overrides(st, t: float, db: str, role: str) -> Dict[str, Tuple[str, str]]:
    """作用于(db, role)这个连接的库级 / 用户级覆盖:名字 → (值, 来源)。优先级:用户在某库 > 用户 > 库。"""
    rank = {"database": 1, "user": 2, "database user": 3}
    out: Dict[str, Tuple[str, str]] = {}
    for ch in st.model.identity.overrides_at(t):
        if (ch.db and ch.db != db) or (ch.role and ch.role != role):
            continue
        src = "database user" if ch.db and ch.role else ("user" if ch.role else "database")
        cur = out.get(ch.name)
        if cur is None or rank[src] >= rank[cur[1]]:
            out[ch.name] = (ch.value, src)
    return out


def _row(name: str, meta: Mapping[str, str], value: str, source: str) -> ParamRow:
    reset = meta.get("reset_val", value) if source == "default" or source in _FIXED_SOURCES else value
    return ParamRow(name=name, setting=value, unit=meta.get("unit", ""), vartype=meta.get("vartype", ""),
                    boot_val=meta.get("boot_val", ""), reset_val=reset, context=meta.get("context", ""), source=source,
                    min_val=meta.get("min_val", ""), max_val=meta.get("max_val", ""), enumvals=meta.get("enumvals", ""),
                    category=meta.get("category", ""), short_desc=meta.get("short_desc", ""))


def instance_rows(st, t: float) -> List[ParamRow]:
    """实例级参数表(WDR 快照的 snap_global_config_settings、配置文件口径)。"""
    out = []
    for name in all_names(st):
        meta = meta_of(st, name)
        val, src = instance_value(st, name, meta, t)
        out.append(_row(name, meta, val, src))
    return out


def db_props(st, name: str) -> Dict[str, str]:
    """库的排序规则、字符类型、兼容模式、编码(databases 一节的 collate / ctype 可写;默认 C,待核实)。"""
    spec = next((d for d in st.model.doc.raw.get("databases") or [] if d.get("name") == name), {}) or {}
    db = st.model.catalog.database(name)
    collate = str(spec.get("collate", "C"))
    return {"lc_collate": collate, "lc_ctype": str(spec.get("ctype", collate)),
            "sql_compatibility": db.compat if db else "A", "server_encoding": db.encoding if db else "UTF8"}


def session_rows(st, t: float, db: str = "postgres", role: Optional[str] = None) -> List[ParamRow]:
    """本条脚本的连接看到的 pg_settings(实例级 + 所连库的属性 + 作用于该连接的覆盖 + 客户端连接参数 + 会话 SET)。
    role 不写即 GRMP 采集账号,此时带上 GRMP 自己 SET 的会话参数。"""
    grmp = role is None
    who = st.model.identity.grmp_user if grmp else role
    ovr = session_overrides(st, t, db, who)
    client = _client_params(st)
    props = db_props(st, db)
    sets = dict(GRMP_SESSION_SETTINGS) if grmp else {}
    return [_session_row(row, props, client, ovr, sets) for row in instance_rows(st, t)]


def _session_row(row: ParamRow, props, client, ovr, sets) -> ParamRow:
    """优先级:会话 SET > 库级 / 用户级覆盖 > 客户端连接参数 > 实例级;库属性(编码、排序规则、兼容模式)单独替换。"""
    if row.name in props:
        return replace(row, setting=props[row.name], reset_val=props[row.name])
    base = row
    if row.name in client:
        base = replace(row, setting=client[row.name], reset_val=client[row.name], source="client")
    if row.name in ovr:
        val, src = ovr[row.name]
        base = replace(row, setting=val, reset_val=val, source=src)
    if row.name in sets:
        return replace(base, setting=sets[row.name], source="session")
    return base


def nondefault(rows: Sequence[ParamRow]) -> List[ParamRow]:
    """env.fingerprint 的口径:reset_val 不同于 boot_val、来源不是 client / override、不在排除名单里。"""
    return [r for r in rows if r.reset_val != r.boot_val and r.source not in FP_EXCLUDED_SOURCES
            and r.name not in FP_EXCLUDED]


def role_oid(name: str) -> int:
    return ident_mod.oid_for("role", name)


def role_part(st, t: float) -> Optional[str]:
    """pg_db_role_setting 按 (setdatabase, setrole) 拼成的串;没有覆盖时为空(脚本里折成 EMPTY)。"""
    groups: Dict[Tuple[int, int], List[str]] = {}
    for ch in sorted(st.model.identity.overrides_at(t), key=lambda c: c.at):
        db = st.model.catalog.database(ch.db) if ch.db else None
        key = (db.oid if db else 0, role_oid(ch.role) if ch.role else 0)
        groups.setdefault(key, []).append("%s=%s" % (ch.name, ch.value))
    if not groups:
        return None
    return "|".join("%d:%d=%s" % (k[0], k[1], ",".join(v)) for k, v in sorted(groups.items()))


def guc_fingerprint(st, t: float) -> Tuple[int, str]:
    """(非默认参数个数, md5),与 env.fingerprint 的 SQL 同一算法。表级 reloptions 只看 postgres 库,那里没有业务表。"""
    rows = nondefault(session_rows(st, t))
    guc = "|".join("%s=%s" % (r.name, r.reset_val) for r in sorted(rows, key=lambda r: r.name)) or None
    text = "%s#%s#%s" % (guc or "EMPTY", role_part(st, t) or "EMPTY", "EMPTY")
    return len(rows), hashlib.md5(text.encode("utf-8")).hexdigest()
