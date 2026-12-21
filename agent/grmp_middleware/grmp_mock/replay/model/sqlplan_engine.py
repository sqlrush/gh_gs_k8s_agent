"""计划家族的入口:EXPLAIN(TEXT / JSON / YAML)、执行历史里的计划、运行态计划,三者同出一源。

取计划的顺序:
  1. 送来的 SQL 按归一文本(小写、常量与 $n 一律换成 ?、去掉 schema / 别名前缀)对上世界 sqls 里的某条;
  2. 对上了且世界 plans 小节给了这条 SQL 的计划、某个 variant 的条件在规划时刻成立 → 用它(代价仍按公式现算);
     否则 sqls[].plan / sqls[].plans 里有手写的 EXPLAIN 文本 → 用它(执行历史家族的写法);
  3. 都没有 → 按代价自动生成(sqlplan_auto),对不上世界 SQL 的也一样,只要表在目录里。
规划时用到的参数(代价常数、enable_*)取「执行这条 SQL 的账号 + 库」看到的值:实例级现值 + 库级 / 用户级覆盖
(model/env_params 同一口径)。EXPLAIN 由采集账号在所连的库上执行;执行历史与运行态用那次执行的账号与库。
"""
from __future__ import annotations

import functools
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import env_params, health_cfg, replay_ext
from . import sqlplan_cost as C
from . import sqlplan_render as R
from .sqlplan_actual import annotate, inherit_hash_actual
from .sqlplan_auto import PlanError, auto_plan, needed_map
from .sqlplan_nodes import Ctx, PNode
from .sqlplan_spec import build_variant, choose, choose_all, entries
from .sqlplan_sqltext import binds as bind_values, normalize, placeholders, shape
from .sqlplan_stats import find_table
from . import sqlplan_colcheck, sqlplan_loose, sqlplan_mode, sqlplan_textparse

PLANNABLE = ("select", "insert", "update", "delete")


@dataclass(frozen=True)
class Request:
    text: str                       # 要规划的语句正文
    sql_id: int                     # 对上的世界 SQL(0 = 没对上)
    t: float                        # 规划时刻
    user: str
    db: str
    masked: bool = False            # 执行历史:常量打码
    custom: bool = False            # 绑定参数按执行时的取值估
    binds: Tuple[Tuple[str, str], ...] = ()
    loose: bool = False             # 按 plans 的 match 宽松认出的(见 sqlplan_loose):没有成立的 variant 就自动规划
    mode: str = ""                  # 扩展 generic_plan:generic / custom / 空串(原口径),见 sqlplan_mode


def parts_of(st):
    hints = health_cfg.of(st).partitioned
    return lambda tb: len(tb.partitions) or (hints[tb.qualified].parts if tb.qualified in hints else 0)


@functools.lru_cache(maxsize=32)
def _world_norms(model) -> Tuple[Tuple[str, Any], ...]:
    return tuple((normalize(s.text), s) for s in model.workload.sqls)


def match_world(st, text: str, db: str):
    """送来的 SQL 对上世界里的哪条(同库优先)。"""
    norm = normalize(text)
    hits = [s for n, s in _world_norms(st.model) if n == norm]
    return next((s for s in hits if s.db == db), hits[0] if hits else None)


def session_gucs(st, t: float, db: str, user: str) -> Dict[str, str]:
    out = dict(st.model.identity.params_at(t))
    for name, (val, _src) in env_params.session_overrides(st, t, db, user).items():
        out[name] = val
    return out


def _text_plan(st, sql, t: float) -> Optional[str]:
    extra = sql.extra or {}
    plans = extra.get("plans")
    if isinstance(plans, list) and plans:
        chosen = None
        for item in plans:
            frm = item.get("from", "start")
            t0 = st.model.doc.instance_start if frm == "start" else st.model.doc.at(frm)
            if t0 <= t:
                chosen = str(item.get("text", "")) or chosen
        return chosen
    return str(extra["plan"]) if extra.get("plan") else None


