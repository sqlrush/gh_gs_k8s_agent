"""范围槽(④)与变化槽(⑤)里的「语句」部分:平台 TopSQL、慢 SQL、SQL PATCH、计划绑定(巡检镜像设计 §3.2、§4.4 第 10–12、17–18 行)。

平台侧的语句数据保留期比库内语句历史长,可以补库内取不到的那一段;与库内 topsql / slowsql 对照时注意口径:
- 慢 SQL 的耗时单位两个平台不同(GaussDB 管理面是微秒,TPOPS 是毫秒),这里一律换成**毫秒**(列名带 _ms);
- TopSQL 的耗时文档没写单位,看示例是毫秒,列名照平台原样不加后缀,docstring 写明。
"""
from __future__ import annotations

import dataclasses
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.errors import BAD_PARAMS
from . import apis, clock as _clock, flatten, instance
from .result import MgmtResult
from .session import MgmtSession

DEFAULT_HOURS = 1
DEFAULT_THRESHOLD_S = 1          # 慢 SQL 阈值(秒,平台取值 1–99)
TOP_LIMIT = 20
PLAN_PAGE = 20
# 两个接口的 offset 都是页码,但起点不同(文档原话与请求示例):TopSQL「当前页码」从 1 起(TPOPS §4.5.13,0 回参数错误);
# 计划绑定「起始页码,取值范围:大于等于0的整数」、示例 0(GaussDB §4.12.1),传 1 会跳过第一页。都只取第一页。
TOP_FIRST_PAGE = 1
PLAN_FIRST_PAGE = 0
# 慢 SQL 详情是逐次执行记录,高频语句一个时间窗能有上万行(接口没有分页参数):只交耗时最长的这么多行给模型,
# 调用方可用 limit 调,但不超过 DETAIL_HARD_MAX —— 再多模型也读不过来,要看全量该缩小时间窗或按节点查。
DETAIL_MAX_ROWS = 50
DETAIL_HARD_MAX = 200
# 慢 SQL 耗时的换算系数(→ 毫秒):GaussDB 管理面文档写「微秒」,TPOPS 写「毫秒」
_SLOW_UNIT_TO_MS = {apis.G: 0.001, apis.T: 1.0}


def _nodes(s: MgmtSession, api: str, info: instance.InstanceInfo,
           node: Optional[str]) -> Tuple[Tuple[str, ...], Optional[MgmtResult]]:
    """慢 SQL 要的节点 id 集合(平台要求非空):不给 node 用全部节点。"""
    ids = info.node_ids(node)
    if ids:
        return ids, None
    what = "本实例里没有节点 %s" % node if node else "平台实例信息里没有节点 id,慢 SQL 接口要求至少一个节点"
    return (), s.fail(api, BAD_PARAMS, "参数不合法:" + what)


def _ms(value: Any, factor: float) -> Optional[float]:
    found = flatten.num(value)
    return round(found * factor, 3) if found is not None else None


def top_sql(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
            limit: int = TOP_LIMIT, user: Optional[str] = None, **kw: Any) -> MgmtResult:
    """时间窗内的平台 TopSQL(api.tpops.topsql.list,只有 TPOPS 有)。缺省最近 DEFAULT_HOURS 小时,limit 最多 100。

    rows 按平台顺序:sql_template、unique_sql_id、db_user_name、component_name(如 dn_6001_6002_6003)、calls(次)、
    db_time(总耗时)、avg_elapse_time、max_elapse_time、cpu_time、io_time(平均,单位文档未写、示例为毫秒)、
    cpu_percent、io_percent(百分数,数值)、returned_rows、tuples_fetched、time(数据库时钟)。"""
    api, info, fail = instance.target(s, apis.T_TOPSQL)
    if fail is not None:
        return fail
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_id": info.instance_id, "start_time": _clock.db_to_iso_utc(win.start, s.clock),
                        "end_time": _clock.db_to_iso_utc(win.end, s.clock), "db_user_name": user,
                        "offset": TOP_FIRST_PAGE, "limit": max(1, min(int(limit), 100))})
    if not res.ok:
        return s.settle(res)
    nums = ("calls", "db_time", "avg_elapse_time", "max_elapse_time", "cpu_time", "io_time", "cpu_percent",
            "io_percent", "returned_rows", "tuples_fetched")
    rows = [{"sql_template": flatten.text(r.get("sql_template")), "unique_sql_id": r.get("unique_sql_id"),
             "db_user_name": r.get("db_user_name"), "component_name": r.get("component_name"),
             **{k: flatten.num(r.get(k)) for k in nums}, "time": _clock.to_db(r.get("time"), s.clock)}
            for r in flatten.records(res.raw, "rows")]
    return s.finish(res, rows, win.note)


def _slow_body(info: instance.InstanceInfo, s: MgmtSession, win, node_ids) -> Dict[str, Any]:
    return {"instance_id": info.instance_id, "body_instance_id": info.instance_id, "node_ids": list(node_ids),
            "start_time": _clock.db_to_ms(win.start, s.clock), "end_time": _clock.db_to_ms(win.end, s.clock)}


