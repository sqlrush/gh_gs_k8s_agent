"""二级执行:按编号执行一条白名单条目(参数先校验),必要时在本机内存里再加工,大结果落盘。"""
from __future__ import annotations

import csv
import dataclasses
import io
import os
import pathlib
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import io_util
from ..config import state_dir
from ..grmp import routing
from . import localsql
from .catalog import ADHOC, OURS, WlEntry
from .params import ADHOC_LIMIT_MAX

DISPLAY_ROWS = 50
RESULTS_SUBDIR = "wl-results"
_SAFE = re.compile(r"[^A-Za-z0-9_-]")


@dataclasses.dataclass(frozen=True)
class RunPlan:
    entry: WlEntry
    values: Dict[str, str]
    local_sql: str = ""
    max_rows: int = 2000
    session: str = ""
    now_text: str = ""                    # 库当前时刻:本地 SQL 里的 'now' 按它算


def precheck_local_sql(entry: WlEntry, local_sql: str) -> None:
    """条目的输出列已知时,先在空表上试一遍本地 SQL:写错了在发请求之前就退回,不白花一次执行次数。"""
    p = entry.parsed
    if not local_sql or p.star or not p.columns or any(c == "?column?" for c in p.columns):
        return
    localsql.run(list(p.columns), [], local_sql, now_text="2000-01-01 00:00:00")


def _columns(rows: Sequence[Dict[str, Any]], entry: WlEntry) -> List[str]:
    if rows:
        return [str(k) for k in rows[0].keys()]
    return [] if entry.parsed.star else list(entry.parsed.columns)


def results_dir() -> pathlib.Path:
    reports = os.environ.get("GSDB_REPORTS_DIR", "").strip()
    base = pathlib.Path(reports).expanduser() if reports else state_dir()
    return base / RESULTS_SUBDIR / time.strftime("%Y%m%d")


def save_csv(columns: Sequence[str], rows: Sequence[Sequence[str]], session: str, entry_id: str) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(list(columns))
    writer.writerows(rows)
    name = "%s-%s-%s.csv" % (_SAFE.sub("_", session or "nosession")[:40], time.strftime("%H%M%S"),
                             _SAFE.sub("_", entry_id)[:40])
    path = results_dir() / name
    io_util.atomic_write_0600(path, buf.getvalue())
    return str(path)