def _base_ctx(st, req: Request, gucs: Mapping[str, str]) -> Ctx:
    cp = C.params_from(gucs)
    sh = shape(req.text)
    pages = 0.0
    for ref in sh.tables:
        tb = find_table(st, ref.name, req.db)
        if tb is not None:
            pages += max(1.0, tb.heap_bytes(req.t) / C.BLCKSZ)
    from dataclasses import replace
    return Ctx(st, req.t, replace(cp, total_pages=max(pages, 1.0)), req.masked, len(sh.tables) > 1, req.custom,
               req.mode)


def _world_tree(st, req: Request, ctx: Ctx, gucs: Mapping[str, str]) -> Optional[PNode]:
    sql = st.sql_by_id(req.sql_id) if req.sql_id else None
    if sql is None:
        return None
    entry = entries(st.model.doc).get(sql.id)
    if entry and sqlplan_mode.enabled(st) and sqlplan_mode.pick_of(entry) == "cheapest":
        node = _cheapest(st, req, ctx, gucs, sql, entry)
        if node is not None:
            return _query_part(node, req.text)
        var = None
    else:
        var = choose(st, entry, req.t, gucs, req.mode) if entry else None
    if var is not None:
        sh = shape(sql.text)
        needed = needed_map(st, sh, sql.text, req.db)
        node = build_variant(ctx, var, req.db, dict(req.binds), sh.limit, sh.aggregates, parts_of(st), needed)
        return _query_part(node, req.text)
    if req.loose:
        return None
    given = _text_plan(st, sql, req.t)
    return sqlplan_textparse.parse(given) if given else None


def _cheapest(st, req: Request, ctx: Ctx, gucs: Mapping[str, str], sql, entry) -> Optional[PNode]:
    """扩展 generic_plan 的 pick: cheapest:条件成立的 variant 各建一棵树,取总代价最小的(同代价取先写的)。"""
    holding = choose_all(st, entry, req.t, gucs, req.mode)
    if not holding:
        return None
    sh = shape(sql.text)
    needed = needed_map(st, sh, sql.text, req.db)
    trees = [build_variant(ctx, var, req.db, dict(req.binds), sh.limit, sh.aggregates, parts_of(st), needed)
             for var in holding]
    trees = [t for t in trees if t is not None]
    return min(trees, key=lambda n: n.cost.total) if trees else None


def _query_part(node: Optional[PNode], text: str) -> Optional[PNode]:
    """送来的是 SELECT、世界计划顶上是 Insert / Update / Delete(只取了语句的查询部分):去掉这一层。"""
    if node is not None and node.kind == "ModifyTable" and node.children and shape(text).kind == "select":
        return node.children[0]
    return node


def plan_tree(st, req: Request) -> PNode:
    """按请求出计划树(一次调用内缓存)。真库会报错的情形抛 PlanError。"""
    cache = st.__dict__.setdefault("_sqlplan_cache", {})
    if req in cache:
        return cache[req]
    gucs = session_gucs(st, req.t, req.db, req.user)
    ctx = _base_ctx(st, req, gucs)
    node = _world_tree(st, req, ctx, gucs)
    if node is None:
        node = auto_plan(ctx, req.text, req.db, parts_of(st))
    cache[req] = node
    return node


# ---------------------------------------------------------------- 三个入口