def _slow_row(r: Mapping[str, Any], factor: float, roles: Mapping[str, str]) -> Dict[str, Any]:
    node = str(r.get("node_id") or "")
    return {"sql_id": r.get("sql_id"), "node_id": node or None, "node_role": roles.get(node) or None,
            "calls": flatten.num(r.get("calls")), "avg_exec_ms": _ms(r.get("avg_exec_time"), factor),
            "avg_cpu_ms": _ms(r.get("avg_cpu_time"), factor), "avg_io_ms": _ms(r.get("avg_io_time"), factor),
            "buffer_hit_ratio": flatten.num(r.get("buffer_hit_ratio")), "sql_text": flatten.text(r.get("sql_text")),
            "query_plan": flatten.text(r.get("query_plan"))}


def slow_sql_list(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                  threshold: int = DEFAULT_THRESHOLD_S, node: Optional[str] = None, sql_id: Optional[str] = None,
                  **kw: Any) -> MgmtResult:
    """时间窗内的平台慢 SQL:先 api.gaussdb.slowsql.list,没开通用 api.tpops.slowsql.list。缺省最近 DEFAULT_HOURS 小时,
    阈值 threshold 秒(1–99);node 不给查全部节点;sql_id 只有 GaussDB 管理面支持过滤。

    rows 按平均耗时倒序:sql_id、node_id、node_role、calls(次)、avg_exec_ms、avg_cpu_ms、avg_io_ms(毫秒,
    两平台单位已统一)、buffer_hit_ratio(平台原值转数)、sql_text(SQL 模板)、query_plan。"""
    api, info, fail = instance.target(s, *apis.PREFER["slow_list"])
    if fail is not None:
        return fail
    node_ids, bad = _nodes(s, api, info, node)
    if bad is not None:
        return bad
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    body = {**_slow_body(info, s, win, node_ids), "threshold": max(1, min(int(threshold), 99))}
    if api == apis.G_SLOW_LIST and sql_id:
        body = {**body, "sql_id": sql_id}
    res = s.fetch(api, body)
    if not res.ok:
        return s.settle(res)
    roles = {n.id: n.role for n in info.nodes}
    rows = [_slow_row(r, _SLOW_UNIT_TO_MS[apis.product(api)], roles) for r in flatten.records(res.raw, "slow_sql_infos")]
    rows.sort(key=lambda r: -(r["avg_exec_ms"] or 0))
    return s.finish(res, rows, win.note)


def slow_sql_detail(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                    sql_id: str = "", node: Optional[str] = None, limit: int = DETAIL_MAX_ROWS,
                    **kw: Any) -> MgmtResult:
    """一条慢 SQL 在时间窗内的逐次执行:先 api.gaussdb.slowsql.detail,没开通用 api.tpops.slowsql.detail。
    sql_id 必填(取自 slow_sql_list);缺省最近 DEFAULT_HOURS 小时。平台一次可能回上万行:只留耗时最长的 limit 行
    (缺省 DETAIL_MAX_ROWS,最多 DETAIL_HARD_MAX;耗时一样的留开始得晚的),note 写「共 N 行,只取前 M 行」,
    raw 也只留这些行。

    rows 按开始时间排序:sql_id、node_id、node_role、start_time、finish_time(数据库时钟;平台给毫秒数或
    '…+0000' 串都认)、elapsed_ms(两者之差,毫秒;缺一端为 None)、returned_rows、fetched_pages、sql_text、query_plan。"""
    api, info, fail = instance.target(s, *apis.PREFER["slow_detail"])
    if fail is not None:
        return fail
    if not str(sql_id or "").strip():
        return s.fail(api, BAD_PARAMS, "参数不合法:没给 sql_id(先用 slow_sql_list 取)")
    node_ids, bad = _nodes(s, api, info, node)
    if bad is not None:
        return bad
    win, bad = s.window_or_fail(api, start, end, DEFAULT_HOURS)
    if bad is not None:
        return bad
    res = s.fetch(api, {**_slow_body(info, s, win, node_ids), "sql_id": str(sql_id)})
    if not res.ok:
        return s.settle(res)
    roles = {n.id: n.role for n in info.nodes}
    items = flatten.records(res.raw, "slow_sql_details")
    cap = max(1, min(int(limit or DETAIL_MAX_ROWS), DETAIL_HARD_MAX))
    kept = _slowest([(_detail_row(s, r, roles), r) for r in items], cap)
    rows = sorted((row for row, _ in kept), key=lambda r: r["start_time"] or "")
    if len(items) <= cap:
        return s.finish(res, rows, win.note)
    trimmed = dataclasses.replace(res, raw={"slow_sql_details": [r for _, r in kept], "total_rows": len(items)})
    note = "共 %d 行,只取前 %d 行(耗时最长的,按开始时间排列;要看全部请缩小时间窗或按节点查)" % (len(items), cap)
    return s.finish(trimmed, rows, ";".join(n for n in (win.note, note) if n))


