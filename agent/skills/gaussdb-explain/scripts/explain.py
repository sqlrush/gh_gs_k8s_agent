#!/usr/bin/env python3
"""explain — EXPLAIN a statement with deterministic risk findings.

Port of internal/probe/explain.go + internal/analyze/risks.go + cli/explain.go.

Usage:
    explain.py -c <conn> --sql-stdin [--analyze] [--format json] <<'SQL'
    SELECT ...
    SQL
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from dataclasses import dataclass, replace
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))  # sibling modules
for _anc in _HERE.parents:  # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access, compat, sqlrefs  # noqa: E402
from common import indexorder  # noqa: E402  —— 索引列序与条件不配(与 gaussdb-sqltune 共用,1.6.2)
from common.grmp import stale  # noqa: E402
from common import cli  # noqa: E402
from common import exec_db  # noqa: E402
from common import kernel_funcs as kf  # noqa: E402
from common import search_path as sp  # noqa: E402
from common import schema_infer  # noqa: E402
from common import syssql  # noqa: E402  —— 系统表判定(scan_plan 不对系统表出加索引建议)
from common import plankind  # noqa: E402  —— 计划性质:现在的估算 / 当时实际执行的(2026-12-01 v1.5.6)
from common import explain_actual as ea  # noqa: E402
from common import sql_execution  # noqa: E402  —— 统一 SQL 执行证据链(微秒级多执行对照与算子明细)
from common.grmp import statement as stmt  # noqa: E402
from common.grmp.statement import (  # noqa: E402
    ExplainNotAllowed,
    ensure_explainable,
)
import render  # noqa: E402
import joinrows  # noqa: E402  —— 连接估算行数接近两侧乘积:疑似缺关联条件(scan_plan 的通用规则)
import runsession  # noqa: E402  —— --pid:会话 query_start 与已运行时长
# --sql-id:按 unique_sql_id 取 SQL 原文与 schema(explain.from_history / explain.from_statement)。
# 按路径显式加载本目录的 sqlfetch.py:各 skill 都有一份同名 sqlfetch 模块、脚本名不同,同一进程里(单测)按模块名 import 会拿到别家的。
import importlib.util as _ilu  # noqa: E402
_sf_spec = _ilu.spec_from_file_location("explain_sqlfetch", str(_HERE.parent / "sqlfetch.py"))
sqlfetch = _ilu.module_from_spec(_sf_spec)
sys.modules[_sf_spec.name] = sqlfetch          # dataclass 解析字段类型时要在 sys.modules 里找到它
_sf_spec.loader.exec_module(sqlfetch)

RELATION_SCHEMAS_SCRIPT = "explain.relation_schemas"   # 贴文本没带 --schema 时按表名查目录推断 schema

# --pid 路径依赖的白名单脚本(走中间件必须先注册;交付闸按脚本名全串在 skills/ 里检索,故写全):
#   explain.kernel_funcs   探测 version() 与 gs_get_explain / gs_get_kernel_info 是否存在
#   explain.runtime_plan   gs_get_explain({{pid}}::bigint) —— GaussDB 私有的运行态计划(505.2.1 实测签名)
#   explain.runtime_plan_int4  gs_get_explain({{pid}}::integer) —— 文档签名 (integer) 的老内核用
#   explain.session_by_pid 按 pid 取该会话当前语句,内核没有 gs_get_explain 时退回 EXPLAIN 用
# --schema 路径:v1.4.13 起不再用两语句模板(本行中间件拦截两段 SQL),表名按 schema 补全后走单语句的
#   explain.plan_text,见 common/search_path.py
# --sql-id 路径依赖的白名单脚本(scripts/sqlfetch.py,与 sqltune 的同体):
#   explain.from_history / explain.from_statement
# 贴文本没带 --schema 时按表名查目录推断 schema(common/schema_infer.py):
#   explain.relation_schemas
#
# 2026-09 现场四类报错之一就是脚本直接调 gs_get_explain 报 does not exist:openGauss 从来没有它,
# GaussDB 缺失时也可能是 catalog 未升级 / 逐库不一致 / 实参类型不符。所以先探测再用,
# 两条路径同一份报告形状,只在「来源」一行注明拿到的是运行态计划还是估算计划。


class PidNotFound(Exception):
    """--pid 指定的会话不存在,或它此刻没有在执行任何语句。"""


class ShapeRejected(Exception):
    """从会话里取到的 SQL 过不了形态白名单(DML / 多语句 / 维护语句)。"""

# 本 skill 唯一的查询点就是「对用户给的任意 SQL 做 EXPLAIN」。
# 它**没有可迁到 scripts/registry/ 的部分**：白名单模型按逻辑脚本名放行
# 预注册的 SQL，而这里的 SQL 每次都不同，注册不进去。
#
# 唯一能让它走中间件的写法是注册一条 `EXPLAIN {{user_sql}}` 的直通脚本
# （2026-08-03 经中间件访问测试实测可行）。
# 本实现**不这么做**：那等于在白名单上开一个通用入口，任何 SQL 都能从这条
# 脚本进去，白名单的意义被架空。要不要开这个口子是本行的安全策略决策，
# 不是技术决策，不该由交付方替本行定。
#
# 走的是注册好的 `EXPLAIN (...) {{sql}}` 模板 —— **中间件与直连同一条路**。
# 原先还留了一条「模板受理不了就回落到原始连接」的旁路，理由是直连能出
# DML 的计划。那条旁路实际上到不了：main() 的形态校验先把 DML 拒了。而它
# 一旦被别的形态触到，拿到的就是一条**可写**的原始会话（--analyze 时
# read_only=False），用户 SQL 不经 EXPLAIN 包裹直接下发 —— 实测就是这条路
# 让 `/* c */ UPDATE ...` 真写了库。已删除：两条模式共用一条路径，
# 差异面才是零。


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str
    detail: str
    advice: str


def shape_reject(sql_text: str) -> Optional[str]:
    """这条 SQL 的**形态**能不能受理；不能就回一句给用户看的话。

    纯文本判断，不连库。判定一律建立在 common.grmp.statement 的归一化结果上
    （先按引号与注释切语句，再取每条的首关键字），**不在原始 SQL 文本上跑
    正则**。原先那套正则有两个方向相反的毛病，实测都能复现：

      - DML 那条 `^\\s*(insert|update|delete|merge)\\b` 锚死在串首却不跳注释，
        `/* c */ UPDATE ...` 判成非 DML —— 漏放行。
      - DDL 那条不带锚点、扫整串原文，`SELECT comment FROM t`、
        `WHERE relname = 'drop'` 全被当成 DDL —— 过度拦截。

    现在改成白名单：首关键字必须是只读起始关键字，其余一律拒。黑名单永远
    会漏（原来那份就漏了 COPY / GRANT / VACUUM / CALL），白名单漏不了。
    """
    statements = stmt.split_statements(sql_text)
    if not statements:
        return ("No executable SQL statement detected "
                "(comments or whitespace only).")
    if len(statements) > 1:
        # 原先数的是分号个数 `> 1`，于是**恰好一个分号**的两条语句漏了过去：
        # `SELECT 1; SELECT pg_backend_pid()`。实测后果三种，没有一种是对的 ——
        # gsql 把第二条真跑了并把结果拼进「执行计划」（退出 0），psycopg2 抛
        # Traceback，中间件才是正确拒绝。数语句，不数分号。
        return ("Multiple SQL statements detected (%d). "
                "Submit one statement at a time." % len(statements))
    if stmt.is_dml(sql_text):
        return "DML keywords (INSERT/UPDATE/DELETE) detected in SQL statement."
    keyword = stmt.leading_keyword(statements[0])
    if keyword not in stmt.READ_ONLY_STARTERS:
        # 措辞不说"非只读" —— 打错的首关键字远比真正的写语句常见，
        # 把 `SELEKT 1` 报成"非只读语句"会把人往完全错误的方向带。
        # 也不能为了给出数据库那句 syntax error 就放它过去：认不出的关键字
        # 未必真的无害（CALL / DO / COPY 都是数据库认得而这里不认的），
        # 白名单的意义就在于不去赌这一把。
        return ("Unsupported leading keyword detected (%s). explain only "
                "plans read-only queries (%s). Check for a typo; DDL/DCL/"
                "maintenance statements are refused by design." % (
                    keyword.upper() or "none",
                    "/".join(sorted(stmt.READ_ONLY_STARTERS)).upper()))
    return None


def explain_plan_via_script(runner, sql_text: str, analyze: bool, schema: str = "") -> tuple:
    """走已注册的 EXPLAIN 模板。中间件与直连共用这条路。返回 (计划, 实际切到的 schema, 说明)。

    有 schema 就走「SET search_path; EXPLAIN」两语句模板(表名不带 schema 时执行账号解析不到——
    现场 400 的成因),中间件不支持两条语句时退回单语句模板并说明,见 common/search_path.py。
    调用前必须先过 ensure_explainable() —— 模板是文本替换，参数位就是注入面。
    """
    script = "explain.plan_text_analyze" if analyze else "explain.plan_text"
    return sp.explain_plan(runner, script, sql_text, schema)


def explain_via_script(runner, sql_text: str, analyze: bool) -> str:
    """旧签名:只要计划文本、不切 search_path。"""
    return explain_plan_via_script(runner, sql_text, analyze)[0]


# 「Seq Scan on <对象>」里的对象名:可能带 schema(VERBOSE 时)、可能带双引号
_SEQ_SCAN_ON = re.compile(r'(?i)\bseq\s+scan\s+on\s+((?:"[^"]+"|[\w$]+)(?:\.(?:"[^"]+"|[\w$]+))?)')


def seq_scan_target(plan_line: str) -> str:
    """计划行里全表扫描的对象(小写、去引号);认不出返回空串。"""
    m = _SEQ_SCAN_ON.search(plan_line or "")
    return m.group(1).replace('"', "").lower() if m else ""


def _is_system_scan(plan_line: str) -> bool:
    """全表扫描的对象是不是系统表 / 系统视图(2026-12-01 v1.5.5 噪音报告 N6)。

    现场 `select count(*) from pg_class` 的计划出了「Full table scan; consider an index…」—— 系统表的结构
    由内核维护,用户既不能也不该在上面建索引。判定复用 common/syssql.is_system_relation(与慢 SQL / Top SQL
    排除系统 SQL、sqltune 跳过系统对象同一份口径:系统 schema、pg_ / gs_ 前缀、文档里的数据字典视图名单)。
    认不出对象名时按业务表处理(照旧给建议),方向保守。
    """
    target = seq_scan_target(plan_line)
    return bool(target) and syssql.is_system_relation(target)


def scan_plan(plan_text: str) -> list[Finding]:
    """确定性风险提示。连接估算行数接近两侧输入乘积(疑似缺关联条件 / 笛卡尔积式连接)时它排最前,
    其余提示一律降为 info 并改成「先排除缺关联条件」—— 那时各节点行数都是被放大的结果,
    不能把人往加索引上引(规则与阈值见 joinrows.py)。"""
    found = _order_findings(plan_text) + _pattern_findings(plan_text)
    cross = [Finding(joinrows.CROSS_JOIN_KIND, "warn", joinrows.describe(s), joinrows.CROSS_JOIN_ADVICE)
             for s in joinrows.suspects(plan_text)]
    if not cross:
        return found
    return cross + [replace(f, severity="info", advice=joinrows.DEFER_ADVICE) for f in found]


def _order_findings(plan_text: str) -> list[Finding]:
    """复合索引前面的列走范围、后面的列走等值(common/indexorder.py);只有计划文本,列序按 Index Cond 的条件顺序。"""
    return [Finding(indexorder.KIND, "warn", "%s。Index Cond: %s" % (indexorder.summary(index, found), cond),
                    indexorder.text_advice(table, found))
            for index, table, cond, found in indexorder.scan_text_plan(plan_text)]


def _pattern_findings(plan_text: str) -> list[Finding]:
    lower = plan_text.lower()
    orig_lines = plan_text.split("\n")
    out: list[Finding] = []
    for i, line in enumerate(lower.split("\n")):
        trimmed = line.strip()
        if trimmed.startswith("->"):
            trimmed = trimmed[2:].strip()
        detail = orig_lines[i].strip()
        if trimmed.startswith("seq scan"):
            if _is_system_scan(detail):
                continue                     # 系统表 / 系统视图:不出加索引建议
            out.append(Finding("seq_scan", "warn", detail,
                               "Full table scan; consider an index on the Filter columns if "
                               "the table is large and selectivity is high."))
        elif trimmed.startswith("sort"):
            out.append(Finding("sort", "warn", detail,
                               "Explicit sort; an index matching ORDER BY may remove it. "
                               "If it spills to disk, first cut the rows this SQL sorts (filters, paging); "
                               "raise work_mem only for this SQL's session if still needed."))
    # 嵌套循环里的全表扫描:只算业务表上的(系统表上的不建议在连接键上建索引)
    user_seq_scan = any("seq scan" in ln.lower() and not _is_system_scan(ln) for ln in orig_lines)
    if "nested loop" in lower and user_seq_scan:
        out.append(Finding("nestloop_seqscan", "warn",
                           "Nested Loop combined with Seq Scan",
                           "Inner-side full scans inside a nested loop multiply cost; "
                           "consider an index on the join key."))
    if "hash join" in lower:
        out.append(Finding("hash_join", "info", "Hash Join present",
                           "Usually fine for large joins; if the hash spills, reduce the rows feeding the join first "
                           "(session-level work_mem for this SQL only if needed)."))
    return out


def explain_report(sql_text: str, plan: str, findings: list[Finding],
                   source: str = "", notes: tuple = (), kind: str = "", history=None,
                   session=None, bundle=None) -> str:
    sql_shown = sql_text if sql_text.strip() else "(未取到 SQL 文本)"
    out = ("## SQL\n\n" + render.code_block("sql", render.truncate(sql_shown, 2000)) +
           "\n## Execution Plan\n\n")
    if history:
        out += plankind.line(plankind.ACTUAL_HISTORY) + "\n> 来源:" + _history_source(history) + "\n\n"
        out += render.code_block("", history.plan) + "\n## 当前估算计划\n\n"
    # 2026-12-01 v1.5.6(试跑发现):计划性质写成一句人话放在最前 —— 原来只有「来源:EXPLAIN 模板(explain.plan_text)」,
    # 模型没看懂这是现在做的估算,把它说成「当时实际执行的计划」
    kind_line = plankind.line(kind)
    out += kind_line + ("\n" if kind_line else "")      # 与「来源」隔一空行:渲染成两段,不并成一行
    if source:
        out += f"> 来源:{source}\n\n"
    if session:                                         # --pid:该会话当前语句的 query_start 与已运行时长
        out += runsession.markdown_line(session) + "\n\n"
    out += render.code_block("", plan)
    for n in notes:
        out += f"\n> {n}\n"
    if not findings:
        out += "\n## Findings\n\nNo deterministic risk patterns detected.\n"
    else:
        out += "\n## Findings\n\n"
        for f in findings:
            out += f"- **[{f.severity}] {f.kind}**: {f.detail} — {f.advice}\n"
    if bundle is not None and bundle.executions:
        out += "\n" + sql_execution.render_bundle_markdown(bundle)
    return out


def explain_by_pid(runner, pid: int, analyze: bool, schema: str = "", conn: str = ""):
    """--pid 路径。返回 (sql_text, plan, source, notes, session)。

    内核有 gs_get_explain → 运行态计划(不执行任何 SQL);没有、或函数在但返回为空、或调用失败
    → 取该会话当前语句走 EXPLAIN 模板,并把原因写进 notes。GaussDB 该有而没有时 notes 里带中文说明。
    会话不存在抛 PidNotFound;取到的 SQL 过不了形态白名单抛 ShapeRejected。
    session 是该会话当前语句的 query_start 与已运行时长(runsession.fields):query_start 取自同一次 session_by_pid,
    「此刻」取数据库钟点(档案里的库钟点偏移,没有再查已登记的只读脚本,runsession.db_now),不用本机时钟。
    """
    notes: list[str] = []
    probe = kf.probe(runner)
    note = kf.missing_note(probe)
    if note:
        notes.append(note)

    sess = kf.session_by_pid(runner, pid)
    sql_text = sess.query if sess is not None else ""
    qs = sess.query_start if sess is not None else ""
    now = runsession.db_now(runner, runsession.instance_of(conn)) if str(qs or "").strip() else ""
    session = runsession.fields(pid, qs, now)
    if sess is not None and sess.sql_id:     # 当前语句的 unique_sql_id:记账时对象带上语句号(v1.7.3 rc6)
        session = dict(session, sql_id=sess.sql_id)

    if probe.has_explain:
        try:
            plan = kf.runtime_plan(runner, pid, probe.explain_args)
            return (sql_text, plan,
                    f"gs_get_explain 运行态计划(pid={pid}):内核里该会话此刻实际执行的计划,未执行该 SQL",
                    tuple(notes), session)
        except kf.NoRuntimePlan as exc:
            notes.append(f"{exc} 已退回 EXPLAIN 估算计划。")
        except access.QueryError as exc:
            notes.append(f"gs_get_explain 调用失败:{exc}\n已退回 EXPLAIN 估算计划。")

    if sess is None or not sql_text.strip():
        raise PidNotFound(
            f"pid {pid} 没有对应的会话,或该会话当前没有正在执行的语句(pg_stat_activity 里查不到);"
            f"退回 EXPLAIN 需要 SQL 文本,无法继续。")
    reject = shape_reject(sql_text)
    if reject:
        raise ShapeRejected(reject)
    ensure_explainable(sql_text, analyze=analyze)
    plan, applied, sp_note = explain_plan_via_script(runner, sql_text, analyze, schema)
    if sp_note:
        notes.append(sp_note)
    return (sql_text, plan,
            f"EXPLAIN 估算计划(会话 pid={pid} 的当前语句;内核无 gs_get_explain 或其未返回计划)"
            + (f";search_path={applied}" if applied else ""),
            tuple(notes), session)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="explain.py",
                                 description="EXPLAIN a statement with risk findings")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--sql-stdin", action="store_true",
                    help="read SQL text from stdin")
    ap.add_argument("--pid", type=int, default=None,
                    help="按后台线程 pid 取计划:内核有 gs_get_explain(GaussDB)时取运行态计划,"
                         "否则取该会话当前语句走 EXPLAIN")
    ap.add_argument("--analyze", action="store_true",
                    help="EXPLAIN ANALYZE（真执行该 SQL；只受理只读语句）")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    ap.add_argument("--sql-id", default=None,
                    help="按 unique_sql_id 从 statement_history 取 SQL 原文与它当初执行的 schema(表名不带 schema 时不用再问 schema)")
    ap.add_argument("--schema", default="",
                    help="SQL 原本执行时的 schema:EXPLAIN 前先切 search_path(表名不带 schema 时必需)")
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)
    if args.schema and not sp.valid_search_path(args.schema):
        print(f"error: --schema {args.schema!r} 不是合法的 schema 标识符(字母或下划线开头,只含字母数字下划线$;"
              f"多个用逗号分隔,如 fl, public)", file=sys.stderr)
        return 2
    given = [n for n, v in (("--sql-stdin", args.sql_stdin), ("--pid", args.pid is not None),
                            ("--sql-id", args.sql_id is not None)) if v]
    if not given:
        ap.error("需要 --sql-stdin、--sql-id 或 --pid 三选一")
    if len(given) > 1:
        ap.error("%s 不能同时给" % " 与 ".join(given))

    fetch_notes: tuple = ()
    fetch_source = ""
    schema = args.schema
    fr = None
    if args.sql_id is not None:
        # 本行 09-09 早截图:模型按 sqlfetch → explain 的流程贴文本,schema 在贴文本那一步丢了 → 400。
        # 按 id 取时 statement_history 的 schema_name 一起带回来,表名不带 schema 也能出计划。
        try:
            runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
            fr = sqlfetch.sql_fetch(runner, args.sql_id)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except (common.ConfigError, common.CredentialError, common.DBError,
                access.AccessError, access.QueryError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        hist_why = ""
        if fr.truncated or fr.normalized or not args.analyze:
            # 按编号看已执行的路径，优先用记录。显式要求重跑且文本完整时走当前计划。
            hist, bundle, hist_why = _history_bundle(runner, int(args.sql_id), args.conn)
            if hist is not None:
                return _emit_history(args, fr, hist, mysql=compat.is_mysql_like(runner), bundle=bundle)
        if fr.truncated:
            print(f"error: sql id {args.sql_id} 的 SQL 文本被 openGauss 截断({fr.truncated_reason}),"
                  f"库里没有完整文本({hist_why});请向用户索要完整 SQL 后用 --sql-stdin(并带 --schema {fr.schema or '<schema>'})",
                  file=sys.stderr)
            return 2
        if fr.normalized:
            return _emit_normalized(args, fr, hist_why)
        sql_text = fr.sql
        hist_path = sp.business_path(fr.schema)      # `"$user",public` 这类默认路径 → 空,下面按表名在目录里找
        if not schema and hist_path and sp.valid_search_path(hist_path):
            schema = hist_path
        label = {"statement_history": "statement_history 记录值", "user_name": "按执行账号 user_name 推测"}.get(
            getattr(fr, "schema_source", ""), "")
        fetch_source = f"sql_id={args.sql_id}({fr.source})" + (
            f";schema={fr.schema}({label})" if fr.schema and not args.schema else "")
        fetch_notes = ((f"statement_history 不可用,退到 dbe_perf.statement:{fr.degraded_reason}",)
                       if fr.degraded_reason else ())
    elif args.pid is not None:
        try:
            runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
            sql_text, plan, source, notes, session = explain_by_pid(runner, args.pid, args.analyze, args.schema,
                                                                    args.conn)
        except ShapeRejected as exc:
            print(str(exc))
            return 1
        except (PidNotFound, ExplainNotAllowed) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except (common.ConfigError, common.CredentialError, common.DBError,
                access.AccessError, access.QueryError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        return _emit(args, sql_text, plan, source, notes, session=session)

    if args.sql_id is None:
        sql_text = sys.stdin.read()
        if not sql_text.strip():
            ap.error("empty SQL on stdin")

    # 语句形态校验 —— **纯文本检查，放在连库之前**。
    #
    # 这几条原先写在取到计划之后，那时才 return 1：白跑一次 EXPLAIN、白建一次
    # 连接，而且拒绝理由与「已经拿到计划」同时出现，读起来自相矛盾。
    # 纯文本检查也要按业务库的词法切(M 兼容库:# 注释、反斜杠转义…,v1.5.1),连库之前先按连接设好方言。
    access.prime_dialect(args.conn)
    reject = shape_reject(sql_text)
    if reject:
        print(reject)
        return 1

    # 第二道闸，与上面那道**各判各的**。上面按形态白名单拒，这道是模板自己的
    # 守卫（单语句 + analyze 时只读）。今天两者的结论必然一致 —— 正因如此，
    # 它一旦真的抛出来，说明两道闸对同一条 SQL 判出了不同结果，那本身就是
    # 要当场喊停的事，不是悄悄走下去。
    try:
        ensure_explainable(sql_text, analyze=args.analyze)
    except ExplainNotAllowed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    history = None
    try:
        if args.sql_id is None:
            runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
        # 没有 schema(贴文本漏了 --schema)或只有按账号名推测的值:按表名在目录里找,唯一就用;
        # 多个候选按规则选一个并写进说明,不再停下来问(2026-11-06 本行:技能不要做跨 schema 的限制)。
        guessed = args.sql_id is not None and getattr(fr, "schema_source", "") == "user_name"
        if not schema or guessed:
            inf = schema_infer.infer(runner, RELATION_SCHEMAS_SCRIPT, sql_text, guess=schema)
            if inf.schema and not inf.via_guess:
                schema = inf.schema
                how = "按表名在目录里选取,有多个候选" if inf.picked else "按表名在目录里唯一匹配推断"
                fetch_source = (fetch_source + ";" if fetch_source else "") + f"schema={schema}({how})"
                if inf.picked:
                    fetch_notes = tuple(fetch_notes) + (inf.reason,)
        if args.sql_stdin and not args.analyze and sqlrefs.extract_table_refs(sql_text):
            try:
                conn = access.resolve(args.conn)
            except common.ConfigError:
                conn = None
            if conn:
                history, why = sqlfetch.matching_history(runner, sql_text, conn.database, schema, compat.is_mysql_like(conn))
                if why:
                    fetch_notes = tuple(fetch_notes) + (why + " 当前计划仅为估算，缺少该次执行的行数与耗时。",)
        plan, applied, sp_note = explain_plan_via_script(runner, sql_text, args.analyze, schema)
    # access.QueryError 必须在列 —— 它是本项目归一化的「取数失败」类型，
    # runner.run() 在 SQL 本身执行失败时抛的就是它（打错字、表不存在、
    # 类型不匹配）。漏掉它的后果不是少一条错误信息，而是**直接吐 Traceback**：
    # 用户粘了一条有 typo 的 SQL，看到的是 Python 栈而不是
    # 「syntax error at or near "SELEKT"」。而这是最常见的用户路径之一。
    except (common.ConfigError, common.CredentialError, common.DBError,
            access.AccessError, access.QueryError) as exc:
        if history:
            return _emit(args, sql_text, history.plan, _history_source(history),
                         (f"当前估算计划未取得：{exc}",), kind=plankind.ACTUAL_HISTORY)
        if isinstance(exc, stale.StaleScriptError):
            print(stale.unavailable(exc, args.format))
            return 2
        conn = exec_db.routed(args.conn) if exec_db.object_missing(str(exc)) else None
        if conn is not None:
            return _emit_misplaced(args, runner, fr, conn, str(exc))
        print(f"error: {exc}", file=sys.stderr)
        return 2
    script = "explain.plan_text_analyze" if args.analyze else "explain.plan_text"
    source = f"EXPLAIN 模板({script})" + (f";search_path={applied}" if applied else "") + (
        f";{fetch_source}" if fetch_source else "")
    return _emit(args, sql_text, plan, source, ((sp_note,) if sp_note else ()) + fetch_notes, history=history)


def _resolve_conn_db(conn_name: str) -> str:
    try:
        conn = access.resolve(conn_name)
    except Exception:
        return ""
    return str(getattr(conn, "database", "") or "").strip()


def _history_bundle(runner, sid: int, conn_name: str = ""):
    """拉取 explain.plan_from_history 全部候选行(最多 8 条)并经 sql_execution 统一选优。"""
    raw_rows, note = sqlfetch.history_raw_rows(runner, sid)
    if note:
        return None, None, note

    conn_db = _resolve_conn_db(conn_name)
    row_dbs = {str(r.get("db_name") or "").strip() for r in raw_rows if str(r.get("db_name") or "").strip()}
    # 仅在当前连接库确实命中候选行时按库过滤;跨库/未设库名时不丢行,在 bundle 中明确披露 db_name
    filter_db = conn_db if (conn_db and conn_db in row_dbs) else ""

    bundle = sql_execution.select_executions(
        raw_rows,
        sql_id=str(sid),
        db_name=filter_db,
        max_executions=5,
        max_plans=2,
        source="explain.plan_from_history",
        limit_hit=(len(raw_rows) >= 8),
    )
    if conn_db and row_dbs and conn_db not in row_dbs:
        note_db = f"当前连接目标库为 {conn_db}，历史记录实际属于库 {', '.join(sorted(row_dbs))}"
        cov = replace(bundle.coverage, reason=(bundle.coverage.reason + "；" if bundle.coverage.reason else "") + note_db)
        bundle = replace(bundle, coverage=cov, gaps=bundle.gaps + (note_db,))

    hp_by_key = {}
    plans = []
    for idx, row in enumerate(raw_rows):
        hp = sqlfetch._history_row(row, sid)
        if hp is None:
            continue
        plans.append(hp)
        rec = sql_execution.normalize_history_row(row, sql_id=str(sid), source="explain.plan_from_history")
        key = rec.execution_key if (rec.raw_start or rec.session_id) else f"{rec.execution_key}#row{idx}"
        hp_by_key.setdefault(key, hp)

    chosen = None
    for rec in bundle.executions:
        if rec.plan_reference == sql_execution.PLAN_REF_SAME and rec.execution_key in hp_by_key:
            chosen = hp_by_key[rec.execution_key]
            break
    if chosen is None and plans:
        chosen = plans[0]
    if chosen is None:
        return None, bundle, "SQL 历史里没有记下这条的执行计划"
    return chosen, bundle, ""


def _history_source(hist, fallback_id="") -> str:
    sid = getattr(hist, "sql_id", "") or fallback_id
    db = str(getattr(hist, "database", "") or getattr(hist, "db_name", "") or "").strip()
    db_part = f";db={db}" if db else ""
    source = (f"sql_id={sid}{db_part};SQL 历史里记下的真实执行计划(statement_history.query_plan),"
              f"{hist.start_time} 那次执行")
    metrics = []
    elapsed = str(getattr(hist, "elapsed_ms", "") or "").strip()
    db_time = str(getattr(hist, "db_time_ms", "") or "").strip()
    if elapsed:
        # openGauss 的部分兼容模式将小于一毫秒的数值串序列化成 .123。
        elapsed = "0" + elapsed if elapsed.startswith(".") else elapsed
        metrics.append(f"耗时 {elapsed} ms")
    if db_time:
        db_time = "0" + db_time if db_time.startswith(".") else db_time
        metrics.append(f"数据库累计耗时 {db_time} ms")
    for field, label in (("rows", "返回"), ("seq_rows", "语句级顺序扫描"), ("random_rows", "语句级随机扫描")):
        value = getattr(hist, field, None)
        if value not in (None, ""):
            metrics.append(f"{label} {value} 行")
    return ",".join([source, *metrics])


def _emit_history(args, fr, hist, *, mysql=False, extra_note="", bundle=None) -> int:
    sql_text = getattr(hist, "sql", "") or ""
    notes = ["算子实际行数和耗时以节点的 actual 字段为准。语句级扫描计数覆盖本次完整执行。"]
    if "actual" not in str(getattr(hist, "plan", "") or "").lower():
        notes.append("该次历史计划不含节点 actual 字段，节点中的 rows、width 及据此推算的数据量均属推断/估算值（非实测内存），引用时须写明「推断」或「估算」。")
    if extra_note:
        notes.append(extra_note)
    placeholders = sqlfetch.count_placeholders(sql_text, mysql)
    truncated, reason = sqlfetch.looks_truncated(sql_text)
    if not sql_text:
        notes.append("该次记录没有保留 SQL 原文，无法核对具体绑定值。")
    elif placeholders:
        notes.append(f"历史 SQL 是归一化文本，带 {placeholders} 个占位符，无法核对具体绑定值。")
    elif truncated:
        notes.append(f"历史 SQL 文本被截断({reason})。")
    source = _history_source(hist, getattr(fr, "sql_id", "") or args.sql_id)
    return _emit(args, sql_text, hist.plan, source, tuple(notes), kind=plankind.ACTUAL_HISTORY, bundle=bundle)


NORMALIZED_NEXT_SKILL = "gaussdb-sqltune"


def normalized_line(sql_id: str, source: str) -> str:
    """归一化文本时给的那一句。sqltune 的 sql_id 是位置参数(sqltune.py <id>),没有 --sql-id 开关,所以不写成命令行。"""
    where = "历史" if source == "statement_history" else "统计视图"
    return (f"sql_id {sql_id} 在{where}里存的是归一化文本(带占位符),"
            f"取计划与调优请用 {NORMALIZED_NEXT_SKILL} 按 sql_id {sql_id} 调优。")


def _emit_normalized(args, fr, hist_why: str) -> int:
    """取到的是归一化文本、SQL 历史里也没有真实计划:一句指路,退出码 0(2026-12-01 v1.5.5 噪音报告 N6)。

    归一化文本 EXPLAIN 直接语法错;占位符按列类型合成值是 gaussdb-sqltune 的活,本 skill 不复制那套机器。
    原先这里 `error:` + 退出码 2 + 一大段原因:从慢 SQL 榜点进来最常走的就是这条路,模型拿到的是一次「失败」,
    现场当噪音报。这不是出错 —— 是这条该换个技能,所以按正常结果收尾,只说一句去哪。
    statement_history 为什么不可用、为什么没有历史计划,这些只进 JSON(notes),不占文字输出。
    """
    line = normalized_line(args.sql_id, fr.source)
    if args.format == "json":
        notes = [n for n in (hist_why, fr.degraded_reason and f"statement_history 不可用:{fr.degraded_reason}") if n]
        print(json.dumps({"sql": fr.sql, "plan": "", "source": f"sql_id={args.sql_id}({fr.source})",
                          "analyzed": False, "notes": notes, "findings": [],
                          "normalized": True, "placeholders": fr.placeholders, "schema": fr.schema,
                          "next_skill": NORMALIZED_NEXT_SKILL, "hint": line},
                         ensure_ascii=False, indent=2))
    else:
        print(line)
    return 0


def _emit_misplaced(args, runner, fr, conn, message: str) -> int:
    """目标库与取数库不同(中间件按实例 IP 固定连库):现取计划找不到对象时,按 id 退到 SQL 历史里的真实计划。

    statement_history 只在系统库里有数据、覆盖实例上全部库(2026-11-06 openGauss 5.0.3 实测),取数库是 postgres 时正好取得到。
    """
    why = exec_db.misplaced(conn, message)
    if fr is not None:
        hist, bundle, hist_why = _history_bundle(runner, int(args.sql_id), getattr(args, "conn", ""))
        if hist is not None:
            return _emit_history(args, fr, hist, mysql=compat.is_mysql_like(runner),
                                 extra_note=f"这是当时真实执行的计划。{why}", bundle=bundle)
        why += f"SQL 历史里也没有这条的执行计划({hist_why})。"
    else:
        why += "按 --sql-id 调用时可以改看 SQL 历史里记下的真实执行计划。"
    print(f"error: {why}", file=sys.stderr)
    return 2


def _plan_kind(source: str, analyzed: bool, kind: str) -> str:
    """计划性质(common/plankind.py):调用方给了就用(SQL 历史里的 = 当时实际执行的);运行态计划;
    否则是现在做的 EXPLAIN —— 真 ANALYZE 了是「现在实际执行一次」,没有就是估算。"""
    if kind:
        return kind
    if source.startswith("gs_get_explain"):
        return plankind.RUNTIME_NOW
    return plankind.of_explain(analyzed)


def _emit(args, sql_text: str, plan: str, source: str, notes: tuple, kind: str = "", history=None,
          session=None, bundle=None) -> int:
    try:
        # 要了 --analyze 却拿到估算计划(现场脚本按本行只读要求固定关闭 ANALYZE):来源行与说明都要写明。
        # 只对 EXPLAIN 那几条来源判——gs_get_explain 的运行态计划本来就不是 ANALYZE 的产物。
        analyzed = ea.analyzed_for_real(plan, args.analyze)
        if args.analyze and not analyzed and source.startswith("EXPLAIN"):
            source += ";ANALYZE 未生效,这是估算计划"
            notes = tuple(notes) + (ea.FIELD_ANALYZE_OFF_NOTE,)
        kind = _plan_kind(source, analyzed, kind)
        findings = scan_plan(plan)
        if args.format == "json":
            # 2026-12-01 v1.5.6:加 plan_kind / plan_kind_text(只增不减)
            payload = dict(sql=sql_text, plan=plan, source=source, analyzed=analyzed,
                           notes=list(notes), findings=[f.__dict__ for f in findings],
                           plan_nodes=[n.to_dict() for n in sql_execution.parse_plan_nodes(plan)],
                           **plankind.fields(kind))
            if session:                                 # 只有 --pid 才有:query_start 与已运行时长
                payload["session"] = session
            if history:
                payload["history"] = dict(sql=history.sql, plan=history.plan, source=_history_source(history),
                                          **plankind.fields(plankind.ACTUAL_HISTORY))
            if bundle is not None:
                payload["db_name"] = bundle.db_name
                payload["executions"] = [e.to_dict() for e in bundle.executions]
                payload["detailed_plan_keys"] = list(bundle.detailed_plan_keys)
                payload["coverage"] = bundle.coverage.to_dict()
                payload["gaps"] = list(bundle.gaps)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(explain_report(sql_text, plan, findings, source=source, notes=notes, kind=kind, history=history,
                                 session=session, bundle=bundle), end="", flush=True)
        return 0
    except (ValueError, common.DBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
