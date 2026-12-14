"""L4 SQL / L5 operator collectors (WLM resource tracking).

Live and historical share one code path — only the view slot differs — because
`gs_wlm_session_statistics` and `gs_wlm_session_history` carry the same columns
under different names of the same shape. Column adaptation (probe.columns_expr)
absorbs whatever this version actually has.

When a layer is blind, it degrades *with the capability reason*: an empty
operator table would read as "no operator problems", which is exactly the lie
this skill exists to prevent.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re

import common
from common import access  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_bool, as_float, as_int  # noqa: E402
import probe
from model import (
    DIM_OPERATOR, DIM_SQL, Capability, Catalog, DimResult, Finding, Severity,
    degraded,
)
from thresholds import Thresholds
from util import f, human_mb, i64, trunc

_WLM_DENIED = re.compile(r"permission denied for function|permission denied|insufficient privilege|42501", re.I)


# 中间件执行失败时只回这一句,数据库的原始报错只记在中间件自己的日志里(与 common/grmp/hints.py 同一模式)
_OPAQUE_FAILURE = "agent诊断脚本执行失败"

# 各脚本读的视图:原因说不清时,让 DBA 用执行账号对这个视图试一条最小的查询
WLM_VIEWS = {
    "memanalyze.wlm_sql": "gs_wlm_session_statistics",
    "memanalyze.wlm_sql_hist": "gs_wlm_session_history",
    "memanalyze.wlm_operator": "gs_wlm_operator_statistics",
    "memanalyze.wlm_operator_hist": "gs_wlm_operator_history",
}


def _wlm_why(exc, script: str = "memanalyze.wlm_sql") -> str:
    """WLM 资源跟踪取不到的原因。函数权限不足(2026-11-20 现场:Permission denied for function
    pg_stat_get_wlm_realtime_session_info)单独说清:不是内核没有这一层,是执行账号没授权 —— DBA 授权后就能看。

    中间件只回「agent诊断脚本执行失败」(HTTP 400,不带数据库原文)时认不出是不是权限:通用提示列的三种原因里
    「没切到业务库」对系统视图不成立,而现场实际碰到的正是权限(11-20 直连原文是 permission denied,
    11-25 经中间件就只剩这一句)。所以这里把权限放在第一位,并给 DBA 一条能当场验证的最小查询。"""
    from util import HINT_MARK, summarize_err
    raw = summarize_err(exc)
    text = str(exc)
    if _WLM_DENIED.search(text):
        return ("执行账号没有 WLM 资源跟踪函数的执行权限(%s);需 DBA 授权(一般为监控管理员或系统管理员)后才能看这一层"
                % raw.rstrip("。."))
    if _OPAQUE_FAILURE in text:
        view = WLM_VIEWS.get(script, "gs_wlm_session_statistics")
        first = raw.partition(HINT_MARK)[0].rstrip("。.")
        return ("中间件只回了「执行失败」,没有带数据库的原始报错(%s)。这一层最常见的原因是执行账号没有 WLM 资源跟踪函数的"
                "执行权限(已有现场就是这种情况):请 DBA 用中间件的执行账号执行 SELECT count(*) FROM %s —— "
                "报 permission denied 就是权限问题,授权(一般为监控管理员或系统管理员)后就能看这一层;"
                "能正常返回则把出错时间交给中间件团队查日志" % (first, view))
    return raw

_SQL_COLS = ("queryid", "query", "start_time", "duration", "estimate_memory",
             "max_peak_memory", "max_spill_size", "warning")

_OP_COLS = ("queryid", "plan_node_id", "plan_node_name", "duration",
            "estimated_rows", "tuple_processed", "max_peak_memory",
            "max_spill_size", "memory_skew_percent", "warning")

# A resolvable-but-empty WLM view is the trap this skill exists to avoid: the
# capability line says ✓, the table renders blank, and it reads as "no operator
# problems". So an empty layer spells out every prerequisite with *this instance's*
# value: a list of "possible causes" alone (the previous wording) left the reader
# unable to tell "a parameter is off" from "the kernel never fills these views" —
# fault drill 2026-10-24: S2/S6 spilled several GB and memanalyze never said why L4/L5
# were blank. On openGauss 5.0.3 (openGauss-lite 5.0.3, single node) every prerequisite is on and a
# 9-second spilling sort still leaves gs_wlm_session_statistics / operator_statistics /
# *_info at 0 rows: the kernel does not populate them.
_ON = frozenset({"on", "true", "1", "yes"})
_UNREAD = "?（没读到）"


def _prerequisites(gucs: dict, operator: bool, historical: bool) -> tuple:
    """(逐项「参数=本实例当前值」, 没满足的那几项)。没读到的标「?」,不当成 off —— 那是另一种不知道。

    没满足的写成事实(「这一层要 X 才有数据」),不写「需设为 X [需人工执行]」:2026-12-01 v1.5.5 现场反馈,
    模型把这类原因转成「改参数」的首要建议,而生产参数固定;参数是否调整按 common/guc_policy 口径交 DBA 按配置基线评估。"""
    items, unmet = [], []

    def need(name: str, ok, want: str) -> None:
        raw = str(gucs.get(name, "")).strip()
        items.append(f"{name}={raw or _UNREAD}")
        if raw and not ok(raw.lower()):
            unmet.append(f"{name}={raw}（这一层要 {want} 才有数据）")

    need("enable_resource_track", lambda v: v in _ON, "on")
    need("use_workload_manager", lambda v: v in _ON, "on")
    if operator:
        need("resource_track_level", lambda v: v == "operator", "operator")
    else:
        need("resource_track_level", lambda v: v in ("query", "operator"), "query 或 operator")
    if historical:
        need("enable_resource_record", lambda v: v in _ON, "on")
    items.append(f"resource_track_cost={gucs.get('resource_track_cost') or _UNREAD}（作业代价超过它才记）")
    if historical:
        items.append(f"resource_track_duration={gucs.get('resource_track_duration') or _UNREAD}"
                     "（秒；历史表只记跑够这么久的作业）")
    return items, unmet


def _empty_note(cap: Capability, operator: bool, historical: bool) -> str:
    what = "算子" if operator else "作业"
    items, unmet = _prerequisites(dict(cap.gucs), operator, historical)
    out = f"视图存在，但查不到{what}记录。这一层有数据的前置参数（本实例当前值）：{'、'.join(items)}。"
    if unmet:
        out += f"没满足的前置参数：{'；'.join(unmet)}。参数是否调整属于配置基线，请 DBA 按配置基线评估，不作为这次的处置。"
    else:
        if historical:
            when = "历史表里没有跑够 resource_track_duration 的作业"
        else:
            when = "采样那一刻没有代价超过 resource_track_cost 的作业在跑（实时视图只显示正在运行的，冲高已结束时改用 history 子命令）"
        out += ("前置参数都已满足，视图仍是空的。两种可能：(1) %s；(2) 内核不填这几张视图 —— "
                "openGauss-lite 单机实测如此（openGauss 5.0.3 2026-10-24：S2/S6 落盘几 GB 期间、以及单独跑一条 9 秒的落盘排序时，"
                "gs_wlm_session_statistics / gs_wlm_operator_statistics / gs_wlm_session_info 都是 0 行）。"
                "分不清时按「这一层看不到」处理：落盘改看 gaussdb-wdr 的 WDR_TEMP_SPILL 与 Top SQL 的溢出列。" % when)
    return out + f"不能据此认为「{'算子层没有问题' if operator else '没有大内存 SQL'}」。"


# 列对应照注册脚本的 SELECT 列表(memanalyze.wlm_sql / _hist:… estimate_memory, NULL AS used_memory,
# max_peak_memory, average_peak_memory, spill_info;算子:… NULL AS estimate_memory, NULL AS memory_used,
# max_peak_memory, average_peak_memory, NULL AS spill_size, warning)。原来的取法把 used_memory(恒 NULL)当峰值、
# max_peak_memory 当下盘量、spill_info 当 GaussDB 告警、算子的 average_peak_memory 当下盘量 —— history 模式
# 一能用(2026-10-24 修好 enable_resource_record 的读取之后),openGauss 5.0.3 上 20 条 SQL 各报一条「GaussDB 自带告警:None」,
# 「下盘」一列其实是峰值内存。下盘量只有脚本取了 max_spill_size 才判;现行白名单只有 spill_info(是否下盘)。
_SPILL_FLAG = {"none": "否", "all": "是（All）", "partial": "部分（Partial）"}
_NO_SPILL_SIZE_NOTE = ("「下盘」一列只有是否下盘（spill_info）：注册脚本没取下盘量（max_spill_size），"
                       "所以不按下盘量判 MEM_SQL_SPILL；要看落盘量用 gaussdb-wdr 的 Top SQL 溢出列。")


def _opt(r: dict, key: str):
    """脚本没取这一列(或值为 NULL)返回 None —— 与 0 是两回事:0 是「没有」,None 是「不知道」。"""
    v = r.get(key)
    return None if v is None or str(v).strip() == "" else f(v)


def _spill_flag(raw) -> str:
    v = str(raw or "").strip()
    return _SPILL_FLAG.get(v.lower(), v or "—")


def _warning(r: dict) -> str:
    w = str(r.get("warning") or "").strip()
    return "" if w.lower() in ("none", "null") else w


def _order_by(vi, preferred: str) -> str:
    """ORDER BY only on a column this view really has — otherwise the query
    would fail on the dialects that lack it."""
    return f" ORDER BY {preferred} DESC NULLS LAST" if probe.has_col(vi, preferred) else ""


# --------------------------------------------------------------------------
# L4 — SQL level
# --------------------------------------------------------------------------
HIST_MEM_SCRIPT = "memanalyze.sql_mem_history"
# 这一来源的 query_id 就是 statement_history.unique_query_id,L5 的执行计划推断据此去取计划(oplayer.candidates_from)
HIST_SOURCE = "statement_history，SQL 执行历史的 used_memory"
_HIST_MARGIN = 3              # 多取几倍,留给 syssql 筛掉内核 / 诊断工具 / 平台运维账号的 SQL
_HIST_NOTE = ("WLM 资源跟踪这一层取不到(%s),改从 SQL 执行历史(statement_history.used_memory)取:"
              "口径是近一天已执行完的语句各自用了多少内存,不是此刻正在跑的;没有估算内存与下盘信息。")


def _history_rows(runner, top: int):
    """(筛过的执行历史行, 取不到的原因)。行为空时第二项写清为什么。"""
    from common import syssql
    from util import summarize_err
    try:
        rows = runner.run(HIST_MEM_SCRIPT, {"limit": int(top) * _HIST_MARGIN})
    except access.QueryError as exc:
        return [], "改从 SQL 执行历史取也没取到(%s)" % summarize_err(exc)
    kept = syssql.screen(rows or [], want=int(top), sql_id=lambda r: r.get("queryid"),
                         text=lambda r: r.get("query"), user=lambda r: r.get("user_name") or "",
                         shown_chars=300).kept
    return kept, ("" if kept else "SQL 执行历史里近一天也没有带内存用量的业务 SQL 记录")


def _history_dim(kept, th: Thresholds, why: str) -> DimResult:
    d = DimResult(dimension=DIM_SQL, available=True, source=HIST_SOURCE,
                  headers=["query_id", "开始时间", "耗时(ms)", "内存(执行历史)", "SQL"])
    for r in kept:
        qid, query, used_mb = str(r.get("queryid") or ""), str(r.get("query") or ""), f(r.get("used_memory"))
        d.rows.append([qid, str(r.get("start_time") or "")[:19], str(i64(r.get("duration_ms"))),
                       human_mb(used_mb), trunc(query, 60)])
        if used_mb >= th.session_hog_mb:
            d.findings.append(Finding(
                DIM_SQL, "MEM_SQL_HOG", Severity.WARN, "SQL 内存用量(执行历史)",
                human_mb(used_mb), f">={human_mb(th.session_hog_mb)}",
                f"query_id {qid} 执行时用了 {human_mb(used_mb)}(SQL 执行历史),SQL:{trunc(query, 80)}"))
    d.headline = f"单条 SQL 内存最高:query_id {d.rows[0][0]}({d.rows[0][3]},按 SQL 执行历史)"
    d.note = _HIST_NOTE % why.rstrip("。")
    return d


def _from_history(runner, th: Thresholds, top: int, why: str) -> DimResult:
    """L4 的退路(2026-11-12 本行:生产环境权限与参数固定,能调的只有 SQL)。WLM 那一层取不到时改从 SQL 执行历史
    按单条语句内存用量排;这里也取不到(openGauss 没有 used_memory 列、历史里没有记录)就如实写「这一项无法查询」,
    不影响其余层的结论与报告。"""
    why = (why or "SQL 级资源跟踪不可用").rstrip("。")
    kept, failed = _history_rows(runner, top)
    if kept:
        return _history_dim(kept, th, why)
    return degraded(DIM_SQL, "%s;%s。这一项无法查询,不影响其余结论" % (why, failed))


def collect_sql(runner, cat: Catalog, cap: Capability, th: Thresholds, top: int,
                historical: bool = False) -> DimResult:
    if historical and not cap.history_available:
        return _from_history(runner, th, top, cap.reasons.get("history", "历史数据不可用"))
    if not historical and not cap.sql_available:
        return _from_history(runner, th, top, cap.reasons.get("L4", "SQL 级资源跟踪不可用"))

    vi = cat.get("wlm_session_hist" if historical else "wlm_session")
    if not vi.available:
        return _from_history(runner, th, top, vi.reason)

    try:
        script = "memanalyze.wlm_sql_hist" if historical else "memanalyze.wlm_sql"
        rows = runner.run(script, {"limit": int(top)})
    except access.QueryError as exc:
        return _from_history(runner, th, top, _wlm_why(exc, script))

    d = DimResult(dimension=DIM_SQL, available=True, source=vi.name,
                  headers=["query_id", "耗时(ms)", "估算内存", "峰值内存",
                           "下盘", "warning", "SQL"])

    sized = False
    for r in rows:
        qid = str(r["queryid"] or "")
        query = str(r["query"] or "")
        duration = i64(r["duration"])
        est_mb, peak_mb = f(r["estimate_memory"]), f(r["max_peak_memory"])
        spill_mb = _opt(r, "max_spill_size")
        sized = sized or spill_mb is not None
        warning = _warning(r)

        d.rows.append([qid, str(duration), human_mb(est_mb), human_mb(peak_mb),
                       human_mb(spill_mb) if spill_mb is not None else _spill_flag(r.get("spill_info")),
                       trunc(warning, 30), trunc(query, 60)])

        if peak_mb >= th.session_hog_mb:
            d.findings.append(Finding(
                DIM_SQL, "MEM_SQL_HOG", Severity.WARN, "SQL 峰值内存",
                human_mb(peak_mb), f">={human_mb(th.session_hog_mb)}",
                f"query_id {qid} 峰值 {human_mb(peak_mb)}，SQL：{trunc(query, 80)}"))

        if spill_mb is not None and spill_mb >= th.spill_warn_mb:
            d.findings.append(Finding(
                DIM_SQL, "MEM_SQL_SPILL", Severity.WARN, "SQL 下盘量",
                human_mb(spill_mb), f">={human_mb(th.spill_warn_mb)}",
                f"query_id {qid} 下盘 {human_mb(spill_mb)}：这条 SQL 的排序 / 哈希处理的数据量超出了内存，"
                f"算子被迫落盘。先定位到具体算子、看能不能少处理数据（加过滤、分页、用索引免排序）；"
                f"确有必要时只在这条 SQL 的会话级调大 work_mem"))

        if est_mb > 0 and peak_mb / est_mb >= th.estimate_dev_ratio:
            d.findings.append(Finding(
                DIM_SQL, "MEM_SQL_ESTIMATE_OFF", Severity.WARN, "内存估算偏差",
                f"{peak_mb / est_mb:.1f}×", f">={th.estimate_dev_ratio:.0f}×",
                f"query_id {qid} 估算 {human_mb(est_mb)} 实际 {human_mb(peak_mb)}，"
                f"优化器估算严重偏低——通常是统计信息过期或行数估算错误"))

        if warning.strip():
            d.findings.append(Finding(
                DIM_SQL, "MEM_SQL_WARNING", Severity.NOTICE, "GaussDB 自带告警",
                trunc(warning, 60), "非空",
                f"query_id {qid} 的 warning 字段：{trunc(warning, 120)}"))

    if not d.rows:
        # 视图在却是空的(参数没满足 / 内核不填):同样走执行历史这条退路;也取不到时保持「可用但为空」,如实补一句
        empty = _empty_note(cap, operator=False, historical=historical)
        kept, failed = _history_rows(runner, top)
        if kept:
            return _history_dim(kept, th, "视图可用,但无 SQL 级数据")
        d.headline = "视图可用，但无 SQL 级数据"
        d.note = "%s%s。这一项无法查询,不影响其余结论" % (empty, failed)
    else:
        d.headline = f"峰值内存最高 SQL：query_id {d.rows[0][0]}（{d.rows[0][3]}）"
        if not sized:
            d.note = _NO_SPILL_SIZE_NOTE
    return d


# --------------------------------------------------------------------------
# L5 — operator level
# --------------------------------------------------------------------------
# 2026-12-01 v1.5.5:原来写「算子级没有别的数据来源,要 resource_track_level=operator」—— 现在有别的来源
# (oplayer.py:按会话拆内存上下文、SQL 的排序 / 哈希连接统计 + 执行计划推断),也不再把改参数写成要做的事。
L5_TAIL = "。这一项无法查询,不影响其余结论"


def strip_l5_tail(note: str) -> str:
    text = str(note or "")
    return text[:-len(L5_TAIL)] if text.endswith(L5_TAIL) else text


def _l5_unavailable(reason: str) -> DimResult:
    """WLM 算子级取不到:原因写成事实。由 oplayer 接着换别的来源,都取不到才以这一句收尾。"""
    return degraded(DIM_OPERATOR, (reason or "算子级资源跟踪不可用").rstrip("。") + L5_TAIL)


def collect_operator(runner, cat: Catalog, cap: Capability, th: Thresholds, top: int,
                     historical: bool = False) -> DimResult:
    if historical and not cap.history_available:
        return _l5_unavailable(cap.reasons.get("history", "历史数据不可用"))
    if not cap.operator_available:
        return _l5_unavailable(cap.reasons.get("L5", "算子级资源跟踪不可用"))

    vi = cat.get("wlm_operator_hist" if historical else "wlm_operator")
    if not vi.available:
        return _l5_unavailable(vi.reason)

    try:
        script = "memanalyze.wlm_operator_hist" if historical else "memanalyze.wlm_operator"
        rows = runner.run(script, {"limit": int(top)})
    except access.QueryError as exc:
        return _l5_unavailable(_wlm_why(exc, script))

    d = DimResult(dimension=DIM_OPERATOR, available=True, source=vi.name,
                  headers=["query_id", "node_id", "算子", "耗时(ms)", "估算行",
                           "实际行", "峰值内存", "下盘", "倾斜%"])

    for r in rows:
        qid, node_id, node_name = (str(r["queryid"] or ""),
                                   str(r["plan_node_id"] or ""),
                                   str(r["plan_node_name"] or ""))
        duration = i64(r["duration"])
        # 行数 / 下盘量 / 倾斜:现行白名单脚本都没取(见上方列对应的说明),取到了才判
        est_rows, act_rows = _opt(r, "estimated_rows"), _opt(r, "tuple_processed")
        peak_mb, spill_mb = f(r["max_peak_memory"]), _opt(r, "max_spill_size")
        skew = _opt(r, "memory_skew_percent")
        where = f"query_id {qid} 的算子 #{node_id} {node_name}"

        d.rows.append([qid, node_id, trunc(node_name, 28), str(duration),
                       "—" if est_rows is None else str(i64(est_rows)),
                       "—" if act_rows is None else str(i64(act_rows)), human_mb(peak_mb),
                       "—" if spill_mb is None else human_mb(spill_mb),
                       "—" if skew is None else f"{skew:.0f}"])

        if peak_mb >= th.session_hog_mb:
            d.findings.append(Finding(
                DIM_OPERATOR, "MEM_OP_HOG", Severity.WARN, "算子峰值内存",
                human_mb(peak_mb), f">={human_mb(th.session_hog_mb)}",
                f"{where} 峰值 {human_mb(peak_mb)} —— 内存就消耗在这个算子上"))

        if spill_mb is not None and spill_mb >= th.spill_warn_mb:
            d.findings.append(Finding(
                DIM_OPERATOR, "MEM_OP_SPILL", Severity.WARN, "算子下盘量",
                human_mb(spill_mb), f">={human_mb(th.spill_warn_mb)}",
                f"{where} 下盘 {human_mb(spill_mb)}：该算子处理的数据量超出了内存，先看能不能少处理数据"))

        if est_rows and act_rows is not None and act_rows / est_rows >= th.rows_dev_ratio:
            d.findings.append(Finding(
                DIM_OPERATOR, "MEM_OP_ROWS_OFF", Severity.WARN, "行数估算偏差",
                f"{act_rows / est_rows:.1f}×", f">={th.rows_dev_ratio:.0f}×",
                f"{where} 估算 {i64(est_rows)} 行、实际 {i64(act_rows)} 行，"
                f"低估导致内存分配不足（根因通常是统计信息过期）"))

        if skew is not None and skew >= th.skew_warn_pct:
            d.findings.append(Finding(
                DIM_OPERATOR, "MEM_OP_SKEW", Severity.WARN, "内存倾斜",
                f"{skew:.0f}%", f">={th.skew_warn_pct:.0f}%",
                f"{where} 各 DN 内存分配倾斜 {skew:.0f}%，指向数据分布不均"))

    if not d.rows:
        d.headline = "视图可用，但无算子级数据"
        d.note = _empty_note(cap, operator=True, historical=historical)
    else:
        d.headline = (f"峰值内存最高算子：{d.rows[0][2]}（{d.rows[0][6]}，query_id "
                      f"{d.rows[0][0]}）")
    return d
