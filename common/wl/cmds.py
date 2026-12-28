"""whitelist.py 各子命令的处理(技能入口只管命令行与退出码)。每个处理函数返回 (JSON 输出, Markdown, 退出码)。

异常约定:Usage → 退出码 2(没有发出请求);Refused / BudgetExceeded → 3;GrmpError → 1(入口统一接)。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import access, config, session
from ..grmp import routing
from . import budget, catalog as cat, clock, match, proposals, render, runcache, runflow, sqlparse, symptoms, syscols
from .doctor import summarize_catalog
from .localsql import LocalSqlError
from .params import ParamProblem, parse_pairs, validate
from .propose import ProposalInput, ProposalRejected, submit
from .propose_check import parse_json_input, parse_param
from .settings import WlSettings

logger = logging.getLogger(__name__)

Result = Tuple[Dict[str, Any], str, int]
NEED_MAX = 500
DIRECT_REFUSAL = "直连环境不经 GRMP 白名单，不需要白名单取数：请直接用诊断技能取数"


class Usage(Exception):
    def __init__(self, message: str, problems: Sequence[str] = ()):
        super().__init__(message)
        self.message, self.problems = message, tuple(problems)


class Refused(Exception):
    def __init__(self, message: str, problems: Sequence[str] = (), extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message, self.problems, self.extra = message, tuple(problems), extra


def _handle() -> str:
    return session.selected() or os.environ.get(session.ENV_HANDLE, "") or ""


def _context(need_grmp: bool):
    """(连接, GrmpClient 或 None)。未登录 / 连接配置不对抛 ConfigError / AccessError(入口按 2 处理)。"""
    conn = config.resolve(None)
    runner = access.runner_for(conn)
    client = getattr(runner, "client", None) if getattr(runner, "whitelist_only", False) else None
    if need_grmp and (client is None or not hasattr(client, "invoke_id")):
        raise Refused(DIRECT_REFUSAL)
    return conn, client


def _text_arg(value: Optional[str], from_stdin: bool, what: str) -> str:
    if from_stdin:
        text = sys.stdin.read()
        if not text.strip():
            raise Usage("%s为空（标准输入没有内容）" % what)
        return text
    return value or ""


def _catalog(client: Any, settings: WlSettings, refresh: bool = False) -> cat.Catalog:
    return cat.load(client, settings, refresh=refresh)


def _entry(client: Any, settings: WlSettings, entry_id: str) -> Tuple[cat.Catalog, cat.WlEntry]:
    """按编号找条目;当前清单里没有时重拉一次再找(清单可能过期)。"""
    key = (entry_id or "").strip()
    if not key:
        raise Usage("缺少 --id")
    catalog = _catalog(client, settings)
    entry = catalog.find(key)
    if entry is None:
        catalog = _catalog(client, settings, refresh=True)
        entry = catalog.find(key)
    if entry is None:
        raise Refused("条目 #%s 不在本实例的白名单清单里（已重拉清单）；请先 search 找候选" % key)
    return catalog, entry


# ---------------------------------------------------------------- search / show

def cmd_search(args: Any, settings: WlSettings) -> Result:
    need = (args.need or "").strip()
    if not need or len(need) > NEED_MAX:
        raise Usage("--need 要写一句话说明要什么（1–%d 字）" % NEED_MAX)
    draft_sql = _text_arg(args.sql, args.sql_stdin, "SQL 草稿")
    conn, client = _context(True)
    _inspect_grant(args, settings, conn)
    b = budget.load(_handle(), args.ledger, settings.budget, instance_key=_instance_key(conn))
    budget.check(b, "search")
    b = budget.reserve(b, "search")  # 在获取清单前占用，避免并行请求超过预算
    catalog = _catalog(client, settings, refresh=args.refresh)
    res = match.search_full(catalog.entries, need, draft_sql, args.top)
    draft, cands, has_draft = res.draft, res.candidates, bool(draft_sql.strip())
    related = match.related_readers(catalog.entries, res.related, need) if res.by_symptom else ()
    uncovered = (match.uncovered_related(catalog.entries, res.related) if res.by_symptom
                 else match.uncovered_sources(catalog.entries, draft))
    gaps = match.proposal_views(related)
    gap_view = next((v for v in res.related if v.view in gaps), None)
    by_view = symptoms.draft_sql(gap_view) if gap_view is not None else ""
    template_sql = draft_sql if has_draft else by_view        # 没给草稿时按第一个没有条目能读的主视图拟一条
    wanted = match.wants_proposal(cands, uncovered, has_draft, need, related)
    gap = match.proposal_gap(match.blocked_cover(cands))
    out = {"need": need, "draft": draft.to_summary() if draft else {"sources": [], "columns": [], "filters": []},
           "candidates": [c.to_dict() for c in cands], "catalog": catalog.meta(), "budget": b.left(),
           "uncovered_sources": uncovered, "column_notes": list(res.notes),
           "related_views": [{**v.to_dict(), "entries": match.readers(catalog.entries, v.view)} for v in res.related],
           "next": match.proposed_note(cands) + match.next_step(cands, uncovered, has_draft, need, related),
           "propose_template": propose_template(template_sql, gap) if wanted else "",
           "propose_notes": template_notes(template_sql, gap) if wanted else []}
    action = match.search_action(cands, need, wanted, settings, b.left())
    if action:
        out["action"] = action
    # 仅在现有可执行条目无法同时提供外键与索引读数时建议联合查询，不代替用户提交。
    from . import fk_probe
    if ("外键" in need and out["budget"].get("propose_left")
            and not any(fk_probe.can_compare(e) for e in catalog.entries)
            and not any(c.entry.runnable and c.entry.from_proposal and c.covered for c in cands)):
        body = fk_probe.draft(need, settings)
        if body:
            out["action"] = ("先核对本次目标是否为被引用的父表。表大小和索引数量不能说明外键列的顺序。"
                             "缺少联合读数且获准时，使用本次会话和台账执行一次 propose --json-stdin，"
                             "输入以下通过本地结构检查的申请。尚未取数，不能断言缺索引。\n" + body)
            out["propose_template"] = ""
    if any(clock.has_time_params(c.entry.user_params) for c in cands):
        out = {**out, "db_now": clock.db_now_info(conn)}
    if args.ledger and match.blocked_cover(cands) is not None:
        out = _attach_blocked(args.ledger, out)
    unreadable = unreadable_views(out, res.by_symptom)
    unreadable += [] if res.by_symptom else [v for v in match.unreadable_column_views(catalog.entries, draft)
                                             if v not in unreadable]       # 视图能读、要的列取不到
    if args.ledger and unreadable:
        out = _attach_unreadable(args.ledger, out, unreadable)
    if args.ledger:
        _attach_found(args.ledger, out["candidates"], need)
    return out, render.search(out), 0


def unreadable_views(out: Dict[str, Any], by_symptom: bool) -> List[str]:
    """这次检索确认没有可执行条目能读的视图:列出的相关系统视图里没有条目的;带草稿时再加草稿里没有条目读的数据来源。"""
    related = [str(v["view"]) for v in out.get("related_views") or () if not v.get("entries")]
    return list(dict.fromkeys(related + ([] if by_symptom else [str(s) for s in out.get("uncovered_sources") or ()])))


def _attach_unreadable(ledger: str, out: Dict[str, Any], views: Sequence[str]) -> Dict[str, Any]:
    """读不到的视图记进本轮台账(render 据此核对「还差什么」里点名、却没申请的数据)。
    这是内部记录:记不上只少一次 render 时的提醒,检索结果与退出码不变;原因写日志,不占 ledger_error
    (那一项向模型说明的是不予执行条目的记账)。"""
    try:
        from . import missing_hold
        missing_hold.attach_unreadable(ledger, views)
    except Exception as exc:  # noqa: BLE001 —— 台账读写或模块问题都照样返回检索结果
        logger.warning("读不到的视图没记进台账 %s: %s: %s", ledger, type(exc).__name__, exc)
    return out


def _attach_found(ledger: str, candidates: Sequence[Any], need: str) -> None:
    """命中的可执行条目记进本轮台账(render 据此核对「还差什么」里点到、能查未查的数据,v1.7.7 P2)。
    内部记录:记不上只少一次补查提醒,检索结果与退出码不变,原因写日志。"""
    try:
        from ..evidence import probe_first
        probe_first.attach_found(ledger, candidates, need)
    except Exception as exc:  # noqa: BLE001 —— 台账读写或模块问题都照样返回检索结果
        logger.warning("检索命中没记进台账 %s: %s: %s", ledger, type(exc).__name__, exc)


def _attach_blocked(ledger: str, out: Dict[str, Any]) -> Dict[str, Any]:
    """覆盖所需数据、但不予执行的候选记进本轮台账(写作素材据此带出「有这条条目、为什么不执行」)。
    台账写不上不影响检索结果与退出码,原因写进输出(ledger_error)。"""
    try:
        from ..evidence import wl_proposals
        wl_proposals.attach_blocked(ledger, out["candidates"])
    except Exception as exc:  # noqa: BLE001 —— 台账读写或模块问题都照样返回检索结果
        return {**out, "ledger_error": "%s: %s" % (type(exc).__name__, exc)}
    return out


def _instance_key(conn: Any) -> str:
    """这个会话的实例键(与证据台账目录同一规则);算不出返回空串(预算退回 30 分钟窗口)。"""
    try:
        from ..env_profile import instance_key_for
        return instance_key_for(conn)
    except Exception:  # noqa: BLE001 —— 连接对象不完整(测试替身等):不按台账计
        return ""


NO_DRAFT_SQL = "<只读 SQL：写明列名与过滤条件；不聚合时限行>"
GAP_HINT = "现在缺什么、要分清哪几种可能、为什么缺它就下不了结论（没取到的写「本次未核对」，不写成「无」）"
IMPACT_HINT = "对结论的影响（能确认或排除什么；拿到后还有什么不能确定）"
GAP_KEPT_NOTE = "「现在缺什么」开头已写好白名单里不予执行的现成条目（编号、名称、原因）：保留这一句，接着写现在缺什么"
UNCHECKED_NOTE = ("列名未核对：数据来源 %s 不在系统视图列字典里，草稿里的列名没有核对过；"
                  "提交前按产品文档或 show 看到的条目输出列核对列名")


def propose_template(draft_sql: str, gap: str = "") -> str:
    """把草稿填进 propose 的 JSON 输入块(四项说明留给模型写;常量该换成 {{参数}} 的自己改;remedy 预填空串,可选)。
    草稿没聚合又没限行时补上 LIMIT {{limit}} 与 limit 参数(申请检查要求输出有界)。没给草稿时 SQL 留给模型写。
    gap:检索里有不予执行的现成条目时预填在「现在缺什么」开头的一句(match.proposal_gap)。"""
    sql = draft_sql.strip().rstrip(";").strip() or NO_DRAFT_SQL
    parsed = sqlparse.parse(sql)
    params: List[str] = []
    if parsed.ok and not parsed.limited and not parsed.aggregated:
        sql, params = sql + " LIMIT {{limit}}", ["limit:Integer:返回行数上限:200"]
    body = json.dumps({"sql": sql, "purpose": "这条 SQL 能拿到什么（写列名）",
                       "gap": gap + GAP_HINT, "decides": "拿到后怎么判断（引用输出列名与取值）",
                       "impact": IMPACT_HINT, "params": params, "remedy": ""}, ensure_ascii=False)
    return ("python3 $GSDB_SKILLS_DIR/gaussdb-whitelist/scripts/whitelist.py propose --session <句柄> "
            "--ledger <本轮台账> --json-stdin <<'JSON'\n%s\nJSON" % body)


def template_notes(draft_sql: str, gap: str = "") -> List[str]:
    """申请写法前面的提示:gap 已预填时说明保留它;草稿的数据来源不在列字典里时标明「列名未核对」。"""
    notes = [GAP_KEPT_NOTE] if gap else []
    parsed = sqlparse.parse(draft_sql) if draft_sql.strip() else None
    if parsed is None or not parsed.ok or not parsed.sources:
        return notes
    dic = syscols.load()
    unknown = [s for s in parsed.sources if dic.columns_of(s) is None]
    return notes + ([UNCHECKED_NOTE % "、".join(unknown)] if unknown else [])


def _inspect_grant(args: Any, settings: WlSettings, conn: Any, *, record: bool = False) -> None:
    if not settings.inspect:
        return
    from . import inspect_scope
    try:
        args.ledger = inspect_scope.active(args.ledger, _handle(), _instance_key(conn))
    except ValueError as exc:
        raise Refused(str(exc)) from exc
    if record and os.environ.get(inspect_scope.RECORD_ENV) != args.ledger:
        raise Refused("请通过 inspect.py record 执行白名单取数，结果才能入账")


def cmd_show(args: Any, settings: WlSettings) -> Result:
    conn, client = _context(True)
    if settings.inspect:
        _inspect_grant(args, settings, conn)
        budget.reserve(budget.load(_handle(), args.ledger, settings.budget), "search")
    _catalog_, e = _entry(client, settings, args.id)
    cand = match.judge_entry(e, e.name, None, "")
    verdict = cand.verdict if cand.verdict in (match.USE_SKILL, match.NOT_RUNNABLE) else ""
    how = cand.how if verdict else "run --id %s%s（输出列见上；需要筛选、汇总时加 --local-sql）" % (
        e.id, "".join(" --param %s=<%s>" % (p.name, p.type) for p in e.user_params if p.required))
    out = {"entry": {"id": e.id, "name": e.name, "type": e.type, "origin": e.origin, "owner_skill": e.owner_skill},
           "runnable": e.runnable, "reason": e.reason, "readonly": e.verdict, "description": e.description,
           "summary": e.summary(), "param_filters": {k: list(v) for k, v in e.parsed.param_filters},
           "ordered": e.parsed.ordered, "parsed": e.parsed.ok, "how": how}
    if clock.has_time_params(e.user_params):
        out = {**out, "db_now": clock.db_now_info(conn)}
    return out, render.show(out), 0


# ---------------------------------------------------------------- run

def _plan(args: Any, settings: WlSettings, conn: Any, entry: cat.WlEntry) -> runflow.RunPlan:
    try:
        given = parse_pairs(args.param)
        values = validate(entry.params, given, target_db=getattr(conn, "route_db", "") or "",
                          adhoc=entry.origin == cat.ADHOC)
    except ParamProblem as exc:
        raise Usage("参数不合法，没有发出请求", exc.problems)
    local_sql = _text_arg(args.local_sql, args.local_sql_stdin, "本地 SQL").strip()
    cap = settings.max_rows
    max_rows = cap if args.max_rows is None else args.max_rows
    if not 1 <= max_rows <= cap:
        raise Usage("--max-rows 应在 1–%d 之间（上限由部署配置 GSDB_WL_MAX_ROWS 定）" % cap)
    plan = runflow.RunPlan(entry=entry, values=values, local_sql=local_sql, max_rows=max_rows, session=_handle(),
                           now_text=clock.now(conn)[0])
    try:
        runflow.precheck_local_sql(entry, local_sql)
    except LocalSqlError as exc:
        raise Usage("本地 SQL 有问题，没有发出请求：%s" % exc)
    return plan


def cmd_run(args: Any, settings: WlSettings) -> Result:
    conn, client = _context(True)
    _inspect_grant(args, settings, conn, record=True)
    _c, entry = _entry(client, settings, args.id)
    if not entry.runnable:
        raise Refused("条目 #%s（%s）不予执行：%s" % (entry.id, entry.name, entry.reason))
    plan = _plan(args, settings, conn, entry)
    rows, fetched_at, notes = _fetch(args, settings, client, plan, conn)
    try:
        out = runflow.shape(plan, rows, fetched_at, notes)
    except LocalSqlError as exc:
        raise Usage("取数成功，但本地 SQL 执行不了：%s" % exc)
    info = clock.db_now_info(conn)
    out = {**out, "clock_basis": info["basis"]}
    if clock.has_time_params(entry.user_params):
        out = {**out, "db_now": info}
    return out, render.run(out), 0


def _fetch(args: Any, settings: WlSettings, client: Any, plan: runflow.RunPlan, conn: Any = None):
    """(行, 取数时刻, 说明)。同一条目同样参数 10 分钟内取过就复用(不发请求、不占执行次数),否则占一次执行再取。"""
    entry, who = plan.entry, _handle()
    cached = None if args.fresh or settings.inspect else runcache.load(who, entry.id, entry.name, plan.values)
    if cached is not None:
        rows, at = cached
        return rows, at, ["复用 %s 取回的结果（同一条目、同样参数，%d 分钟内取过），没有再发请求、不占执行次数；"
                          "要重新取加 --fresh" % (at, runcache.REUSE_SECONDS // 60)]
    _inspect_grant(args, settings, conn, record=True)
    allowance = budget.load(who, args.ledger, settings.budget, instance_key=_instance_key(conn))
    if settings.inspect:
        from ..inspect import readings, workdir
        work = workdir.work_dir(workdir.work_root(), os.environ[workdir.ENV_SESSION_ID].strip())
        try:
            with readings.request(work, entry.id, plan.values) as receipt:
                _inspect_grant(args, settings, conn, record=True)
                budget.reserve(allowance, "run")
                rows = client.invoke_id(entry.id, plan.values)
                receipt["rows"] = len(rows)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
    else:
        budget.reserve(allowance, "run")
        rows = client.invoke_id(entry.id, plan.values)
    at = clock.now(conn)[0]                                 # 取数时刻按库钟点(与其他技能的「数据库时间」一致)
    if not settings.inspect:
        runcache.save(who, entry.id, entry.name, plan.values, list(rows), at)
    return rows, at, []


# ---------------------------------------------------------------- propose / proposals / doctor

_TEXT_FIELDS = ("purpose", "gap", "decides", "impact", "remedy")


def _fields_from_args(args: Any) -> Dict[str, Any]:
    params, problems = [], []
    for text in args.param:
        p, problem = parse_param(text)
        if problem:
            problems.append(problem)
        else:
            params.append(p)
    if problems:
        raise Usage("--param 写法不对", problems)
    sql = _text_arg(args.sql, args.sql_stdin, "申请的 SQL")
    return {"sql": sql, "params": tuple(params), "exec_db": args.exec_db or "",
            **{k: getattr(args, k) for k in _TEXT_FIELDS}}


def _fields_from_json(args: Any) -> Dict[str, Any]:
    mixed = [k for k in _TEXT_FIELDS if getattr(args, k)] + (["param"] if args.param else []) + (
        ["exec-db"] if args.exec_db else [])
    if mixed:
        raise Usage("用 --json-stdin 时申请内容都写在 JSON 里，命令行不要再给 %s" % "、".join("--" + m for m in mixed))
    fields, problems = parse_json_input(_text_arg(None, True, "申请的 JSON"))
    if problems:
        raise Usage("申请的 JSON 写法不对", problems)
    return fields


def _proposal_input(args: Any, conn: Any) -> ProposalInput:
    fields = _fields_from_json(args) if args.json_stdin else _fields_from_args(args)
    if not str(fields.get("sql") or "").strip():
        raise Usage("缺少申请的 SQL（--sql、--sql-stdin，或 --json-stdin 里的 sql）")
    instance = getattr(conn, "data_ip", "") or "%s:%s" % (getattr(conn, "host", ""), getattr(conn, "port", ""))
    return ProposalInput(sql=fields["sql"], purpose=fields.get("purpose") or "", gap=fields.get("gap") or "",
                         decides=fields.get("decides") or "", impact=fields.get("impact") or "",
                         params=tuple(fields.get("params") or ()), exec_db=fields.get("exec_db") or "",
                         ledger=args.ledger, instance=instance, session=_handle(),
                         question=os.environ.get("GSDB_ENV_QUESTION", ""), clock_text=clock.now(conn)[0],
                         columns_checked=bool(fields.get("columns_checked") or getattr(args, "columns_checked", False)),
                         remedy=fields.get("remedy") or "")


def _attach(ledger: str, out: Dict[str, Any]) -> Optional[str]:
    """申请编号记进证据台账的待补证据节;失败如实返回原因(不吞)。"""
    try:
        from ..evidence import wl_proposals
        wl_proposals.attach(ledger, out)
    except Exception as exc:  # noqa: BLE001 —— 台账接口缺失或写入失败都要报给调用方
        return "%s: %s" % (type(exc).__name__, exc)
    return None


def cmd_propose(args: Any, settings: WlSettings) -> Result:
    conn, client = _context(False)
    _inspect_grant(args, settings, conn)
    inp = _proposal_input(args, conn)
    b = budget.load(_handle(), args.ledger, settings.budget, instance_key=_instance_key(conn))
    budget.check(b, "propose")
    catalog = _catalog(client, settings) if client is not None else None
    try:
        out = submit(inp, settings, catalog, client, target_db=getattr(conn, "route_db", "") or "",
                     runs_left=b.remaining("run"))
    except ProposalRejected as exc:
        extra = {"status": "redirect", "redirect": exc.redirect} if exc.redirect else None
        raise Refused(exc.error, exc.problems, extra)
    if out["status"] == "new":
        budget.take(b, "propose")
    code = 0
    if args.ledger:
        problem = _attach(args.ledger, out)
        if problem:
            out, code = {**out, "ledger_error": problem}, 1
    return out, render.propose(out), code


def cmd_proposals(args: Any, settings: WlSettings) -> Result:
    ids = [i for i in (args.ids or "").split(",") if i.strip()]
    records = proposals.select(ids)
    if args.export == "dml":
        text = proposals.export_dml(records)
        return {"count": len({r.get("fingerprint") for r in records}), "dml": text}, text, 0
    rows: List[Dict[str, Any]] = [{k: r.get(k) for k in ("proposal_id", "created_at", "script_name", "exec_db",
                                                          "precheck", "purpose", "instances", "ledger_file")}
                                  for r in records]
    return {"proposals": rows, "count": len(rows)}, render.proposals(records), 0


def cmd_doctor(args: Any, settings: WlSettings) -> Result:
    _conn, client = _context(True)
    out = summarize_catalog(_catalog(client, settings, refresh=args.refresh))
    return out, render.doctor(out), 0
