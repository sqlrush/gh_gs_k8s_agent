#!/usr/bin/env python3
"""sqltune entry — one-shot SQL tuning pipeline (port of probe/sqltune.go +
cli/sqltune.go).

  1. Fetch normalized SQL by unique_sql_id (or read from --sql-stdin)
  2. Auto-substitute placeholders with synthetic values (override with --bind)
  3. Collect the full evidence bundle (plan + schema + GUCs + findings)
  4. Hard-verify index candidates via hypopg (best-effort; non-fatal)

Usage:
    sqltune.py -c <conn> <unique_sql_id> [--bind V ...] [--analyze]
    sqltune.py -c <conn> --sql-stdin <<'SQL'
    SELECT ...
    SQL
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import dataclass, field, replace
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import coltypes  # noqa: E402
import common  # noqa: E402
from common import access  # noqa: E402
from common import compat, sqlqualify  # noqa: E402
from common import limits  # noqa: E402
from common import proccall  # noqa: E402
from common.grmp import stale  # noqa: E402
from common import cli  # noqa: E402
from common import exec_db  # noqa: E402,F401  —— 对象在别的库时的出口已挪到 planskip;测试仍经本模块打桩
from common import output_split  # noqa: E402
from common import reports  # noqa: E402
from common.grmp.hints import ensure_hint  # noqa: E402
from common.sqlnotfound import SqlNotFound, StatementRunning  # noqa: E402
from common import kernel_funcs as kf  # noqa: E402
from common import runclock  # noqa: E402
from common import search_path as sp  # noqa: E402
from common import schema_infer  # noqa: E402
from common.grmp import statement as stmt_mod  # noqa: E402
from common.grmp.statement import (  # noqa: E402
    ExplainNotAllowed,
    ensure_explainable,
)
import systables  # noqa: E402
from evidence import TABLES_SCRIPT  # noqa: E402  —— 贴文本没带 --schema 时按表名查目录推断 schema
from evidence import (  # noqa: E402
    Evidence,
    collect,
    evidence_report,
    explain_json,
    explain_json_via_script,
)
from hypoindex import MIN_SPEEDUP, IndexCandidate, verify_indexes  # noqa: E402
import placeholder  # noqa: E402
import planrules  # noqa: E402
import genericskew  # noqa: E402
import samplevals  # noqa: E402
import sqlidfind  # noqa: E402
import tunemd  # noqa: E402
from placeholder import SubstituteResult, substitute  # noqa: E402
from sqlfetch import sql_fetch  # noqa: E402
import history_tune  # noqa: E402,F401
import sqltrend  # noqa: E402
import sqltrendmd  # noqa: E402
import sqlinflight  # noqa: E402
import tuneruntime  # noqa: E402
import writeskip  # noqa: E402
import planskip  # noqa: E402

# 代价推演。hypopg 走不通时它是唯一的定量证据来源 —— 见 _derivation_report。
import calibrate  # noqa: E402
from ledger_evidence import report_plan, stats_prerequisite  # noqa: E402
from catalog import stale_limits as _stale_limits  # noqa: E402
import catalog  # noqa: E402
import costconst  # noqa: E402
import derivation  # noqa: E402
import plantree  # noqa: E402
import resolve  # noqa: E402
import whatif  # noqa: E402

# 本 skill 的取数分两条口子（见 evidence.py 模块头）：
#
#   runner   固定查询 —— 版本 / 表 / 索引 / 列统计 / GUC / 按 id 取 SQL 原文。
#            已迁到 scripts/registry/sqltune/，走中间件还是直连由 driver 决定。
#   session  原始会话 —— 两件事白名单模型撑不住：
#              1. EXPLAIN 用户临时给的任意 SQL：每次都不同，注册不进去
#              2. hypopg 虚拟索引验证：建虚拟索引与 EXPLAIN 必须在同一会话里
#
# 第 2 条尤其危险：中间件每次调用独立连接、DirectRunner 每次 run() 也开关连接，
# 硬走 runner 不会报错，只会让第二次调用看到没有虚拟索引的原计划，
# 从而得出「加这个索引没用」的**错误结论**。所以宁可在入口失败。
#
# 不为任意 SQL 注册「EXPLAIN {{user_sql}}」这类直通脚本：那等于给白名单开一个
# 通用入口，任何 SQL 都能从这一条进去。要不要开属于本行的安全策略决策，
# 不是交付方能替本行定的技术选择。同 gaussdb-explain 的处理。
_SESSION_REQUIRED = (
    "sqltune 的两项核心能力都要求一条原始数据库会话：\n"
    "  · EXPLAIN 用户给的任意 SQL —— 白名单按逻辑脚本名放行预注册的 SQL，"
    "而这里的 SQL 每次都不同，无法预注册；\n"
    "  · hypopg 虚拟索引验证 —— 建虚拟索引与 EXPLAIN 必须落在同一会话，"
    "跨调用会**不报错地**得出「加索引没用」的错误结论。\n"
    "**该能力在白名单模型下不可用。**\n"
    "已迁到白名单的部分（按 id 取 SQL 原文、表/索引/列统计/GUC）本身能走中间件，"
    "但缺了执行计划的证据包不足以支撑调优结论，所以整条命令在此停止，不做半份输出。\n"
    "可选做法：为这类诊断保留一条直连通道（driver: psycopg2），"
    "或在现场环境不提供本 skill；只看 SQL 原文/慢 SQL 清单可改用 "
    "gaussdb-sqlfetch / gaussdb-topsql / gaussdb-slowsql / gaussdb-health。"
)


@dataclass(frozen=True)
class TuneResult:
    original_sql: str
    substitution: SubstituteResult
    evidence: Evidence
    sql_id: str = ""
    source: str = ""
    schema: str = ""
    schema_source: str = ""   # statement_history(记录值)/ user_name(推测)/ --schema(用户指定)
    verified_indexes: list = field(default_factory=list)
    index_verify_note: str = ""
    derivation_report: str = ""
    compact_derivation: str = ""
    # 这次做不到的事(common/limits.py 的条目),报告末尾「## 限制说明」原样列出,模型原样转达
    limits: tuple = ()
    # 运行态计划(GaussDB 私有 gs_get_explain):按 sql_id 找到正在执行的会话时才有;
    # 没有时 runtime_note 说明原因(openGauss 为空串——它本来就没有这个函数)。
    runtime_plan: str = ""
    runtime_plan_pid: int = 0
    runtime_note: str = ""
    runtime_query_start: str = ""   # 那个会话当前语句的开始时刻(找会话时一并取回),sqlinflight 算已运行多久用
    # 现状与趋势(回答模板 R4 第 ① 段):按 sql_id 调优时由 sqltrend.collect 取;按 SQL 文本调优时先按文本找 sql_id
    trend: object = None
    # 按 SQL 文本调优时按归一化文本找 sql_id 的结果(sqlidfind.Located);按 id 调优时为 None
    id_lookup: object = None


# 运行态计划在 tuneruntime.py(白名单脚本 explain.kernel_funcs / explain.active_pid / explain.runtime_plan);
# 按原名导回:下面按本模块里的名字调用,单测替换 sqltune._runtime_plan_for 照样生效
from tuneruntime import runtime_plan_for as _runtime_plan_for  # noqa: E402


# hypopg 降级标注的文字在 tunemd.py;按原名导回(tests/test_degrade_contract_units.py 钉着 _NO_HYPOPG_NOTE)
from tunemd import (  # noqa: E402,F401
    HYPOPG_HINT_DIRECT as _HYPOPG_HINT_DIRECT,
    HYPOPG_HINT_WHITELIST as _HYPOPG_HINT_WHITELIST,
    NO_HYPOPG_BODY as _NO_HYPOPG_BODY,
    NO_HYPOPG_NOTE as _NO_HYPOPG_NOTE,
    no_hypopg_note,
)


def _derivation_bundle(runner, db, sql_text: str, ev) -> tuple[str, str]:
    """跑一遍代价推演，返回 (完整正文, 紧凑摘要)。

    **任何一步失败都返回一段说明，不抛异常。** 推演是附加证据，拿不到不该让
    整条调优命令失败。但失败原因必须落到报告里 —— 静默省略这一节，读的人会
    以为「没有推演」而不是「推演没做成」，而这两件事对结论可信度的影响不同。
    """
    header = "\n## 代价推演\n\n"
    try:
        cost = costconst.from_gucs(getattr(ev, "gucs", ()))
    except costconst.MissingConstant as exc:
        msg = header + "未进行：代价常数不全 —— %s\n" % exc
        return msg, msg
    try:
        cat = catalog.from_evidence(ev)
    except catalog.CatalogError as exc:
        msg = header + "未进行：%s\n" % exc
        return msg, msg
    try:
        raw = (explain_json(db, sql_text) if db is not None
               else explain_json_via_script(runner, sql_text,
                                            schema=getattr(ev, "search_path", "") or getattr(ev, "schema", "")))
        root = plantree.parse(raw)
    except Exception as exc:            # 取计划失败的形态太多，统一兜住
        msg = header + "未进行：拿不到 JSON 格式的执行计划 —— %s\n" % exc
        return msg, msg

    try:
        cal = calibrate.calibrate_best_variant(
            root, lambda v: resolve.make_resolver(cat, cost, v, sql_text=sql_text))
        verdicts = cat.freshness_report([t.name for t in ev.tables])
        proposals = _index_proposals(root, cat, cost, cal, verdicts, sql_text)
        full = "\n" + derivation.render_report(cal, cost, verdicts, proposals=proposals)
        compact = "\n" + derivation.render_compact_summary(cal, verdicts, proposals=proposals)
        return full, compact
    except Exception as exc:            # noqa: BLE001 —— 推演是附加证据,任何一步失败都只落到报告
        # openGauss 5.0.3 实测:没 ANALYZE 过的表,计划里一个 Index Scan 就让 catalog.column 抛 CatalogError
        # (pg_stats 里没那一列),原先这里没兜住,整条 sqltune 命令 Traceback。
        msg = header + "未进行：推演中途失败 —— %s\n" % exc
        return msg, msg


def _derivation_report(runner, db, sql_text: str, ev) -> str:
    return _derivation_bundle(runner, db, sql_text, ev)[0]


_DEFAULT_DERIVATION_REPORT = _derivation_report


def _index_proposals(root, cat, cost, cal, verdicts, sql_text: str = "") -> list:
    """算候选索引的假设代价。

    **门没过就一条都不算。** 不是算了再标成不可信 —— 数字一旦印出来就会被读，
    旁边那行免责声明拦不住。这个判断在这里做一次，报告里再做一次，两处都做
    是有意的：将来有人直接调 render_report 传进 proposals，也拦得住。
    """
    ok, _ = derivation.may_emit_advice(cal, verdicts)
    if not ok:
        return []

    resolver = resolve.make_resolver(cat, cost, cal.variant, sql_text=sql_text)
    out = []
    for cand in whatif.propose_from_plan(root, cat, cost, plantree.walk):
        stat = cand["stat"]
        if stat.avg_width <= 0 or stat.correlation is None:
            continue
        try:
            scan = whatif.hypothetical_index_scan(
                cand["table"], stat, cand["selectivity"], cost,
                cat.total_table_pages(), stat.avg_width,
                # propose_from_plan 的选择率来自该节点的 Plan Rows，是实测反推
                selectivity_from_plan=True)
            rec = whatif.recompute_with_override(root, resolver, cand["node"],
                                                 scan)
        except Exception:
            # 假设路径算不出来不该影响已经校准好的基线报告
            continue
        out.append(whatif.Proposal(
            ddl=cand["ddl"], table=cand["table"].name, column=cand["column"],
            baseline_total=root.total_cost, hypothetical_total=rec.root_total,
            scan_estimate=scan, recomputed=rec))
    return out


def _guard_sql(sql_text: str, analyze: bool) -> None:
    """没有会话时，用户 SQL 要走 EXPLAIN 模板 —— 先过注入守卫。

    DML + --analyze 在这条路上**不可用**，必须报错而不是悄悄不 analyze：
    静默降级会让用户以为拿到的是实际执行的计划，实测两者能差 2.3 倍。

    白名单路径(中间件)连不带 ANALYZE 的写语句也拦:现场中间件只受理 SELECT 的执行计划,
    UPDATE / INSERT / DELETE 递过去一律 400(09-08 清单第 2 项第 3 点,要求 skill 层拦截)。
    直连原始会话那条路不经这里,EXPLAIN UPDATE 不执行语句,直连照常出计划。
    """
    ensure_explainable(sql_text, analyze=analyze)
    if not stmt_mod.is_read_only(sql_text):
        raise ExplainNotAllowed(
            "中间件路径只受理只读语句的执行计划,本次是 %s。写语句的计划中间件不受理(递过去就是 400),"
            "本 skill 不再发出。可把它的 WHERE 部分改写成 SELECT 后再调优,或改用直连(driver: psycopg2)。"
            % (stmt_mod.leading_keyword(sql_text).upper() or "非查询语句"))


# 合成值被数据库按类型拒绝后、按报错换值重取计划的轮数上限。每轮换掉同一个坏值的全部位置,
# 一条 SQL 里猜错的值很少超过两种;换过的值再被拒就如实报错,不无限试。
MAX_FALLBACK_ROUNDS = 3


def _collect_tolerant(runner, db, original_sql: str, sub: SubstituteResult, do_analyze: bool,
                      schema: str) -> tuple:
    """取证据包,返回 (证据, 最终的占位符替换结果)。

    **列类型推断不出来不该让整条调优失败**(openGauss 5.0.3 2026-10-24:S3 的 `c.grade + ?` 被猜成 'test',
    EXPLAIN 报 invalid input syntax for integer,rc=1)。数据库拒了一个合成值时,报错里写着它要的类型:
    按 coltypes.fallback_for_error 换成那个类型解析得了的值重取计划,替换表里记成 fallback、报告里说明。
    bind 值不替用户改;换值后仍失败、或报错与合成值无关,就带着点名坏值的说明原样抛。
    """
    first, rounds = sub, 0
    while True:
        try:
            return collect(runner, db, sub.sql, do_analyze, schema=schema), sub
        except Exception as exc:
            fb = (coltypes.fallback_for_error(str(exc), sub.substitutions)
                  if rounds < MAX_FALLBACK_ROUNDS else None)
            if not fb:
                err = _explain_failure(exc, sub, first)
                if err is exc:
                    raise
                raise err from exc
            rounds += 1
            note = coltypes.fallback_note(str(exc), sub.substitutions, fb)
            sub = placeholder.with_values(sub, original_sql, fb, note=note)
            if db is None:
                _guard_sql(sub.sql, do_analyze)     # 换过值的 SQL 照样要过模板守卫


def _explain_failure(exc, sub: SubstituteResult, first: SubstituteResult):
    """类型转换错时点名坏值出自哪个占位符;与占位符无关的报错原样返回。

    换过值之后坏值可能已不在当前替换表里,那就对照首轮的替换表点名(首轮才是猜错的那一处)。
    """
    enriched = coltypes.enrich_type_error(str(exc), sub.substitutions)
    if not enriched and sub is not first:
        enriched = coltypes.enrich_type_error(str(exc), first.substitutions)
    if not enriched:
        return exc
    if sub is not first:
        enriched += "\n(已按报错里的目标类型给合成值换过值重取计划,仍被拒绝。)"
    try:
        return type(exc)(enriched)
    except Exception:  # 异常类构造签名特殊时,宁可保留原报错
        return exc


def _with_root_causes(ev, original_sql: str):
    """证据包里补上根因规则的发现(planrules;v1.7.3 rc5 起含通用计划遇上倾斜列,genericskew);一条都没有就原样返回。"""
    causes = planrules.root_causes(ev, original_sql=original_sql) + genericskew.findings(ev, original_sql)
    return replace(ev, findings=list(causes) + list(ev.findings)) if causes else ev


class ProcCallRouted(Exception):
    """这条 SQL 只是在调用一个存储过程 / 表函数:交给存储过程调优(确定性结论,不是失败)。"""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


def route_report(name: str, sql_id: str = "") -> str:
    return ("# SQL Tune — 这条 SQL 是在调用存储过程 / 表函数,改用存储过程调优\n\n"
            + (f"- SQL_ID: `{sql_id}`\n" if sql_id else "")
            + f"- 调用的对象: `{name}`\n"
            "- 原因: 耗时在这个过程 / 函数里面执行的 SQL 上。SQL 调优看到的只是「一次调用」,看不到里面的语句,"
            "给不出有用的执行计划与优化建议。\n"
            f"- 下一步: 对 `{name}` 做存储过程调优(gaussdb-proctune 的 collect),它会拆开过程体里的 SQL 逐条分析。"
            "需要的话先问用户这次调用通常传什么参数。\n")


def route_json(name: str, sql_id: str = "") -> dict:
    return {"routed_to": "gaussdb-proctune", "procedure": name, "sql_id": sql_id}


def _tune(runner, db, *, original_sql: str, binds: list[str], do_analyze: bool,
          sql_id: str = "", source: str = "", schema: str = "", literal_note: str = "",
          recorded_params=()) -> TuneResult:
    verdict = systables.system_verdict(original_sql)
    if verdict.is_system:
        raise systables.SystemSQLSkipped(verdict.system_objects)
    called = proccall.called_procedure(original_sql)
    if called:
        raise ProcCallRouted(called)
    types = coltypes.infer_types(runner, original_sql, schema=schema)
    hints = (coltypes.sample_hints(runner, original_sql, types, binds, schema=schema, recorded=recorded_params)
             if _gets_plan(db, original_sql) else [])
    sub = substitute(original_sql, binds, types=types, hints=hints)
    if literal_note:        # 原文常量已按正在执行的会话还原(tune_by_id → _literal_text)
        sub = replace(sub, notes=(literal_note,) + tuple(sub.notes))
    coltypes.validate_binds(sub.substitutions, types)
    if db is None:
        # 没有会话时 SQL 要递进 EXPLAIN 模板 —— 无论它从哪来都得过守卫。
        # 按 sql_id 取的 SQL 走的是另一条入口，早先漏了这一道。
        _guard_sql(sub.sql, do_analyze)
    ev, sub = _collect_tolerant(runner, db, original_sql, sub, do_analyze, schema)
    # 根因规则(planrules)排在通用的 seq_scan / sort 警告前面:那几条只说「有全表扫」,不说为什么
    gaps = getattr(runner, "omitted", ())
    if gaps:
        # 没有索引清单不能给建索引建议。计划、统计、参数不齐时只交已采集的实测。
        return TuneResult(original_sql=original_sql, substitution=sub, evidence=ev,
                          sql_id=sql_id, source=source, schema=schema,
                          index_verify_note="证据采集不全，暂停索引建议与代价推演。")
    ev = _with_root_causes(ev, original_sql)

    verified: list[IndexCandidate] = []
    note = ""
    if db is None:
        # 没有原始会话 —— hypopg 的虚拟索引必须与随后的 EXPLAIN 同处一条连接，
        # 跨调用会**不报错地**得出「加这个索引没用」的错误结论。所以不做，
        # 并且把这件事写进报告：本次的索引建议没有验证背书。
        note = no_hypopg_note(runner)
    else:
        try:
            verified = verify_indexes(db, sub.sql, MIN_SPEEDUP)
        except Exception as exc:  # best-effort: degrade gracefully (non-fatal)
            note = ("索引验证不可用（OpenGauss hypopg/gs_index_advise 未启用或不支持）："
                    + str(exc))

    # 推演两条路径都跑：直连路径也要它。hypopg 只回答「加了索引之后代价多少」，
    # 回答不了「当前这个代价是怎么来的」—— 后者才是让人能复核结论的那部分。
    if _derivation_report is _DEFAULT_DERIVATION_REPORT:
        deriv, compact_deriv = _derivation_bundle(runner, db, sub.sql, ev)
    else:
        deriv, compact_deriv = _derivation_report(runner, db, sub.sql, ev), ""
    lims = (["index_measure"] if db is None and getattr(runner, "whitelist_only", False) else []) + _stale_limits(ev)

    return TuneResult(original_sql=original_sql, substitution=sub, evidence=ev,
                      sql_id=sql_id, source=source, schema=schema,
                      verified_indexes=verified, index_verify_note=note,
                      derivation_report=deriv, compact_derivation=compact_deriv,
                      limits=tuple(lims))


def _gets_plan(db, sql_text: str) -> bool:
    """这条 SQL 会不会取估算计划:没有会话时写语句不取(_guard_sql),合成值相关的查询也就不必发。"""
    return db is not None or stmt_mod.is_read_only(sql_text)


def _with_note(exc: Exception, note: str) -> Exception:
    """原异常加一段说明;异常类的构造签名特殊(不是单个消息参数)时原样返回,不让「加说明」掩盖原始错误(本行报告 M5)。"""
    try:
        return type(exc)("%s\n补充:%s" % (exc, note))
    except Exception:  # noqa: BLE001
        return exc


def tune_by_id(runner, db, raw_id: str, binds: list[str], do_analyze: bool,
               schema_override: str = "") -> TuneResult:
    fr = sql_fetch(runner, raw_id)
    # schema 优先级:用户显式给的 > statement_history 记录值 > 按执行账号 user_name 推测
    schema = schema_override or sp.business_path(fr.schema)    # `"$user",public` → 空,resolve_schema 按表名在目录里找
    schema_source = "--schema" if schema_override else getattr(fr, "schema_source", "")
    if fr.truncated:
        raise ValueError(
            f"sql id {raw_id} 的文本被 openGauss 截断（{fr.truncated_reason}）——"
            f"track_activity_query_size 限制了留存长度，数据库里就没有完整 SQL。"
            f"无法对半截 SQL 做调优。请改用 `--sql-stdin` 传入完整 SQL 文本"
            f"（或由运维调大 track_activity_query_size 留存长度、该 SQL 重新执行后才能按 id 取全）。")
    sql_text, recorded = samplevals.recorded_params(fr.sql)    # 开了 track_stmt_parameter 时语句历史带着真实参数
    schema, schema_source = resolve_schema(runner, sql_text, schema, schema_source)   # 推测值让位给目录唯一匹配
    sql_text, literal_note = (coltypes.literal_text(runner, sql_text, fr.sql_id)   # 归一化的常量按正在执行的会话还原
                              if _gets_plan(db, sql_text) else (sql_text, ""))
    try:
        tr = _tune(runner, db, original_sql=sql_text, binds=binds, do_analyze=do_analyze, sql_id=fr.sql_id,
                   source=fr.source, schema=schema, literal_note=literal_note, recorded_params=recorded)
    except ExplainNotAllowed as exc:
        # 写语句(含 INSERT … SELECT):没有会话时不取估算计划(原因同 --sql-stdin 给写语句时的报错),
        # 但现状与趋势不依赖 EXPLAIN,照常给出,退出码 0。只读语句被拦(多语句等)不是这回事,原样抛。
        if stmt_mod.is_read_only(sql_text):
            raise
        raise writeskip.WriteStatementSkipped(
            fr.sql_id, sql_text, stmt_mod.leading_keyword(sql_text).upper() or "非查询语句", str(exc),
            sqltrend.collect(runner, fr.sql_id)) from exc
    except (access.QueryError, common.DBError) as exc:
        # 切了 search_path 仍报表不存在(或中间件不支持两条语句没切成):把 schema 说出来——
        # DBA 要知道该给执行账号设哪个 search_path,这个名字就是答案。直连原始会话报的是 DBError,同样接。
        # schema 可能是 statement_history 记的搜索路径串(`fl, public`):DBA 命令按路径给、不再叠一个 public,
        # 「表名写全」按第一段给(写成 `fl, public.<表>` 没法照抄)。
        # 之后不让整条调优失败:现状与趋势不依赖 EXPLAIN,降级照常给出(planskip,与写语句那条路同一做法)。
        err = exc
        # SQL 里的表名都已带 schema 时 search_path 不是原因,不附(1.6.2:表名全写了 schema 仍教人 ALTER ROLE,是误导)
        if ("does not exist" in str(exc) and schema and "ALTER ROLE" not in str(exc)
                and sqlqualify.unqualified_tables(sql_text, mysql=compat.is_mysql_like(runner))):
            err = _with_note(exc, f"这条 SQL 的执行 schema 是 {schema}({_SCHEMA_SOURCE_LABEL.get(schema_source, schema_source)}),"
                f"执行账号当前的 search_path 里多半没有它。可让 DBA 给执行账号在该库上设置 search_path 包含 {schema}"
                f"(ALTER ROLE <执行账号> IN DATABASE <库> SET search_path = {sp.dba_search_path(schema)}),"
                f"或把 SQL 里的表名写成 {sp.primary_schema(schema)}.<表> 后用 --sql-stdin 重跑。")
        raise planskip.unavailable(runner, fr.sql_id, sql_text, err)
    return replace(tr, schema_source=schema_source if schema else "", trend=_trend_for(runner, tr, fr.sql_id),
                   **tuneruntime.fields(_runtime_plan_for(runner, fr.sql_id), sql_text))


def tune_by_sql(runner, db, sql_text: str, binds: list[str], do_analyze: bool,
                schema: str = "", cmd_suffix: str = "") -> TuneResult:
    schema, source = resolve_schema(runner, sql_text, schema, "--schema" if schema else "")
    tr = _tune(runner, db, original_sql=sql_text, binds=binds, do_analyze=do_analyze, schema=schema)
    return _with_found_id(runner, replace(tr, schema_source=source) if schema else tr, sql_text, cmd_suffix)


def _with_found_id(runner, tr: TuneResult, sql_text: str, cmd_suffix: str) -> TuneResult:
    """按文本调优时按归一化文本找 sql_id(sqlidfind):唯一对上就和按 id 调优一样带上现状、趋势、计划变化与运行态计划;
    对不上时报告里给出取 id 的命令,「暂不可得」那句指向它们。cmd_suffix 是命令里要带的 -c / --session。"""
    found = sqlidfind.locate(runner, sql_text, cmd_suffix)
    if not found.sql_id:
        return replace(tr, id_lookup=found, trend=sqltrend.unavailable(sqlidfind.NO_ID_NOTE))
    return replace(tr, sql_id=found.sql_id, id_lookup=found, trend=_trend_for(runner, tr, found.sql_id),
                   **tuneruntime.fields(_runtime_plan_for(runner, found.sql_id), sql_text))


def _trend_for(runner, tr: TuneResult, sql_id: str):
    """现状与趋势;带上本次计划涉及的表与现在的索引清单,变慢时好对出「历史计划用过、现在没有」的索引。"""
    ev = tr.evidence
    return sqltrend.collect(runner, sql_id, tables=tuple(t.name for t in getattr(ev, "tables", ()) or ()),
                            index_names=tuple(i.name for i in getattr(ev, "indexes", ()) or ()))


def resolve_schema(runner, sql_text: str, schema: str, source: str) -> tuple[str, str]:
    """贴文本没带 --schema(09-09 早:模型漏了参数 → 400)/ 按 id 只有按账号名推测的值时,按表名在目录里找:
    唯一匹配就用(来源记 catalog);同名表跨 schema 时按规则选一个(来源记 catalog_picked,报告里写明候选),
    不再拒绝(2026-11-06 本行:技能不要做跨 schema 的限制);目录里没有就照旧。
    用户显式给的 --schema 和 statement_history 的记录值不动。"""
    if schema and source != "user_name":
        return schema, source
    inf = schema_infer.infer(runner, TABLES_SCRIPT, sql_text, guess=schema)
    if inf.schema and not inf.via_guess:
        return inf.schema, "catalog_picked" if inf.picked else "catalog"
    return schema, source


# 报告各小节在 tunemd.py;按原名导回 —— sqltune_report / _to_jsonable 按本模块里的名字调用,测试替换这些名字照样生效
from tunemd import SCHEMA_SOURCE_LABEL as _SCHEMA_SOURCE_LABEL  # noqa: E402
from tunemd import is_synthetic as _is_synthetic  # noqa: E402
from tunemd import kb_items, kb_section  # noqa: E402,F401
from tunemd import substitution_section as _substitution_section  # noqa: E402


def sqltune_report(tr: TuneResult, *, compact: bool = False, detail_file: str = "") -> str:
    out = tunemd.header(tr)     # search_path 的说明只在证据包的执行计划后面出一次
    prerequisite = stats_prerequisite(tr)
    if prerequisite:
        out += "## 调优前提\n\n" + prerequisite + "\n\n"
    # 回答模板第 ① 段「现状与趋势」的三节放在最前:先看这条 SQL 平时什么样、什么时候变慢的,再看计划
    out += sqltrendmd.report(_trend_of(tr))
    out += sqlidfind.markdown(getattr(tr, "id_lookup", None))     # 按文本没找到 sql_id 时:取 id 的命令
    out += _substitution_section(tr.substitution)
    out += evidence_report(tr.evidence)

    out += tunemd.runtime_section(tr)

    # 本行知识库对这条 SQL 与计划发现怎么说——放在结论性小节之前,处置建议以它为首选依据。
    out += "\n" + kb_section(tr)[0]

    out += tunemd.verified_section(tr)

    compact_deriv = getattr(tr, "compact_derivation", "")
    if compact and compact_deriv:
        out += compact_deriv
        if detail_file:
            out += f"- 完整调优与逐项代价推演报告已落盘：`{detail_file}`（需要逐项算式可用 read 工具查看或加 `--full` 重跑）\n"
    elif tr.derivation_report:
        out += tr.derivation_report
    if _is_synthetic(getattr(tr, "substitution", None)):     # 代价推演读到这里时再提醒一次:数字出自合成参数
        out += "\n> 以上计划与代价基于合成参数(见 Placeholder Substitution 的「取值依据」),代价量级不代表真实执行。\n"
    out += limits.section(getattr(tr, "limits", ()))
    return out


def _trend_of(tr) -> "sqltrend.TrendReport":
    """按 SQL 文本调优(没有 sql_id)或测试替身没有这一项时,给一份只带说明的空报告(不再取数)。"""
    got = getattr(tr, "trend", None)
    if got is not None:
        return got
    return sqltrend.unavailable() if not getattr(tr, "sql_id", "") else sqltrend.unavailable("本次没有取现状与趋势。")


def archive_tune(payload: dict) -> None:
    """按 sql_id 存到实例目录(unique_sql_id 只在一个库里唯一;大盘的逐条卡按 sql_id 找)。
    --sql-stdin 那条路没有 sql_id,不存。"""
    sql_id = str(payload.get("sql_id") or "").strip()
    if sql_id:
        reports.archive("sqltune", payload, name=sql_id, instance=str(payload.get("conn") or ""))


def skip_payload(sql_id: str, conn: str, objects: list) -> dict:
    """按策略跳过(系统 SQL)时存的那份:大盘据此把这一行标成「系统 SQL · 按策略不调优」,
    不再挂一个注定被拒的「调优 →」。"""
    return {"sql_id": sql_id, "conn": conn, "skipped": "system", "system_objects": list(objects)}


def _to_jsonable(tr: TuneResult) -> dict:
    return {
        "sql_id": tr.sql_id,
        "source": tr.source,
        "schema": tr.schema,
        "original_sql": tr.original_sql,
        "substitution": {
            "sql": tr.substitution.sql,
            "placeholders": tr.substitution.placeholders,
            "substitutions": [s.__dict__ for s in tr.substitution.substitutions],
            "notes": list(getattr(tr.substitution, "notes", ()) or ()),
        },
        "evidence": {
            "version": tr.evidence.version,
            "analyzed": tr.evidence.analyzed,
            "plan": tr.evidence.plan,
            "findings": [f.__dict__ for f in tr.evidence.findings],
            "tables": [t.__dict__ for t in tr.evidence.tables],
            "indexes": [i.__dict__ for i in tr.evidence.indexes],
            "columns": [c.__dict__ for c in tr.evidence.columns],
            "gucs": [g.__dict__ for g in tr.evidence.gucs],
            # 统计新鲜度(v1.7.3 rc8):最近一次手工 / 自动 ANALYZE 的时刻要能记进台账,和计划变化的小时对得上
            "freshness": [f.__dict__ for f in getattr(tr.evidence, "freshness", ()) or ()],
        },
        "verified_indexes": [c.__dict__ for c in tr.verified_indexes],
        "index_verify_note": tr.index_verify_note,
        "derivation_report": tr.derivation_report,
        "limits": limits.section(getattr(tr, "limits", ())),
        "stats_prerequisite": stats_prerequisite(tr),
        "runtime_plan": getattr(tr, "runtime_plan", ""),
        "runtime_plan_pid": getattr(tr, "runtime_plan_pid", 0),
        "runtime_note": getattr(tr, "runtime_note", ""),
        "kb_refs": kb_section(tr)[1],
        "trend": sqltrendmd.to_dict(_trend_of(tr)),
        "id_lookup": sqlidfind.as_json(getattr(tr, "id_lookup", None)),
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="sqltune.py",
                                 description="One-shot SQL tuning evidence + hypopg index verification")
    ap.add_argument("sql_id", nargs="?", help="unique_sql_id (integer, may be negative)")
    # v1.7.3 rc5:常见的写法 --sql-id <id> 也认(原先报 unrecognized arguments,整次调优没做)
    ap.add_argument("--sql-id", dest="sql_id_flag", default=None, help=argparse.SUPPRESS)
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--ledger", help="将本次计划与索引实测记入同实例的主诊台账")
    ap.add_argument("--sql-stdin", action="store_true", help="read SQL text from stdin")
    ap.add_argument("--bind", action="append", default=[],
                    help="bind value for placeholder (repeatable, positional order)")
    ap.add_argument("--analyze", action="store_true",
                    help="EXPLAIN ANALYZE (executes the SQL; DML wrapped in rollback)")
    ap.add_argument("--schema", default="",
                    help="SQL 原本执行时的 schema 或搜索路径(如 'fl, public'):EXPLAIN 前先切 search_path"
                         "(表名不带 schema 时必需);按 sql_id 时默认取 statement_history 记录值,这里可以覆盖")
    ap.add_argument("--format", choices=["markdown", "json", "brief"], default="markdown")
    ap.add_argument("--full", action="store_true", help="输出完整代价推演（含逐项算式），不精简")
    ap.add_argument("--timeout", type=int, default=None, help="statement timeout (s)")
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)
    # 与 statement_history.schema_name 同形:单个 schema 或逗号分隔的搜索路径(`fl, public`),每段单独校验
    if args.schema and not sp.valid_search_path(args.schema):
        print(f"error: --schema {args.schema!r} 不是合法的 schema 标识符或搜索路径"
              f"(每段字母或下划线开头,只含字母数字下划线$;多个 schema 用逗号分隔)",
              file=sys.stderr)
        return 2

    if args.sql_id_flag is not None:
        if args.sql_id is not None and str(args.sql_id) != str(args.sql_id_flag):
            ap.error("sql_id given twice with different values (%s / --sql-id %s)" % (args.sql_id, args.sql_id_flag))
        args.sql_id = args.sql_id_flag
    has_id = args.sql_id is not None
    if not has_id and not args.sql_stdin:
        ap.error("provide a <sql_id> positional arg or --sql-stdin")
    if has_id and args.sql_stdin:
        ap.error("provide either <sql_id> or --sql-stdin, not both")

    sql_text = None
    if args.sql_stdin:
        sql_text = sys.stdin.read()
        if not sql_text.strip():
            ap.error("empty SQL on stdin")

    db = None
    try:
        runner = stale.PartialGuard(access.for_conn(args.conn, timeout=args.timeout), (
            "sqltune.version", "sqltune.plan_text", "sqltune.tables", "sqltune.indexes",
            "sqltune.column_stats", "sqltune.key_gucs", "sqltune.stats_freshness"))
        # 先问再取。中间件这条路注定给不了会话，原先仍要先 session_for() 一次
        # 再从 SessionUnavailable 里恢复 —— 白跑一趟，且降级路径是靠 except
        # 分支拼出来的。问一句就知道走不走得通，不必拿异常当控制流。
        if access.may_provide_session(args.conn):
            try:
                # 有会话就用 —— 索引验证只有这条路
                db = access.session_for(args.conn, read_only=not args.analyze)
            except access.SessionUnavailable:
                # gsql 要建连之后才看得出没有会话（每条语句起独立子进程），
                # 所以这条 except 还得留着，只是不再兼管中间件那种情形。
                db = None
        if db is None:
            # 没有会话不等于什么都做不了：证据与执行计划照采，
            # 只是索引建议拿不到 hypopg 背书。降级的事实写进报告，不隐瞒。
            #
            # 按 sql_id 取的 SQL 此刻还没到手，守卫挪到取回之后（_tune 里）。
            # 直接给的 SQL 现在就能校验，早报错早收工。
            if not has_id:
                if proccall.called_procedure(sql_text):
                    raise ProcCallRouted(proccall.called_procedure(sql_text))
                _guard_sql(sql_text, args.analyze)
    except ProcCallRouted as exc:
        print(json.dumps(route_json(exc.name), ensure_ascii=False, indent=2) if args.format == "json"
              else route_report(exc.name), end="\n" if args.format == "json" else "")
        return 0
    except (common.ConfigError, common.CredentialError, common.DBError,
            ExplainNotAllowed, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        if db is not None:
            db.set_statement_timeout(
                args.timeout if args.timeout is not None
                else access.DEFAULT_SKILL_TIMEOUT_SECONDS)
        if has_id:
            tr = tune_by_id(runner, db, args.sql_id, args.bind, args.analyze, schema_override=args.schema)
        else:
            tr = tune_by_sql(runner, db, sql_text, args.bind, args.analyze, schema=args.schema,
                             cmd_suffix=sqlidfind.cmd_suffix(args.conn, args.session or ""))

        if len(args.bind) > tr.substitution.placeholders:
            print(f"warning: {len(args.bind)} --bind value(s) given but only "
                  f"{tr.substitution.placeholders} placeholder(s) found; extras ignored",
                  file=sys.stderr)

        tr = sqlinflight.attach(tr, runclock.instance_of(args.conn))     # 此刻还没结束的那一次(已运行多久、计划变没变)
        payload = _to_jsonable(tr)
        payload["conn"] = common.config.resolved_name(args.conn)
        if runner.found:
            payload["whitelist"] = {"items": [f.to_dict() for f in runner.found], "fix": stale.fix(runner.found)}
        if not runner.omitted or tr.evidence.plan:
            report_plan(args, tr, payload)
        if args.format == "json":
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        elif args.format == "markdown":
            prefix = compat.report_line(runner)
            full_md = runner.annotate(prefix + sqltune_report(tr), args.format)
            if args.full or not getattr(tr, "compact_derivation", ""):
                print(full_md, end="")
            else:
                key = str(tr.sql_id or payload.get("conn") or "default")
                saved_md = output_split.persist_text_appendix(
                    "gaussdb-sqltune", full_md, name_prefix="sqltune", instance_key=key,
                )
                short = prefix + sqltune_report(tr, compact=True, detail_file=str(saved_md or ""))
                print(runner.annotate(short, args.format), end="")
        elif runner.found:
            print(runner.annotate("", args.format))
        archive_tune(payload)
        return 0
    except ProcCallRouted as exc:
        # 调用存储过程 / 表函数的 SQL:改道是确定性结论,不是失败——exit 0
        sid = args.sql_id if has_id else ""
        print(json.dumps(route_json(exc.name, sid), ensure_ascii=False, indent=2) if args.format == "json"
              else route_report(exc.name, sid), end="\n" if args.format == "json" else "")
        return 0
    except writeskip.WriteStatementSkipped as exc:
        return writeskip.emit(exc, args.format)
    except planskip.PlanUnavailable as exc:     # 取不到估算计划:对象在别的库时照旧;否则只给现状与趋势,退出码 0
        rc = planskip.misplaced_exit(runner, args.conn, args.sql_id, exc.reason, args.format)
        return planskip.emit(exc, args.format) if rc is None else rc
    except ExplainNotAllowed as exc:
        # 与入口处 --sql-stdin 的守卫同一口径:递不进 EXPLAIN 模板(多语句等)就说明原因、退出码 2,不吐异常栈
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except systables.SystemSQLSkipped as exc:
        # 策略性跳过是确定性结论,不是失败——exit 0,免得现场 agent 当错误反复重试。
        if args.format == "json":
            print(json.dumps(systables.skip_json(exc.objects), ensure_ascii=False, indent=2))
        else:
            print(systables.skip_report(exc.objects), end="")
        if has_id:
            archive_tune(skip_payload(args.sql_id, common.config.resolved_name(args.conn), exc.objects))
        return 0
    except StatementRunning as exc:
        # 按 id 查不到是因为语句还在执行:说明里已给 pid 与下一步,是确定性结论 —— exit 0,打到标准输出
        print(json.dumps({"sql_id": args.sql_id, "status": "running", "pid": exc.pid, "note": str(exc)},
                         ensure_ascii=False, indent=2) if args.format == "json" else "%s\n" % exc, end="")
        return 0
    # access.QueryError 归一了两条路径的取数失败（中间件 GrmpError / 直连
    # DBError），skill 只认这一个类型；common.DBError 仍要留着 —— 会话那条口子
    # 不经过 runner，报的还是原始的 DBError。
    # ColumnError / ParamError 刻意不接：那是脚本定义缺陷，必须响亮失败。
    except stale.StaleScriptError as exc:
        print(stale.unavailable(exc, args.format))
        return 1
    except (ValueError, KeyError, OSError, common.DBError, access.QueryError) as exc:
        rc = planskip.misplaced_exit(runner, args.conn, args.sql_id, str(exc), args.format)    # 目标库与取数库不同
        if rc is not None:
            return rc
        # 直连路径的 DBError 没经过 runner,这里补中文提示;按 id 查不到不是数据库报错,不叠「请 DBA 开启语句跟踪」
        print("error: %s" % (exc if isinstance(exc, SqlNotFound) else ensure_hint(str(exc))), file=sys.stderr)
        return 1
    finally:
        if db is not None:
            db.close()


if __name__ == "__main__":
    raise SystemExit(main())
