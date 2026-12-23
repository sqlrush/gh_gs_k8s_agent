"""gaussdb-health 的 --format json → 台账条目。

此刻巡检:时间口径是 checked_at。时段体检(mode=span,--from / --window):名字以 Window 开头的维度与
Evaluation Window 用评估时段(window.begin_ts – end_ts);「按应用的活跃会话」逐分钟一条,时刻取那一分钟;
其余维度的抬头写着「【当前值，不是时段内的】」,时间口径写明是当前值,不给时刻(JSON 里没有取数时刻,不编)。
每个维度的转法见 dims.py:概况一条、表格按 SPECS 逐格转、发现逐条转(子技能带来的发现在 source 里注明来源)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping

from . import dims
from .base import Scope, TableSpec, complete_minute, is_blank, now_scope, window_scope
from .dims import DimsRules

SKILL = "gaussdb-health"
ROW_LIMIT = dims.FALLBACK_ROW_LIMIT   # 长清单(长事务、写入来源、对象检查、时段 Top SQL)最多取前几行
CURRENT_MARK = "【当前值"            # 时段体检里不是时段内的维度,抬头以它开头
ASP_DIM = "Window Active Sessions by App"
APPS_DIM = "Connections by App"
IIT_METRICS = ("会话数", "最长空闲(s)", "近10分钟新开")

SPECS: Dict[str, TableSpec] = {
    "Overview": TableSpec(),
    "Connections": TableSpec(qualifiers=("state",), metrics=("会话数",)),
    # 按应用的连接:应用名是对象(连接类问题的落点);两列「多久」只进摘要
    APPS_DIM: TableSpec(keys=("应用",), metrics=("连接数", "其中空闲", "客户端地址数"),
                        texts=("最早一条已连多久", "最晚一条多久前建立"), limit=ROW_LIMIT),
    "Long & Idle Transactions": TableSpec(keys=("pid",), metrics=("时长(s)",), texts=("user", "state", "query"),
                                          limit=ROW_LIMIT),
    # 事务中空闲按语句归并(v1.7.2):语句(常量换成 ?)是对象,会话数、最长空闲、近 10 分钟新开几个是读数;
    # 最早 / 最近一条事务多久前开始是写成时长的文字(与 Connections by App 的两列同一写法),进摘要。
    # 每条读数的摘要带上同一类的其余几项(v1.7.3):一类的读数写在一起,引哪一条都不会把别的类的读数算到它头上
    # 回执一律是「维：对象 的 列 = N」(base._summary),下游按它解析、一级替代也靠它判定,不给哪一列换句式
    "Idle-in-Transaction by Statement": TableSpec(keys=("语句",), metrics=IIT_METRICS,
                                                  texts=(*IIT_METRICS, "最早一条事务开始于", "最近一条事务开始于", "用户"),
                                                  limit=ROW_LIMIT),
    "Slow SQL": TableSpec(keys=("sql_id",), metrics=("calls", "avg_ms", "total_s", "cpu_s"), texts=("query",)),
    "Checkpoint / WAL / Archiving": TableSpec(kv=True),
    "WAL / Write Sources": TableSpec(keys=("对象",), qualifiers=("来源",), metrics=("写入", "大字段(TOAST)"),
                                     texts=("说明",), limit=ROW_LIMIT),
    "Replication / Standby": TableSpec(keys=("standby",)),
    "Storage Usage": TableSpec(keys=("名称",), qualifiers=("类型",), metrics=("占用",)),
    "Transactions / Concurrency": TableSpec(kv=True),
    "Schema / Objects": TableSpec(kv=True, kv_object="对象", limit=ROW_LIMIT),
    "Evaluation Window": TableSpec(kv=True),
    "Window Load": TableSpec(kv=True),
    "Host CPU": TableSpec(kv=True),
    "Window Transactions": TableSpec(kv=True),
    "Window IO / Temp / Checkpoint": TableSpec(kv=True),
    "Window Waits": TableSpec(keys=("等待类",), metrics=("等待次数", "等待时长(秒)", "占总等待"), texts=("主要事件",)),
    "Window Top SQL": TableSpec(keys=("sql_id",), metrics=("窗口内调用", "窗口内耗时(s)", "平均(ms)"),
                                texts=("新出现", "query"), limit=ROW_LIMIT),
    ASP_DIM: TableSpec(metrics=("客户端活跃会话（平均）",), texts=("采样时刻数", "主要应用（平均活跃会话）"),
                       rank_by="客户端活跃会话（平均）"),
}


def _is_window_dim(name: str) -> bool:
    return name.startswith("Window ") or name == "Evaluation Window"


def _scope(payload: Mapping[str, Any], dim: Mapping[str, Any]) -> Scope:
    if payload.get("mode") != "span":
        return now_scope(str(payload.get("checked_at") or ""))
    win = payload.get("window") or {}
    if _is_window_dim(str(dim.get("dimension") or "")):
        return window_scope(win.get("begin_ts", ""), win.get("end_ts", ""))
    if str(dim.get("headline") or "").startswith(CURRENT_MARK):
        return Scope("此刻（取数时的当前值，不是时段内的）")
    return window_scope(win.get("begin_ts", ""), win.get("end_ts", ""))


def _asp_scope(payload: Mapping[str, Any]):
    """按应用的活跃会话:每分钟一行,时间口径是那一分钟(年份按评估时段起点补全);
    几分钟并成一行(「12-09 09:28 – 09:29」)时取起点那一分钟,口径里写全。"""
    begin = str((payload.get("window") or {}).get("begin_ts") or "")

    def scope(row: Mapping[str, Any]) -> Scope:
        minute = str(row.get("时间（分钟）") or "")
        return Scope("%s 这一分钟" % minute, ts=complete_minute(minute.split(" – ")[0], begin))
    return scope


def _finding_source(f: Mapping[str, Any]) -> str:
    return "%s（%s）" % (SKILL, f["skill"]) if not is_blank(f.get("skill")) else SKILL


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    specs = SPECS
    name = "Long & Idle Transactions"
    if any(isinstance(d, Mapping) and d.get("dimension") == name and "至少持续(秒)" in (d.get("headers") or [])
           for d in payload.get("dims") or []):
        specs = {**SPECS, name: TableSpec(keys=("会话",), qualifiers=("节点",), metrics=("至少持续(秒)",),
                                        texts=("事务开始", "最后采到"), limit=ROW_LIMIT)}
    rules = DimsRules(source=SKILL, specs=specs, scope_of=lambda dim: _scope(payload, dim),
                      row_scope_of=lambda dim: _asp_scope(payload) if dim.get("dimension") == ASP_DIM else None,
                      source_of=_finding_source)
    return dims.convert(payload, rules)