def explain(st, sql_text: str, fmt: str = "text") -> List[Dict[str, Any]]:
    """EXPLAIN (ANALYZE false, FORMAT …) <sql>:采集账号在所连的库上、此刻规划。"""
    text = (sql_text or "").strip().rstrip(";").strip()
    if not text:
        raise PlanError("syntax error at end of input")
    ph = placeholders(text)
    if ph:
        raise PlanError("there is no parameter %s" % ph[0])
    sql = match_world(st, text, st.db)
    if sql is None:                       # 对不上世界 SQL 的自由文本:引用了目录里没有的列按真库报错
        sqlplan_colcheck.ensure_columns(st, text, st.db)
    binds = tuple(sorted(bind_values(sql.text, text).items())) if sql is not None else ()
    loose = sqlplan_loose.find(st, text, st.db) if sql is None else None
    if loose is not None:
        sql, binds = st.sql_by_id(loose[0]), tuple(sorted(loose[1].items()))
    req = Request(text=text, sql_id=sql.id if sql is not None else 0, t=st.t, user=st.model.identity.grmp_user,
                  db=st.db, binds=binds, loose=loose is not None, mode=sqlplan_mode.explain_mode(st, sql))
    root = R.plain(plan_tree(st, req))
    if fmt == "json":
        return [{"QUERY PLAN": R.json_doc(root)}]
    if fmt == "yaml":
        return [{"QUERY PLAN": R.yaml_text(root)}]
    return [{"QUERY PLAN": line} for line in R.text_lines(root)]


def history_request(st, rec) -> Optional[Request]:
    sql = st.sql_by_id(rec.sql_id) if rec.sql_id else None
    text = sql.text if sql is not None else (rec.text or "")
    kind = sql.kind if sql is not None else (text.strip().split(None, 1) or [""])[0].lower()
    if kind not in PLANNABLE or not text:
        return None
    return exec_request(st, sql, text, rec.start, rec.user or "", rec.db or st.db, masked=True)


def exec_request(st, sql, text: str, t: float, user: str, db: str, masked: bool = False) -> Request:
    """一次执行(执行历史、运行态、索引用量)的规划请求:绑定参数按执行时取值估(custom);
    扩展 generic_plan 打开且这条 SQL 写了 plan_cache: generic 时按通用计划估(sqlplan_mode)。"""
    mode = sqlplan_mode.exec_mode(st, sql)
    return Request(text=text, sql_id=sql.id if sql is not None else 0, t=t, user=user, db=db, masked=masked,
                   custom=not mode, mode=mode)


def history_annotated(st, rec) -> Optional[R.ANode]:
    """一条执行历史记录的计划树,配上这次执行的实际数据;没有计划的语句给 None。一次调用内缓存。"""
    cache = st.__dict__.setdefault("_sqlplan_hist", {})
    key = (rec.sql_id, rec.pid, rec.start, rec.finish)
    if key in cache:
        return cache[key]
    req = history_request(st, rec)
    out = None
    if req is not None:
        try:
            node = plan_tree(st, req)
            if replay_ext.on(st, "hash_actual_from_child"):      # 扩展(默认关闭):Hash 的 actual rows 跟子节点
                node = inherit_hash_actual(node)
            out = annotate(node, rec.duration_ms, rec.rows, rec.sql_id, rec.pid, round(rec.start, 3))
        except PlanError:
            out = None
    cache[key] = out
    return out


def history_query_plan(st, rec) -> str:
    """statement_history.query_plan:首行 "Datanode Name: 节点名",常量打码,带这次执行的 actual,结尾两个换行。
    工具语句、CALL、认不出表的语句给空串(脚本里 length(query_plan) > 0 会把它们滤掉)。"""
    root = history_annotated(st, rec)
    if root is None:
        return ""
    return "Datanode Name: %s\n%s\n\n" % (st.inst.node_name, "\n".join(R.text_lines(root)))


def runtime_plan(st, view) -> Optional[str]:
    """运行态计划(gs_get_explain):活跃且已进入执行的语句给它开始时规划出的计划(估算,不带 actual);
    空闲、事务内空闲、还在等表锁(尚未规划)或工具语句给 None(待核实)。"""
    waiting_rel = view is not None and view.lock_wait is not None and view.lock_wait.locktype == "relation"
    if view is None or view.state != "active" or not view.sql_id or waiting_rel:
        return None
    sql = st.sql_by_id(view.sql_id)
    if sql is None or sql.kind not in PLANNABLE:
        return None
    req = exec_request(st, sql, sql.text, view.query_start if view.query_start is not None else st.t, view.user, view.db)
    try:
        return "\n".join(R.text_lines(R.plain(plan_tree(st, req))))
    except PlanError:
        return None
