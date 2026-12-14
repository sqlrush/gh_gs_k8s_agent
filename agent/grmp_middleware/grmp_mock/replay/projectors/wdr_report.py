"""原生 WDR 报告:wdr.native_report(SELECT generate_wdr_report(b, e, 'all', scope, node) AS report_line)。

一行、一整段 HTML。页头(样式、脚本、标题)与表格写法照基线录像里的 openGauss 报告;正文只出技能留底用得上的几节,
数都与本家族其他脚本同源(两快照之差):
  - 报告类型 / 快照 / 主机(CPU 与内存取 InstanceModel.host,与 env.os_runtime 同源;版本取 identity.version);
  - 库级统计(history_inst.db_totals,= wdr.db_stat);
  - 等待事件 Top 10(State.wait_totals 逐事件取整,类与 wdr.waits / waitevent 同一归类);
  - 按耗时排的语句 Top 10(history_stmt.counters_at,= wdr.top_sql 的配对部分)。
真库报告(约 1MB)其余各节(Load Profile、Instance Efficiency、对象统计、配置等)不出(待核实:技能只落盘留底,不解析正文)。
报错:快照不存在、起止颠倒、范围或节点名不对时按真库报错;报错原文按 openGauss 源码的意思写(待核实)。
"""
from __future__ import annotations

import html
import math
from typing import Iterable, List, Sequence

from ..model import history_inst as hi
from ..model import history_stmt as hs
from ..model.realtime_stats import wait_class
from . import _util as u
from . import projector
from .wdr_common import SqlError, sec, snap_pair, wdr_state

_TOP_N = 10
_HEAD = """<html lang="en"><head><title>openGauss WDR Workload Diagnosis Report</title>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<style type="text/css">
a.wdr {font:bold 8pt Arial,Helvetica,sans-serif;color:#663300;vertical-align:top;margin-top:0pt; margin-bottom:0pt;}
table.tdiff {  border_collapse: collapse; }
body.wdr {font:bold 10pt Arial,Helvetica,Geneva,sans-serif;color:black; background:White;}
h1.wdr {font:bold 20pt Arial,Helvetica,Geneva,sans-serif;color:#8B0000;background-color:White;border-bottom:1px solid #cccc99;margin-top:0pt; margin-bottom:0pt;padding:0px 0px 0px 0px;}
h2.wdr {font:bold 18pt Arial,Helvetica,Geneva,sans-serif;color:#8B0000;background-color:White;margin-top:4pt; margin-bottom:0pt;}
h3.wdr {font:bold 16pt Arial,Helvetica,Geneva,sans-serif;color:#8B0000;background-color:White;margin-top:4pt; margin-bottom:0pt;}
li.wdr {font: 8pt Arial,Helvetica,Geneva,sans-serif; color:black; background:White;}
th.wdrnobg {font:bold 8pt Arial,Helvetica,Geneva,sans-serif; color:black; background:White;padding-left:4px; padding-right:4px;padding-bottom:2px}
th.wdrbg {font:bold 8pt Arial,Helvetica,Geneva,sans-serif; color:White; background:#8F170B;padding-left:4px; padding-right:4px;padding-bottom:2px}
td.wdrnc {font:8pt Arial,Helvetica,Geneva,sans-serif;color:black;background:#F4F6F6; vertical-align:top;word-break: break-word; max-width: 300px;}
td.wdrc {font:8pt Arial,Helvetica,Geneva,sans-serif;color:black;background:White; vertical-align:top;word-break: break-word; max-width: 300px;}
</style>
<style type="text/css">
#SQL_Text2>table{width:100%}
#SQL_Text2>table tr td:nth-child(-n+2) {width:8%;word-break:break-all;}
</style>
<script type="text/javascript">
function msg(htmlId, inputname, objname, titlename) {
if (document.getElementById(inputname).value == "1") {
    document.getElementById(objname).style.display="block";
    document.getElementById(htmlId).innerHTML = "-" + titlename;
    document.getElementById(inputname).value = "0";
} else {
    document.getElementById(objname).style.display="none";
    document.getElementById(htmlId).innerHTML = "+" + titlename;
    document.getElementById(inputname).value = "1";
}}</script>
</head><body class="wdr"
><h1 class="wdr">Workload Diagnosis Report</h1><p />
"""
_SEP = "</table></div>\n<p />\n<hr align=\"left\" width=\"20%\" /><p />\n<p />\n"


def _table(summary: str, header: Sequence[str], rows: Iterable[Sequence], right: Sequence[bool]) -> str:
    """openGauss 报告的表格写法:表头一行,数据行没有 <tr> 开头、以 </tr> 结尾,底色隔行交替。"""
    out = ['<table border="0" class="tdiff" summary="This table displays %s"><tr>\n' % summary]
    out.append("".join('<th class="wdrbg" scope="col">%s</th>' % h for h in header) + "</tr>\n")
    for i, row in enumerate(rows):
        cls = "wdrnc" if i % 2 == 0 else "wdrc"
        out.append("".join('<td class="%s" align="%s" >%s</td>' % (cls, "right" if r else "left", html.escape(str(v)))
                           for v, r in zip(row, right)) + "</tr>\n")
    return "".join(out) + _SEP