def _slowest(pairs: Sequence[Tuple[Dict[str, Any], Any]], cap: int) -> List[Tuple[Dict[str, Any], Any]]:
    """(行, 原始记录) 里挑耗时最长的 cap 个;耗时一样(或都算不出)的,开始得晚的优先。"""
    by_recent = sorted(pairs, key=lambda p: p[0]["start_time"] or "", reverse=True)
    return sorted(by_recent, key=lambda p: -(p[0]["elapsed_ms"] if p[0]["elapsed_ms"] is not None else -1))[:cap]


def _detail_row(s: MgmtSession, r: Mapping[str, Any], roles: Mapping[str, str]) -> Dict[str, Any]:
    begin, finish = _clock.to_db(r.get("start_time"), s.clock), _clock.to_db(r.get("finish_time"), s.clock)
    a, b = _clock.to_ms(r.get("start_time")), _clock.to_ms(r.get("finish_time"))   # 用原值算,库钟文本只到秒
    node = str(r.get("node_id") or "")
    return {"sql_id": r.get("sql_id"), "node_id": node or None, "node_role": roles.get(node) or None,
            "start_time": begin, "finish_time": finish,
            "elapsed_ms": round(b - a, 3) if a is not None and b is not None else None,
            "returned_rows": flatten.num(r.get("returned_rows")), "fetched_pages": flatten.num(r.get("fetched_pages")),
            "sql_text": flatten.text(r.get("sql_text")), "query_plan": flatten.text(r.get("query_plan"))}


def _one_node(s: MgmtSession, api: str, info: instance.InstanceInfo,
              node: Optional[str]) -> Tuple[str, Optional[MgmtResult]]:
    """要单个节点的接口:给了 node 按它找,没给用主节点。"""
    ids = info.node_ids(node) if node else ((info.primary_node(),) if info.primary_node() else ())
    if ids:
        return ids[0], None
    return "", s.fail(api, BAD_PARAMS, "参数不合法:%s" % ("本实例里没有节点 %s" % node if node else "找不到主节点"))


def sql_patches(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                sql_id: str = "", node: Optional[str] = None, **kw: Any) -> MgmtResult:
    """一条 SQL 在某节点上的 SQL PATCH:先 api.gaussdb.sql_patch.list,没开通用 api.tpops.sql_patch.list。
    sql_id 必填(慢 SQL 的 sql_id / unique_sql_id);node 不给用主节点。start / end 不用。

    rows 每个 PATCH 一行:node_id、sql_id、patch_name、hint(PATCH 内容)、patch_status。没有 PATCH 时 0 行。"""
    api, info, fail = instance.target(s, *apis.PREFER["sql_patch"])
    if fail is not None:
        return fail
    if not str(sql_id or "").strip():
        return s.fail(api, BAD_PARAMS, "参数不合法:没给 sql_id")
    node_id, bad = _one_node(s, api, info, node)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_id": info.instance_id, "node_id": node_id, "sql_id": str(sql_id)})
    if not res.ok:
        return s.settle(res)
    items = flatten.records(res.raw, "patches", "sql_patches", "list") or (
        [res.raw] if isinstance(res.raw, Mapping) and res.raw.get("patch_name") else [])
    rows = [{"node_id": node_id, "sql_id": str(sql_id), "patch_name": p.get("patch_name"), "hint": p.get("hint"),
             "patch_status": p.get("patch_status")} for p in items]
    return s.finish(res, rows)


def plan_bindings(s: MgmtSession, start: Optional[str] = None, end: Optional[str] = None, *,
                  sql_id: str = "", node: Optional[str] = None, **kw: Any) -> MgmtResult:
    """一条 SQL 的执行计划绑定情况(api.gaussdb.plan.bindings,只有 GaussDB 管理面有)。sql_id 必填(归一化 SQL ID);
    node 不给用主节点。start / end 不用。

    rows 每个计划一行:node_id、sql_id、plan_id、sql_hash、status(绑定状态)、cost(计划开销,数值)、outline(计划概览)。"""
    api, info, fail = instance.target(s, apis.G_PLAN_BINDINGS)
    if fail is not None:
        return fail
    if not str(sql_id or "").strip():
        return s.fail(api, BAD_PARAMS, "参数不合法:没给 sql_id")
    node_id, bad = _one_node(s, api, info, node)
    if bad is not None:
        return bad
    res = s.fetch(api, {"instance_id": info.instance_id, "node_id": node_id, "sql_id": str(sql_id),
                        "page_size": PLAN_PAGE, "offset": PLAN_FIRST_PAGE})
    if not res.ok:
        return s.settle(res)
    rows = [{"node_id": node_id, "sql_id": str(sql_id), "plan_id": p.get("plan_id"), "sql_hash": p.get("sql_hash"),
             "status": p.get("status"), "cost": flatten.num_or_raw(p.get("cost")),
             "outline": flatten.text(p.get("outline"))}
            for p in flatten.records(res.raw, "sql_plan_bind_state_list")]
    return s.finish(res, rows)


__all__: List[str] = ["top_sql", "slow_sql_list", "slow_sql_detail", "sql_patches", "plan_bindings"]
