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
from ..env_profile.expectations import parse_memory_mb
from ..grmp.safe_call import format_unavailable, safe_run
from .dispatch import _extract_sql_objects

PLAN_SOURCE = "triage.running_plan"
PLAN_METRIC = "runtime_plan"
PLAN_BRIEF_BYTES = 700
INDEX_SCRIPT = "sqltune.indexes"
TABLES_SCRIPT = "sqltune.tables"           # 与 sqltune 计划证据同一条(当前页数、目录估算行数)
_COST = re.compile(r"\(cost=[^()]*?\s(rows=\d+\s+width=\d+)\)")
_BARE_TABLE = re.compile(r"[a-z_][a-z0-9_$]*", re.ASCII)
_SORT = re.compile(r"^\s*(?:->\s*)?Sort\b", re.M)
# 计划节点读的表(Seq Scan / Index Scan … on X):语句只截了前一段、FROM 落在截断之后时,靠它认出这条语句在读哪张表
_SCAN_ON = re.compile(r"\b(?:Seq|Index|Index Only|Bitmap Heap|Tid|CStore|Partitioned Seq)\s+Scan(?:\s+Backward)?"
                      r"(?:\s+using\s+\S+)?\s+on\s+([A-Za-z_][\w$]*(?:\.[A-Za-z_][\w$]*)?)", re.I)


def scanned_tables(plan: str) -> Tuple[str, ...]:
    """运行态计划里扫描节点读的表(有模式就带模式,没有就是裸表名),按出现先后去重。"""
    return tuple(dict.fromkeys(m.group(1) for m in _SCAN_ON.finditer(str(plan or ""))))
# 排序 / 哈希节点的估算行数与行宽(「Sort Key:」「Hash Join」不算)
_SPILL_NODE = re.compile(r"^\s*(?:->\s*)?(?:Vector\s+)?(Sort|Hash)\s+\((?:cost=[^()]*?\s)?rows=(\d+)\s+width=(\d+)\)", re.M)
_MIB = 1024 ** 2
_GIB = 1024 ** 3
FAR_OVER = 10                               # 估算量是 work_mem 的这么多倍以上写「远超」


def _size_text(size: float) -> str:
    return "%.1f GB" % (size / _GIB) if size >= _GIB else "%.0f MB" % max(size / _MIB, 1.0)


def spill_estimate(plan: str, work_mem: str = "") -> str:
    """计划里最大的排序 / 哈希节点按 rows × width 估算的数据量,与 work_mem(环境档案参数)对照。没有这类节点返回空串。"""
    nodes = [(int(rows) * int(width), kind, int(rows), int(width)) for kind, rows, width in _SPILL_NODE.findall(plan)]
    if not nodes:
        return ""
    size, kind, rows, width = max(nodes)
    word = "排序" if kind == "Sort" else "哈希"
    head = "%s量约 %d 行 × %d 字节 ≈ %s" % (word, rows, width, _size_text(size))
    mem = parse_memory_mb(work_mem, default_unit="kB") if work_mem else None
    if not mem:
        tail = "，超过 work_mem 的部分会写临时文件（按计划估算，不是实测）"
    elif size <= mem * _MIB:
        return head + "，在当前 work_mem（%g MB，取自环境档案参数）以内（按计划估算，不是实测）" % mem
    else:
        degree = "远超" if size >= FAR_OVER * mem * _MIB else "超过"
        tail = "，%s当前 work_mem（%g MB，取自环境档案参数），%s段会写临时文件（按计划估算，不是实测）" % (degree, mem, word)
    return head + tail + "；库级临时文件计数要等语句结束才计入，此刻看不到"