def _check(st, params, b, e) -> None:
    scope = u.p_str(params, "scope")
    if scope not in ("cluster", "node"):
        raise SqlError("ERROR:  Invalid report scope, should be 'cluster' or 'node'.")
    if b is None or e is None:
        missing = u.p_int(params, "begin", -1) if b is None else u.p_int(params, "end", -1)
        raise SqlError("ERROR:  snapshot id %d does not exist" % missing)
    if b.id >= e.id:
        raise SqlError("ERROR:  the end snapshot id must be greater than the begin snapshot id")
    node = u.p_str(params, "node")
    if scope == "node" and node != st.inst.node_name:
        raise SqlError("ERROR:  node name %s does not exist" % node)


def _host_rows(st) -> List[Sequence]:
    host = st.im.host or {}
    mem_gb = int(host.get("mem_bytes", 549755813888)) // (1024 ** 3)
    cores = st.im.cores
    return [(st.inst.node_name, cores, int(host.get("cpu_cores", cores)), int(host.get("sockets", 2)),
             "%d GB" % mem_gb, st.model.identity.version)]


def _db_rows(ws, b, e) -> List[Sequence]:
    end, beg = hi.db_totals(ws, e.t), hi.db_totals(ws, b.t)
    names = (("Commit", "xact_commit"), ("Rollback", "xact_rollback"), ("Blocks Read", "blks_read"),
             ("Blocks Hit", "blks_hit"), ("Deadlocks", "deadlocks"), ("Temp Bytes", "temp_bytes"))
    return [(label, end[k] - beg[k]) for label, k in names]


def _event_rows(ws, b, e) -> List[Sequence]:
    end, beg = ws.wait_totals(e.t), ws.wait_totals(b.t)
    rows = []
    for ev, w in end.items():
        typ = wait_class(ev)
        if typ == "STATUS":
            continue
        w0 = beg.get(ev)
        cnt = int(math.floor(w.count)) - (int(math.floor(w0.count)) if w0 else 0)
        us = int(math.floor(w.time_us)) - (int(math.floor(w0.time_us)) if w0 else 0)
        if us > 0:
            rows.append((typ, ev, cnt, us, us // cnt if cnt else 0))
    rows.sort(key=lambda r: (-r[3], r[1]))
    return rows[:_TOP_N]


def _sql_rows(ws, b, e) -> List[Sequence]:
    beg = {(c.sql_id, c.node, c.user): c for c in hs.counters_at(ws, b.t)}
    rows = []
    for c in hs.counters_at(ws, e.t):
        c0 = beg.get((c.sql_id, c.node, c.user))
        if c0 is None:
            continue
        calls, us = c.get("calls") - c0.get("calls"), c.get("elapsed_us") - c0.get("elapsed_us")
        if us > 0:
            rows.append((c.sql_id, c.node, c.user, us, calls, us // calls if calls else 0,
                         c.get("rows") - c0.get("rows"), c.query[:200]))
    rows.sort(key=lambda r: (-r[3], r[0]))
    return rows[:_TOP_N]


@projector("wdr.native_report")
def native_report(st, params):
    b, e = snap_pair(st, "begin", "end", params)
    _check(st, params, b, e)
    ws = wdr_state(st)
    scope = u.p_str(params, "scope")
    parts = [_HEAD,
             _table("report type", ("Report Type", "Report Scope", "Report Node"),
                    [("Summary + Detail", scope.capitalize(), u.p_str(params, "node"))], (False, False, False)),
             _table("snapshot info", ("Snapshot Id", "Start Time", "End Time"),
                    [(s.id, sec(st, s.t), sec(st, s.end_t)) for s in (b, e)], (True, False, False)),
             _table("host info", ("Host Node Name", "CPUs", "Cores", "Sockets", "Physical Memory", "openGauss Version"),
                    _host_rows(ws), (False, True, True, True, False, False)),
             _table("database stat", ("Metric", "Value"), _db_rows(ws, b, e), (False, True)),
             _table("top 10 events by total wait time", ("Type", "Event", "Waits", "Total Wait Time(us)",
                                                         "Avg Wait Time(us)"), _event_rows(ws, b, e),
                    (False, False, True, True, True)),
             _table("SQL ordered by elapsed time", ("Unique SQL Id", "Node Name", "User Name", "Total Elapse Time(us)",
                                                    "Calls", "Avg Elapse Time(us)", "Returned Rows", "SQL Text"),
                    _sql_rows(ws, b, e), (True, False, False, True, True, True, True, False)),
             "</body></html>"]
    return [{"report_line": "".join(parts)}]