def shape(plan: RunPlan, rows: Sequence[Dict[str, Any]], fetched_at: str = "",
          extra_notes: Sequence[str] = ()) -> Dict[str, Any]:
    """取回的行 → run 的 JSON 输出(截断、本地 SQL、落盘)。fetched_at 不给按现在算。LocalSqlError 原样抛出。"""
    entry = plan.entry
    raw = len(rows)
    kept = list(rows[:plan.max_rows])
    columns = _columns(kept, entry)
    notes: List[str] = list(extra_notes)
    if raw > plan.max_rows:
        notes.append("已截断：取回 %d 行，只有前 %d 行进入加工，结论只基于这 %d 行" % (raw, plan.max_rows, plan.max_rows))
    if plan.local_sql:
        res = localsql.run(columns, kept, plan.local_sql, now_text=plan.now_text)
        out_cols, out_rows = list(res.columns), localsql.as_text_rows(res.rows)
        if plan.now_text and localsql.mentions_now(plan.local_sql):
            notes.append("本地 SQL 里的当前时刻（'now'、CURRENT_TIMESTAMP 等）按库当前时刻 %s 计算" % plan.now_text)
    else:
        out_cols = columns
        out_rows = [["" if r.get(c) is None else str(r.get(c)) for c in columns] for r in kept]
    saved = None
    if len(out_rows) > DISPLAY_ROWS:
        try:
            saved = save_csv(out_cols, out_rows, plan.session, entry.id)
            notes.append("结果 %d 行，这里只列前 %d 行，全部见 %s" % (len(out_rows), DISPLAY_ROWS, saved))
        except OSError as exc:              # 报告目录写不了:照常给前 50 行,并说清全量没落盘
            notes.append("结果 %d 行，这里只列前 %d 行；全部结果没能写进文件（%s），需要时用本地 SQL 汇总"
                         % (len(out_rows), DISPLAY_ROWS, exc.strerror or type(exc).__name__))
    if entry.exec_db == "business" and plan.values.get(routing.PARAM) == routing.POSTGRES:
        notes.append("这个会话没有核实过切库，业务库条目按 postgres 执行")
    if entry.origin == OURS and entry.name == "env.top_tables":
        notes.append("这份大表清单按容量筛选。死元组数是统计估算，即使未达到行数上限，"
                     "重新排序也只代表入选表，无法据此确定全库死元组排名。清理时间为空只表示没有读到记录。")
    limit_note = limit_hit_note(entry, plan.values, raw)
    notes += [limit_note] if limit_note else []
    extra = {}
    if not plan.local_sql and "state" in columns:
        from ..skillrecord.row_context import group_readings
        groups = group_readings(columns, kept, sampled_at=plan.now_text,
                                truncated=raw > plan.max_rows or bool(limit_note))
        if groups:
            extra["idle_samples"] = [{"text": g.text, "sessions": g.count, "rows": list(g.refs)} for g in groups[:5]]
    return {**extra, "entry": {"id": entry.id, "name": entry.name, "origin": entry.origin,
                      "sources": list(entry.parsed.sources)},     # 查询目标:结果没有名称列时台账拿它当对象
            "params": dict(plan.values), "exec_db": entry.exec_db, "raw_rows": raw, "truncated": raw > plan.max_rows,
            "limit_hit": bool(limit_note), "local_sql": plan.local_sql or None, "columns": out_cols,
            "rows": out_rows[:DISPLAY_ROWS], "row_count": len(out_rows), "saved_to": saved,
            "fetched_at": fetched_at or localsql.now_text(), "notes": notes}


_PLACEHOLDER_ONLY = re.compile(r"^\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}$")


def row_cap(entry: WlEntry, values: Dict[str, str]) -> Tuple[Optional[int], str]:
    """这次执行的行数上限:(行数, 参数名)。主查询 LIMIT 是参数就取本次取值;是常数就取它(参数名为空);
    认不出 LIMIT 时看有没有叫 limit 的参数。都没有返回 (None, "")。"""
    text = entry.parsed.clause("limit").strip()
    m = _PLACEHOLDER_ONLY.match(text)
    name = m.group(1) if m else ("limit" if not text else "")
    value = str(values.get(name, "")).strip() if name else ""
    if value.isdigit():
        return int(value), name
    if text.isdigit():
        return int(text), ""
    return None, ""


def limit_hit_note(entry: WlEntry, values: Dict[str, str], raw: int) -> str:
    """返回行数正好等于行数上限:结果可能不全。没碰到上限返回空串。"""
    cap, name = row_cap(entry, values)
    if cap is None or cap <= 0 or raw != cap:
        return ""
    if not name:
        return "返回 %d 行，正好等于条目登记的行数上限 %d，结果可能不全；需要全量时改用限行更大或带过滤参数的条目" % (raw, cap)
    if entry.origin == ADHOC and cap >= ADHOC_LIMIT_MAX:
        return "返回 %d 行，正好等于 %s（已是上限 %d），结果可能不全；改用带过滤参数或已汇总的条目" % (raw, name, cap)
    return "返回 %d 行，正好等于 %s，结果可能不全；需要全量时调大 %s%s" % (
        raw, name, name, "（上限 %d）" % ADHOC_LIMIT_MAX if entry.origin == ADHOC else "")


def execute(client: Any, plan: RunPlan) -> Dict[str, Any]:
    """发请求(按 id)并整理输出。GrmpError / LocalSqlError 原样抛出。"""
    rows = client.invoke_id(plan.entry.id, plan.values)
    return shape(plan, rows)


def is_adhoc(entry: WlEntry) -> bool:
    return entry.origin == ADHOC