def _number(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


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


def _table_sizes(runner: Any, tables: Sequence[str], skipped: List[str]) -> str:
    """计划涉及的表「当前 N 页、目录估算 M 行」(与 sqltune 计划证据 plan_summary 同一写法)。"""
    bare = sorted({t.rpartition(".")[2].lower() for t in tables if _BARE_TABLE.fullmatch(t.rpartition(".")[2].lower())})
    if not bare:
        return ""
    result = safe_run(runner, TABLES_SCRIPT, {"names": ",".join("'%s'" % t for t in bare)})
    if not result.ok:
        skipped.extend(format_unavailable([result]))
        return ""
    schemas = {t.partition(".")[0].lower() for t in tables if "." in t}
    parts = []
    for row in result.rows:
        schema, name = str(row.get("nspname") or ""), str(row.get("relname") or "")
        pages, tuples = _number(row.get("curpages")), _number(row.get("reltuples"))
        if not name or pages is None or tuples is None or (schemas and schema.lower() not in schemas):
            continue
        parts.append("%s 当前 %d 页，目录估算 %d 行" % ("%s.%s" % (schema, name) if schema else name, pages, tuples))
    return "。".join(parts)


def runtime_plan(runner: Any, objects: Sequence[str], skipped: List[str], work_mem: str = "",
                 ) -> Optional[Dict[str, Any]]:
    """objects[0] 是会话 pid,其余是语句号与表名。返回 TriageEvidence 的字段;内核没有 gs_get_explain 或没取到时返回 None。
    work_mem 取自环境档案参数(pack._param),有排序 / 哈希节点时用来对照估算量;取不到时只写估算量。"""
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
    estimate = spill_estimate(plan, work_mem)
    if estimate:
        summary += "。" + estimate
    known = {str(o).lower() for o in objects}
    scanned = tuple(t for t in scanned_tables(plan) if t.lower() not in known)
    return {"source": PLAN_SOURCE, "category": "sql", "metric": PLAN_METRIC, "objects": (*objects, *scanned),
            "summary": summary}


def runtime_plans(runner: Any, found: Sequence[Mapping[str, Any]], *, deadline: float, skipped: List[str],
                  clock: Callable[[], float] = time.monotonic, work_mem: str = "") -> Tuple[Dict[str, Any], ...]:
    """为首诊找到的每条长语句取运行态计划(首诊剩余时间不足 1 秒就不取)。"""
    plans = []
    for fields in found:
        if clock() + 1.0 >= deadline:
            skipped.append("%s:首诊剩余时间不够，没取运行态计划" % kf.RUNTIME_PLAN_SCRIPT)
            break
        plan = runtime_plan(runner, tuple(fields["objects"]), skipped, work_mem)
        if plan:
            plans.append(plan)
    return tuple(plans)


def _bare(name: Any) -> str:
    return str(name).lower().rsplit(".", 1)[-1]


def _qualified_names(fields: Sequence[Mapping[str, Any]]) -> Dict[str, set]:
    """本次首诊各条长语句 / 运行态计划里带模式的表名,按裸表名分组。"""
    out: Dict[str, set] = {}
    for f in fields:
        for o in f.get("objects") or ():
            name = str(o).lower()
            if "." in name:
                out.setdefault(_bare(name), set()).add(name)
    return out


def _scanned_by_pid(running: Sequence[Mapping[str, Any]], plans: Sequence[Mapping[str, Any]]) -> Dict[str, List[str]]:
    """会话 pid → 运行态计划扫描节点读的表:计划摘要里认出的,加上计划对象里长语句没有的(摘要截短时的兜底)。
    计划的对象里也抄着长语句的对象(含截断残名),不能整份当成扫描到的表。"""
    from_sql = {str(f["objects"][0]): {str(o).lower() for o in f["objects"]} for f in running if f.get("objects")}
    out: Dict[str, List[str]] = {}
    for p in plans:
        objs = [str(o) for o in p.get("objects") or ()]
        if not objs:
            continue
        seen = [t.lower() for t in scanned_tables(str(p.get("summary") or ""))]
        seen += [o.lower() for o in objs[1:] if not o.isdigit() and o.lower() not in from_sql.get(objs[0], set())]
        out.setdefault(objs[0], []).extend(t for t in dict.fromkeys(seen) if t not in out.get(objs[0], []))
    return out


def _with_tables(objects: Sequence[str], scanned: Sequence[str], qualified: Mapping[str, set]) -> Tuple[str, ...]:
    bares = {_bare(t) for t in scanned}
    # 截断在标识符中间留下的残名:是计划里某张表名的前缀、本身又不是计划里的表(只认表名,会话号 / 语句号照留)
    kept = [o for o in objects if o.isdigit() or _bare(o) in bares or not any(b.startswith(_bare(o)) for b in bares)]
    for table in scanned:
        names = qualified.get(_bare(table), set())
        full = next(iter(names)) if "." not in table and len(names) == 1 else ""
        kept += [n for n in (full, table) if n and n not in kept]
    return tuple(kept)


def with_scanned_tables(running: Sequence[Mapping[str, Any]], plans: Sequence[Mapping[str, Any]]) -> Tuple[tuple, tuple]:
    """长语句的文本只截了前一段、FROM 落在截断之后时,它的对象里没有正在读的表,证据门按对象关联根因与证据就对不上。
    把同一会话运行态计划扫描节点读的表并进长语句(和计划本身)的对象:计划里是裸表名、而本次首诊里带模式的全名只有一个
    对得上时补上全名(对不上或有多个就只记裸表名,不猜模式);截断留下的残名不再作对象。没有运行态计划的原样返回。"""
    scanned = _scanned_by_pid(running, plans)
    if not scanned:
        return tuple(running), tuple(plans)
    qualified = _qualified_names([*running, *plans])

    def merged(fields: Mapping[str, Any]) -> Mapping[str, Any]:
        objs = [str(o) for o in fields.get("objects") or ()]
        tables = scanned.get(objs[0]) if objs else None
        return {**fields, "objects": _with_tables(objs, tables, qualified)} if tables else fields
    return tuple(merged(f) for f in running), tuple(merged(f) for f in plans)


def plan_shows_sort(plan_item: Any) -> bool:
    return bool(_SORT.search(plan_item.summary.partition("。已核对索引目录")[0]))


def session_objects(runner: Any, pid: int) -> Tuple[str, ...]:
    """plan-branch --pid:会话 pid 加上它当前语句里的表名(取不到语句就只有 pid)。"""
    try:
        session = kf.session_by_pid(runner, pid)
    except Exception:                              # noqa: BLE001 —— 取不到语句只少了表名,计划照取
        session = None
    return (str(pid), *_extract_sql_objects(session.query if session else ""))


def db_stamp(instance: Any = "") -> str:
    """此刻的采集时刻:档案里有库钟偏移就写库钟点「YYYY-MM-DD HH:MM:SS」,换不了照旧写带时区的容器钟点
    (出素材时 db_clock_text 标「容器钟，正文不写」)。instance 同 db_clock_text.to_db(档案键 / 档案)。"""
    from ..evidence import db_clock_text

    container = _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    return db_clock_text.to_db(container, instance)[0]


def evidence_item(fields: Mapping[str, Any], instance: Any = ""):
    """把字段包成可追加进台账的实测证据(编号由 append_items 分配);采集时刻按台账实例的库钟写。"""
    from ..evidence.ledger import EvidenceItem

    return EvidenceItem(id="", kind="measured", confirmed=True, ts=db_stamp(instance), **fields)


def record(runner: Any, ledger_path: str, ledger: Any, pid: int, work_mem: str = "") -> str:
    """plan-branch --pid:取会话此刻的运行态计划、索引目录与涉及表的页数 / 行数,追加进台账;返回给模型看的一行结果。"""
    from ..evidence.ledger import append_items, update_ledger

    skipped: List[str] = []
    objects = session_objects(runner, pid)
    fields = runtime_plan(runner, objects, skipped, work_mem)
    if not fields:
        return "没取到会话 pid=%s 此刻的运行态计划：%s" % (pid, "；".join(skipped) or "内核没有返回计划")
    sizes = _table_sizes(runner, [o for o in objects if "." in o], skipped)
    if sizes:
        fields = {**fields, "summary": fields["summary"] + "。" + sizes}
    updated, _ = update_ledger(ledger_path, ledger, lambda current: append_items(current, [evidence_item(fields, getattr(current, "instance_key", ""))]))
    item = updated.items[-1]
    return "已记入台账 %s：%s" % (item.id, item.summary)
