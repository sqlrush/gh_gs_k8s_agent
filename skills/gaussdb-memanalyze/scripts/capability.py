"""GUC probing: which layers can produce data, and — when they cannot — why.

A layer that is blind must say *why* it is blind, naming the GUC and its current
value — as a fact, not as an action (2026-12-01 v1.5.5: "需设为 operator [需人工执行]"
was turned into a "change the parameter" top recommendation). Rendering an empty
operator table because `resource_track_level = query` would read as "no operator
problems", which is a lie. Same discipline as the hypopg `provides_session` guard
in sqltune.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import common
from common import access  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_bool, as_float, as_int  # noqa: E402
from model import Capability, Catalog

GUCS = (
    "enable_resource_track",
    "resource_track_level",
    "resource_track_cost",
    "enable_resource_record",
    "memory_tracking_mode",
    "max_process_memory",
    "max_dynamic_memory",
    "work_mem",
    "maintenance_work_mem",
    "max_connections",
    "shared_buffers",
)

_ON = frozenset({"on", "true", "1", "yes"})

# GUC names are our own constants, never user input — safe to inline.
_GUC_Q = (
    "SELECT name, setting FROM pg_settings WHERE name IN ("
    + ", ".join("'" + g + "'" for g in GUCS)
    + ")"
)


def read_gucs(runner) -> dict:
    """Read the memory-relevant GUCs. Missing ones are simply absent."""
    try:
        rows = runner.run("memanalyze.gucs")
    except access.QueryError:
        return {}
    return {str(r["name"]): str(r["setting"]) for r in rows}


def _on(gucs: dict, name: str, default: str = "on") -> bool:
    return str(gucs.get(name, default)).strip().lower() in _ON


def _level(gucs: dict) -> str:
    return str(gucs.get("resource_track_level", "query")).strip().lower()


# 能力探测的原因一律写成事实(2026-12-01 v1.5.5 现场反馈):原来写「需设为 operator…[需人工执行]」,模型把它当成
# 首要处置「改参数、风险低」—— 而生产参数固定,开了算子级也只记代价超过 resource_track_cost 的语句。
# 参数是否调整按 common/guc_policy 的口径交 DBA 按配置基线评估,由报告末尾的附注说一次(report.py)。
def _track_off_fact(gucs: dict) -> str:
    return ("enable_resource_track = %s：数据库没开资源监控，不记录作业与算子的内存"
            % gucs.get("enable_resource_track", "off"))


def _level_fact(gucs: dict) -> str:
    return "resource_track_level = %s：资源监控只记到语句一级，不记录算子" % _level(gucs)


def _record_off_fact(gucs: dict) -> str:
    return ("enable_resource_record = %s：资源监控的结果不落历史表（gs_wlm_*_info 没有数据）"
            % gucs.get("enable_resource_record", "off"))


def param_facts(cap: Capability, historical: bool = False) -> tuple:
    """因参数取值而没有 WLM 算子级数据的事实句(与 assess 同一判法);视图缺失、权限这类原因不在这里。"""
    g = dict(cap.gucs)
    out = []
    if not _on(g, "enable_resource_track", "on"):
        out.append(_track_off_fact(g))
    elif _level(g) != "operator":
        out.append(_level_fact(g))
    if historical and not _on(g, "enable_resource_record", "on"):
        out.append(_record_off_fact(g))
    return tuple(out)


def assess(gucs: dict, catalog: Catalog) -> Capability:
    """Decide layer availability from the GUCs and the probed catalog (pure)."""
    reasons: dict[str, str] = {}

    track_on = _on(gucs, "enable_resource_track", "on")
    level = _level(gucs)
    # 没读到(白名单脚本是旧版没取它,或本内核没有这个参数)不等于 off:旧版 memanalyze.gucs 不取
    # enable_resource_record,这里按 off 处理,报告就写「= off(需设为 on)」—— openGauss 5.0.3 上它实际是 on。
    # 读不到就照常去查历史表,查出来是空的再由 wlm.py 把前置参数逐个摆出来。
    record_on = _on(gucs, "enable_resource_record", "on")

    track_off_reason = _track_off_fact(gucs)

    # --- L4: SQL-level memory ------------------------------------------------
    sql_available = True
    if not track_on:
        sql_available = False
        reasons["L4"] = track_off_reason
    elif not catalog.has("wlm_session"):
        sql_available = False
        reasons["L4"] = catalog.reason("wlm_session")

    # --- L5: operator-level memory -------------------------------------------
    operator_available = True
    if not track_on:
        operator_available = False
        reasons["L5"] = track_off_reason
    elif level != "operator":
        operator_available = False
        reasons["L5"] = _level_fact(gucs)
    elif not catalog.has("wlm_operator"):
        operator_available = False
        reasons["L5"] = catalog.reason("wlm_operator")

    # --- history -------------------------------------------------------------
    history_available = True
    if not record_on:
        history_available = False
        reasons["history"] = _record_off_fact(gucs)
    elif not catalog.has("wlm_session_hist"):
        history_available = False
        reasons["history"] = catalog.reason("wlm_session_hist")

    # --- L2: memory contexts -------------------------------------------------
    context_available = catalog.has("session_ctx") or catalog.has("thread_ctx")
    if not context_available:
        reasons["L2"] = catalog.reason("session_ctx")

    return Capability(
        gucs=gucs,
        sql_available=sql_available,
        operator_available=operator_available,
        history_available=history_available,
        context_available=context_available,
        reasons=reasons,
    )
