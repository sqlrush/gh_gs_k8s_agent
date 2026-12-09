"""仍在执行的语句此刻的运行态计划与索引目录,记成台账证据。

**为什么要有这一项。** 模型自己跑 explain.py --pid 拿到的计划不进台账,机制里写「排序写临时文件、没有合适的索引」
会被证据门以「实测证据没有支持该机制」退回。两处入口都把计划记进台账:
  · 首诊发现仍在执行、以磁盘读写为主的长语句(running_sql)时,在时限内顺手取它的运行态计划;
  · `diagnose.py plan-branch --pid <pid>`:模型要看某个会话此刻的计划时用它代替 explain.py --pid,计划同样记进台账。

取数不加白名单脚本:运行态计划与 explain.py --pid 同一条 gs_get_explain 脚本(不执行该语句,
common/kernel_funcs 先探测签名);索引目录与 sqltune 同一条 sqltune.indexes。
摘要格式里的「已核对索引目录」与 sqltune 记进台账的计划证据一致:证据门据此认可「无索引 / 缺索引」这类机制。
"""
from __future__ import annotations

import datetime as _dt
import re
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import kernel_funcs as kf
from ..grmp.safe_call import format_unavailable, safe_run
from .dispatch import _extract_sql_objects

PLAN_SOURCE = "triage.running_plan"
PLAN_METRIC = "runtime_plan"
PLAN_BRIEF_BYTES = 700
INDEX_SCRIPT = "sqltune.indexes"
_COST = re.compile(r"\(cost=[^()]*?\s(rows=\d+\s+width=\d+)\)")
_BARE_TABLE = re.compile(r"[a-z_][a-z0-9_$]*", re.ASCII)
_SORT = re.compile(r"^\s*(?:->\s*)?Sort\b", re.M)


def _plan_brief(plan: str) -> str:
    """去掉每个节点的代价区间(保留估算行数与行宽),超长截断。"""
    text = "\n".join(_COST.sub(r"(\1)", line).rstrip() for line in plan.strip().splitlines() if line.strip())
    data = text.encode("utf-8")
    if len(data) <= PLAN_BRIEF_BYTES:
        return text
    return data[:PLAN_BRIEF_BYTES].decode("utf-8", errors="ignore").rstrip() + "…"


def _index_catalog(runner: Any, tables: Sequence[str], skipped: List[str]) -> str:
    bare = sorted({t.rpartition(".")[2].lower() for t in tables if _BARE_TABLE.fullmatch(t.rpartition(".")[2].lower())})
    if not bare:
        return ""
    result = safe_run(runner, INDEX_SCRIPT, {"names": ",".join("'%s'" % t for t in bare)})
    if not result.ok:
        skipped.extend(format_unavailable([result]))
        return ""
    schemas = {t.partition(".")[0].lower() for t in tables if "." in t}
    defs = [str(r.get("index_def") or "") for r in result.rows
            if r.get("index_def") and (not schemas or str(r.get("schema_name") or "").lower() in schemas)]
    return "；".join(defs) or "未查到索引"


def runtime_plan(runner: Any, objects: Sequence[str], skipped: List[str]) -> Optional[Dict[str, Any]]:
    """objects[0] 是会话 pid,其余是语句号与表名。返回 TriageEvidence 的字段;内核没有 gs_get_explain 或没取到时返回 None。"""
    pid = str(objects[0])
    probe = kf.probe(runner)
    if not probe.has_explain:
        skipped.append("%s:%s" % (kf.PROBE_SCRIPT, kf.missing_note(probe) or "本内核没有 gs_get_explain，取不到运行态计划"))
        return None
    try:
        plan = kf.runtime_plan(runner, pid, probe.explain_args or "")
    except kf.NoRuntimePlan as exc:
        skipped.append("%s:%s" % (kf.RUNTIME_PLAN_SCRIPT, str(exc)[:120]))
        return None
    except Exception as exc:                      # noqa: BLE001 —— 取计划失败只记降级,不拖垮首诊
        skipped.append("%s:执行异常(%s)" % (kf.RUNTIME_PLAN_SCRIPT, str(exc)[:120]))
        return None
    catalog = _index_catalog(runner, [o for o in objects if "." in o], skipped)
    summary = "会话 pid=%s 此刻的运行态计划（gs_get_explain 取内核里正在执行的计划，未执行该语句；行数为估算）：%s" % (
        pid, _plan_brief(plan))
    if catalog:
        summary += "。已核对索引目录：" + catalog
    return {"source": PLAN_SOURCE, "category": "sql", "metric": PLAN_METRIC, "objects": tuple(objects),
            "summary": summary}


def runtime_plans(runner: Any, found: Sequence[Mapping[str, Any]], *, deadline: float, skipped: List[str],
                  clock: Callable[[], float] = time.monotonic) -> Tuple[Dict[str, Any], ...]:
    """为首诊找到的每条长语句取运行态计划(首诊剩余时间不足 1 秒就不取)。"""
    plans = []
    for fields in found:
        if clock() + 1.0 >= deadline:
            skipped.append("%s:首诊剩余时间不够，没取运行态计划" % kf.RUNTIME_PLAN_SCRIPT)
            break
        plan = runtime_plan(runner, tuple(fields["objects"]), skipped)
        if plan:
            plans.append(plan)
    return tuple(plans)


def plan_shows_sort(plan_item: Any) -> bool:
    return bool(_SORT.search(plan_item.summary.partition("。已核对索引目录")[0]))


def session_objects(runner: Any, pid: int) -> Tuple[str, ...]:
    """plan-branch --pid:会话 pid 加上它当前语句里的表名(取不到语句就只有 pid)。"""
    try:
        session = kf.session_by_pid(runner, pid)
    except Exception:                              # noqa: BLE001 —— 取不到语句只少了表名,计划照取
        session = None
    return (str(pid), *_extract_sql_objects(session.query if session else ""))


def evidence_item(fields: Mapping[str, Any]):
    """把字段包成可追加进台账的实测证据(编号由 append_items 分配)。"""
    from ..evidence.ledger import EvidenceItem

    ts = _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    return EvidenceItem(id="", kind="measured", confirmed=True, ts=ts, **fields)


def record(runner: Any, ledger_path: str, ledger: Any, pid: int) -> str:
    """plan-branch --pid:取会话此刻的运行态计划与索引目录,追加进台账;返回给模型看的一行结果。"""
    from ..evidence.ledger import append_items, update_ledger

    skipped: List[str] = []
    fields = runtime_plan(runner, session_objects(runner, pid), skipped)
    if not fields:
        return "没取到会话 pid=%s 此刻的运行态计划：%s" % (pid, "；".join(skipped) or "内核没有返回计划")
    updated, _ = update_ledger(ledger_path, ledger, lambda current: append_items(current, [evidence_item(fields)]))
    item = updated.items[-1]
    return "已记入台账 %s：%s" % (item.id, item.summary)
