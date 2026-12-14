"""管控 API 投影器:TopSql、慢 SQL、实时会话、数据库表与锁。数据取 model/platform_sql、platform_nodes 与各节点的 State。

  api.tpops.topsql.list           POST /gaussdb/v3/instances/{id}/top-sqls                 TPOPS API 参考 §4.16.1
  api.gaussdb.slowsql.nodes       POST /gaussdb/v3/{project_id}/instances/{id}/slow-sql-execute-node
  api.gaussdb.slowsql.list        POST /gaussdb/v3/{project_id}/instances/{id}/slow-sql-list
  api.gaussdb.slowsql.detail      POST /gaussdb/v3/{project_id}/instances/{id}/slow-sql-detail
  api.tpops.slowsql.nodes / list / detail                 TPOPS 同名接口(路径无项目 ID)
  api.gaussdb.session.realtime    POST /gaussdb/v3/{project_id}/instances/{id}/real-time-session
  api.tpops.session.realtime      POST /gaussdb/v3/instances/{id}/real-time-session
  api.tpops.session.nodes         GET  /gaussdb/v3/instances/{id}/key-view-execute-node
  api.tpops.db.relation_locks     GET  /gaussdb/v3/instances/{id}/database/relation-and-lock

口径(字段照 hw-api-catalog 的 response_fields 与两份 API 参考的响应示例):
  - 路径(慢 SQL 还有请求体)里的实例 ID 不是本实例 → 404 DBS.200002;节点 ID 认不出 → 400 参数错误。
  - TopSql:platform_sql.top_sql 在 [start_time, end_time] 内三个节点合并的语句级累计差
    (与库内 TopSql 同一批 unique_sql_id),按总耗时从高到低;offset 是页码(从 1 起,文档「默认值为1」),
    limit 默认 10(1–100),给 total_page;
    时间单位毫秒:db_time 总耗时,avg_elapse_time / cpu_time / io_time 是每次平均,max_elapse_time 取模型的最大耗时;
    cpu_percent / io_percent = 本语句 CPU / IO 占窗口内全部语句的百分比("0.03%" 写法);returned_rows、tuples_fetched
    按每次平均返回行(模型没有单独的读取元组计数);hash_* 与 net_* 模型里没有,给 0.0;component_name 是语句跑过的
    DN 编号拼起来("dn_6001_6002_6003");time 是统计截止时刻(带毫秒的 Z 串)。db_user_name 按用户相等过滤,
    sql_template 按包含过滤。
  - 慢 SQL 节点:实例的三个 DN 节点(主节点在前),component_type 为 DN。
  - 慢 SQL 列表:platform_sql.slow_groups(执行历史按平台保留期 30 天、耗时 ≥ threshold 秒),按 (节点, 语句) 汇总,
    慢执行总耗时从高到低;threshold 必须是 1–99 的整数;node_ids 不能为空。GaussDB 的耗时是微秒串,TPOPS 是毫秒串
    (两份文档字段表各自写明);buffer_hit_ratio = 命中块 /(命中 + 物理读);GaussDB 另给 sql_hit_ratio = 慢执行次数占
    该语句窗口内总执行次数的比例(TopSql 同源)。执行计划没有采集,query_plan 给空串。
  - 慢 SQL 详情:该 sql_id 在窗口内、所选节点上的每次执行(执行历史同源,不再按阈值筛),新的在前;GaussDB 的开始 /
    结束时间写 "yyyy-mm-dd hh:mm:ss +0000"、耗时微秒串;TPOPS 写毫秒时间戳、耗时毫秒串(字段表写「开始时间ms」)。
    执行历史里没有客户端端口和规划耗时,client_port 给空串、plan_time 给 "0";lock_count 有锁等待计 1。
  - 实时会话:该节点此刻的客户端会话(platform_sql.live_sessions,与库内 pg_stat_activity 同一批,不含后台线程与
    GRMP 自己),按会话建立先后;component_id 必须是该节点上的 DN 组件名(dn_6001 这样);节点 DN 异常时没有会话。
    wait 照 pg_stat_activity.waiting:在等锁为 "t";block_session 是锁图里挡住它的会话的会话 ID,没有为空串;
    时间字段是毫秒时间戳;query_runtime 只对 active 会话给("00:00:22.641774" 写法),exec_time 是它的整秒数。
    文档示例里的 trans_num / rollback_num / sql_num 模型里没有逐会话的计数,不给(不编造)。
  - 关键视图执行节点:各节点的 DN 组件(type DN,detail Normal / Disconnected,distributed_id 60011)。
  - 表与锁:主节点此刻、name 库上的情况。user_count / app_count 是连在该库上的客户端会话的去重用户数 / 应用数;
    relations_info 是该库各表的活 / 死元组与顺序扫描占比(seq_scan /(seq_scan + idx_scan)),集中式没有数据倾斜,
    data_skew 给 "0";按死元组从多到少。locks_info 只列表锁与行锁(带表名的锁),按会话的语句开始时刻从早到晚
    (最早的往往是源头);计数(total / rel / row / other)按该库上的全部锁(other 含 virtualxid、transactionid)。
    table_limit 同时限制两张列表的条数,默认 100(1–1000)。数字照示例写成字符串。name 不是现有库 → 400 参数错误。
同一世界、同一参数、同一时刻结果确定,与调用方连在哪个实例上无关(每个节点各取一份 State)。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ...api_platform import param_error
from ..model import platform_nodes as pn
from ..model import platform_sql as ps
from ..model import platform_time as pt
from ..model.platform_ids import NodeIds
from . import _api_util as u

COMPONENT_DN = "DN"
DN_PREFIX = "dn_"
NO_COUNTER = 0.0                   # 模型里没有的计数(哈希、网络收发)
NO_PLAN = ""
NO_PLAN_TIME_MS = 0.0
NO_PORT = ""
THRESHOLD_MIN, THRESHOLD_MAX = 1, 99
TOP_DEFAULT_LIMIT = 10
US_PER_MS = 1000.0
MS_UNIT = 1.0
RATIO_DIGITS = 4
WAIT_YES, WAIT_NO = "t", "f"
ACTIVE = "active"
TABLE_LIMIT_DEFAULT, TABLE_LIMIT_MAX = 100, 1000
DATA_SKEW_CENTRALIZED = "0"
LOCK_TYPE_NAMES = {"relation": "Table", "tuple": "Row"}
BACKGROUND = "background"


# -- 共用 -----------------------------------------------------------------------------

def _dur(ms: float, unit: float) -> str:
    """耗时(毫秒)→ 文档的整数串(unit=1000 为微秒,1 为毫秒)。"""
    return str(int(round(max(0.0, ms) * unit)))


def _pct(part: float, whole: float) -> str:
    return "%.2f%%" % (part / whole * 100.0 if whole > 0 else 0.0)


def _ratio(value: float) -> str:
    return str(round(value, RATIO_DIGITS))


def _component_name(nodes: Sequence[str]) -> str:
    numbers = sorted(str(pn.node_number(n)) for n in nodes)
    return DN_PREFIX + "_".join(numbers)


def _sql_id(typed: Mapping[str, Any], key: str = "sql_id") -> int:
    text = str(typed.get(key) or "").strip()
    if not text.isdigit():
        raise param_error(key)
    return int(text)


# -- TopSql ---------------------------------------------------------------------------

def _user_match(users: str, wanted: Any) -> bool:
    return wanted in (None, "") or str(wanted) in users.split(",")


def _template_match(query: str, wanted: Any) -> bool:
    return wanted in (None, "") or str(wanted).lower() in query.lower()


def _top_item(st, r: ps.TopRow, totals: Tuple[float, float], at: float) -> Dict[str, Any]:
    calls = max(r.calls, 1)
    avg_rows = r.rows / calls
    return {
        "unique_sql_id": str(r.sql_id), "sql_template": r.query, "db_user_name": r.user, "calls": r.calls,
        "db_time": u.round2(r.total_ms), "avg_elapse_time": u.round2(r.total_ms / calls),
        "max_elapse_time": u.round2(r.max_ms), "cpu_time": u.round2(r.cpu_ms / calls),
        "io_time": u.round2(r.io_ms / calls), "cpu_percent": _pct(r.cpu_ms, totals[0]),
        "io_percent": _pct(r.io_ms, totals[1]), "returned_rows": int(round(avg_rows)),
        "tuples_fetched": u.round2(avg_rows), "hash_count": NO_COUNTER, "hash_time": NO_COUNTER,
        "net_recv_time": NO_COUNTER, "net_send_time": NO_COUNTER,
        "component_name": _component_name(r.nodes), "time": pt.iso_ms_z(st, at),
    }


def tpops_topsql_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    a, b = u.window(st, typed, required=True)
    rows = ps.top_sql(st, a, b, pn.node_tuple(st))
    totals = (sum(r.cpu_ms for r in rows), sum(r.io_ms for r in rows))
    hits = [r for r in rows if _user_match(r.user, typed.get("db_user_name"))
            and _template_match(r.query, typed.get("sql_template"))]
    picked = u.page(hits, typed, default_limit=TOP_DEFAULT_LIMIT, page_number=True)
    limit, number = int(typed.get("limit", TOP_DEFAULT_LIMIT)), int(typed.get("offset", 1))
    at = min(b, st.t)
    return {"limit": limit, "offset": number, "total_page": int(math.ceil(len(hits) / float(limit))),
            "total_count": len(hits), "rows": [_top_item(st, r, totals, at) for r in picked]}


# -- 慢 SQL ---------------------------------------------------------------------------

def _slow_node(st, n: NodeIds, platform: str) -> Dict[str, Any]:
    return {"node_id": n.node_id, "node_name": n.shown(platform), "role": n.role, "instance_id": u.instance_id(st),
            "component_type": COMPONENT_DN}


def _slowsql_nodes(st, typed: Mapping[str, Any], platform: str) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"nodes": [_slow_node(st, n, platform) for n in u.nodes_of(st, None)]}


def gaussdb_slowsql_nodes(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slowsql_nodes(st, typed, pn.GAUSSDB)


def tpops_slowsql_nodes(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slowsql_nodes(st, typed, pn.TPOPS)


def _slow_scope(st, typed: Mapping[str, Any]) -> Tuple[List[NodeIds], float, float]:
    """实例(路径与请求体)、时间窗、节点。"""
    u.check_instance(st, typed.get("instance_id"))
    if "body_instance_id" in typed:
        u.check_instance(st, typed["body_instance_id"])
    a, b = u.window(st, typed, required=True)
    return u.nodes_of(st, typed.get("node_ids")), a, b


def _threshold(typed: Mapping[str, Any]) -> int:
    value = typed.get("threshold")
    if isinstance(value, bool):
        raise param_error("threshold")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise param_error("threshold") from None
    if not THRESHOLD_MIN <= number <= THRESHOLD_MAX:
        raise param_error("threshold")
    return number


def _node_calls(st, nodes: Sequence[str], a: float, b: float) -> Dict[Tuple[str, int], int]:
    """各节点各语句在窗口内的总执行次数(TopSql 同源),算慢执行占比用。"""
    out: Dict[Tuple[str, int], int] = {}
    for node in nodes:
        for r in ps.top_sql(st, a, b, (node,)):
            out[(node, r.sql_id)] = r.calls
    return out


def _slow_info(st, g: ps.SlowGroup, unit: float, platform: str) -> Dict[str, Any]:
    nid = pn.ids(st).node_by_name(g.node)
    avg_rows = int(round(g.avg("rows")))
    return {"sql_id": str(g.sql_id), "user_name": g.user, "sql_text": g.text, "query_plan": NO_PLAN,
            "calls": g.calls, "avg_exec_time": _dur(g.avg("ms"), unit), "avg_cpu_time": _dur(g.avg("cpu_ms"), unit),
            "avg_io_time": _dur(g.avg("io_ms"), unit), "avg_returned_rows": avg_rows, "avg_fetched_rows": avg_rows,
            "buffer_hit_ratio": _ratio(g.hit_ratio), "node_id": nid.node_id, "node_name": nid.shown(platform)}


def _slow_list(st, typed: Mapping[str, Any], unit: float, with_hit: bool, platform: str) -> Dict[str, Any]:
    nodes, a, b = _slow_scope(st, typed)
    threshold = _threshold(typed)
    names = tuple(n.node_name for n in nodes)
    groups = ps.slow_groups(st, names, a, b, threshold)
    if typed.get("sql_id") not in (None, ""):
        groups = [g for g in groups if str(g.sql_id) == str(typed["sql_id"]).strip()]
    calls = _node_calls(st, names, a, b) if with_hit and groups else {}
    items = []
    for g in groups:
        item = _slow_info(st, g, unit, platform)
        if with_hit:
            total = max(calls.get((g.node, g.sql_id), 0), g.calls)
            item["sql_hit_ratio"] = _ratio(g.calls / float(total))
        items.append(item)
    return {"slow_sql_infos": items, "total": len(items)}


def gaussdb_slowsql_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slow_list(st, typed, US_PER_MS, with_hit=True, platform=pn.GAUSSDB)


def tpops_slowsql_list(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slow_list(st, typed, MS_UNIT, with_hit=False, platform=pn.TPOPS)


def _detail_item(st, rec, node: NodeIds, tpops: bool) -> Dict[str, Any]:
    unit = MS_UNIT if tpops else US_PER_MS
    stamp = pt.epoch_ms if tpops else pt.utc_text
    return {"sql_id": str(rec.sql_id), "user_name": rec.user, "client_ip": rec.client, "client_port": NO_PORT,
            "sql_text": rec.text, "query_plan": NO_PLAN, "start_time": stamp(st, rec.start),
            "finish_time": stamp(st, rec.finish), "returned_rows": int(round(rec.rows)),
            "fetched_rows": int(round(rec.rows)), "fetched_pages": int(round(rec.blks_read + rec.blks_hit)),
            "hit_pages": int(round(rec.blks_hit)), "total_time": _dur(rec.duration_ms, unit),
            "cpu_time": _dur(rec.cpu_ms, unit), "plan_time": _dur(NO_PLAN_TIME_MS, unit),
            "io_time": _dur(rec.io_ms, unit), "lock_count": 1 if rec.lock_ms > 0 else 0,
            "lock_time": _dur(rec.lock_ms, unit), "node_id": node.node_id,
            "node_name": node.shown(pn.TPOPS if tpops else pn.GAUSSDB)}


def _slow_detail(st, typed: Mapping[str, Any], tpops: bool) -> Dict[str, Any]:
    nodes, a, b = _slow_scope(st, typed)
    sql_id = _sql_id(typed)
    hits = []
    for n in nodes:
        hits += [(r, n) for r in ps.slow_records(st, n.node_name, a, b, 0.0) if r.sql_id == sql_id]
    hits.sort(key=lambda x: (-x[0].start, x[1].node_name, x[0].pid))
    items = [_detail_item(st, r, n, tpops) for r, n in hits]
    return {"slow_sql_details": items, "total": len(items)}


def gaussdb_slowsql_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slow_detail(st, typed, tpops=False)


def tpops_slowsql_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    return _slow_detail(st, typed, tpops=True)


# -- 实时会话与关键视图节点 ------------------------------------------------------------------

def _runtime(seconds: float) -> str:
    us = int(round(max(0.0, seconds) * 1e6))
    whole, frac = divmod(us, 1000000)
    hours, rest = divmod(whole, 3600)
    return "%02d:%02d:%02d.%06d" % (hours, rest // 60, rest % 60, frac)


def _ms_or_none(st, t: Optional[float]) -> Optional[int]:
    return None if t is None else pt.epoch_ms(st, t)


def _session_item(st, live: ps.LiveSession, sid_of: Mapping[int, int]) -> Dict[str, Any]:
    v = live.view
    running = v.state == ACTIVE and v.query_start is not None
    blocker = "" if live.blocker_pid is None else str(sid_of.get(live.blocker_pid, live.blocker_pid))
    return {"session_id": str(v.sessionid), "pid": str(v.pid), "unique_sql_id": str(v.sql_id),
            "database_name": v.db, "client_ip": v.client_addr, "user_name": v.user,
            "wait": WAIT_YES if v.lock_wait is not None else WAIT_NO, "block_session": blocker,
            "wait_event": v.wait.event, "state": v.state,
            "query_runtime": _runtime(st.t - v.query_start) if running else "", "query": v.query,
            "back_end_start": pt.epoch_ms(st, v.backend_start), "transaction_start": _ms_or_none(st, v.xact_start),
            "query_start": _ms_or_none(st, v.query_start), "application_name": v.app,
            "exec_time": str(int(max(0.0, st.t - v.query_start))) if running else "0"}


def _session_match(v, typed: Mapping[str, Any]) -> bool:
    pairs = ((v.db, "database_name"), (v.client_addr, "client_ip"), (v.user, "user_name"))
    return all(typed.get(key) in (None, "") or value == str(typed[key]) for value, key in pairs)


def session_realtime(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    node = u.node_of(st, typed.get("node_id"))
    if str(typed.get("component_id") or "") != node.node_name:
        raise param_error("component_id")
    if not pn.node_view(st, node.node_name, st.t).healthy:
        return {"sessions": []}
    lives = ps.live_sessions(st, node.node_name)
    sid_of = {lv.view.pid: lv.view.sessionid for lv in lives}
    return {"sessions": [_session_item(st, lv, sid_of) for lv in lives if _session_match(lv.view, typed)]}


def tpops_session_nodes(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    dns = [c for c in pn.components(st, st.t) if c.kind == COMPONENT_DN]
    return {"nodes": [{"node_id": c.node.ids.node_id, "node_name": c.node.ids.shown(pn.TPOPS), "role": c.role,
                       "type": c.kind, "component_id": c.name, "distributed_id": c.distributed_id, "detail": c.detail}
                      for c in dns]}


# -- 数据库上的表与锁 -----------------------------------------------------------------------

def _table_limit(typed: Mapping[str, Any]) -> int:
    raw = typed.get("table_limit")
    if raw in (None, ""):
        return TABLE_LIMIT_DEFAULT
    text = str(raw).strip()
    if not text.isdigit() or not 1 <= int(text) <= TABLE_LIMIT_MAX:
        raise param_error("table_limit")
    return int(text)


def _relation(ns, table) -> Tuple[int, Dict[str, str]]:
    stat = ns.table_stat(table.qualified)
    seq, idx = stat.counters.get("seq_scan", 0.0), stat.counters.get("idx_scan", 0.0)
    share = seq / (seq + idx) if seq + idx > 0 else 0.0
    return stat.n_dead_tup, {"table_name": table.qualified, "data_skew": DATA_SKEW_CENTRALIZED,
                             "sequence_scan_percent": "%.2f" % share, "live_rows": str(stat.n_live_tup),
                             "dead_rows": str(stat.n_dead_tup)}


def _relations(ns, db: str, limit: int) -> List[Dict[str, str]]:
    pairs = [_relation(ns, tb) for tb in ns.model.catalog.tables_in(db)]
    pairs.sort(key=lambda p: (-p[0], p[1]["table_name"]))
    return [item for _dead, item in pairs[:limit]]


def _lock_start(row) -> float:
    v = row.session
    return next(t for t in (v.query_start, v.xact_start, v.backend_start) if t is not None)


def _lock_item(st, row) -> Dict[str, Any]:
    v, lock = row.session, row.lock
    return {"table_name": lock.relation, "pid": str(v.pid),
            "lock_obj_id": lock.xid_of if lock.locktype == "tuple" else "", "lock_mode": lock.mode,
            "query_start_time": str(int(pt.epoch_s(st, _lock_start(row)))), "query_id": str(v.sql_id),
            "is_granted": bool(row.granted), "grant_lock_type": LOCK_TYPE_NAMES[lock.locktype],
            "app_name": v.app, "user_name": v.user}


def _lock_counts(rows: Sequence[Any]) -> Dict[str, str]:
    rel = sum(1 for r in rows if r.lock.locktype == "relation")
    tup = sum(1 for r in rows if r.lock.locktype == "tuple")
    return {"total_lock_count": str(len(rows)), "rel_lock_count": str(rel), "row_lock_count": str(tup),
            "other_lock_count": str(len(rows) - rel - tup)}


def tpops_relation_locks(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    db = str(typed.get("name") or "")
    if st.model.catalog.database(db) is None:
        raise param_error("name")
    limit = _table_limit(typed)
    ns = pn.node_state(st, pn.primary_name(st))
    views = [v for v in ns.sessions_at(st.t) if v.kind != BACKGROUND and v.db == db]
    rows = [r for r in st.model.lock_graph(ns.inst.name, st.t).rows if r.session.db == db]
    table_rows = sorted((r for r in rows if r.lock.locktype in LOCK_TYPE_NAMES),
                        key=lambda r: (_lock_start(r), r.session.pid, not r.granted))
    out: Dict[str, Any] = {"user_count": str(len({v.user for v in views})),
                           "app_count": str(len({v.app for v in views if v.app})),
                           "relations_info": _relations(ns, db, limit),
                           "locks_info": [_lock_item(st, r) for r in table_rows[:limit]]}
    out.update(_lock_counts(rows))
    return out


API_PROJECTORS = {
    "api.tpops.topsql.list": tpops_topsql_list,
    "api.gaussdb.slowsql.nodes": gaussdb_slowsql_nodes,
    "api.gaussdb.slowsql.list": gaussdb_slowsql_list,
    "api.gaussdb.slowsql.detail": gaussdb_slowsql_detail,
    "api.tpops.slowsql.nodes": tpops_slowsql_nodes,
    "api.tpops.slowsql.list": tpops_slowsql_list,
    "api.tpops.slowsql.detail": tpops_slowsql_detail,
    "api.gaussdb.session.realtime": session_realtime,
    "api.tpops.session.realtime": session_realtime,
    "api.tpops.session.nodes": tpops_session_nodes,
    "api.tpops.db.relation_locks": tpops_relation_locks,
}
