#!/usr/bin/env python3
"""procinfo — read-only stored-procedure diagnostic.

Port of internal/probe/proc.go (ProcCollect) + internal/cli/proc.go (collect).
This is the diagnose-only path: it fetches the source, runs the static
structural scanner (loop-internal SQL, per-row DML, dynamic SQL, exception in
loop), lists embedded cursor SELECTs, and snapshots key GUCs. It NEVER rewrites,
verifies, or executes the procedure — for verified index/rewrite optimization,
hand off to the proctune skill.

Usage:
    procinfo.py -c <conn> <schema.proc> [--format json]
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import pathlib
import sys
from dataclasses import dataclass
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common.grmp import stale  # noqa: E402
from common import cli  # noqa: E402
from common import proc_locate  # noqa: E402
from common import proc_next_steps  # noqa: E402
from common import proc_runtime  # noqa: E402
from common import proc_runtime_md  # noqa: E402
from common import proc_source  # noqa: E402
from common import procname  # noqa: E402
import procanalyze as pa  # noqa: E402
import render  # noqa: E402


for parent in _HERE.parents:
    if (parent / "common" / "sql.py").exists():
        sys.path.insert(0, str(parent))
        break

# SQL 已迁到 scripts/registry/procinfo/ —— 两条路径共用同一份定义




# Key planner/memory GUCs (same whitelist as the proctune evidence collector).


_RUNTIME_NOTE = ("运行时线索：此刻在执行这个过程的会话、过程里各条语句在语句统计里的累计耗时（取不到时写明原因）。"
                 "出问题那一次各条语句的耗时与执行计划，按下面的下一步查。"
                 "要拿到经验证（cost + 等价 + hypopg 索引）的优化，对同一过程运行 gaussdb-proctune。")


@dataclass(frozen=True)
class GUC:
    name: str
    setting: str
    unit: str


@dataclass(frozen=True)
class EmbeddedStmt:
    line: int
    kind: str
    sql: str


@dataclass(frozen=True)
class ProcEvidence:
    proc: pa.ProcDef
    structure: list
    embedded: list
    runtime_note: str
    gucs: list
    runtime: Optional[proc_runtime.Runtime] = None   # 此刻的会话与语句统计(common/proc_runtime.py)


KEY_GUCS_SCRIPT = "procinfo.key_gucs"
PROC_DEF_SCRIPT = "procinfo.proc_def"
# pg_proc 取不到(对象隔离)时按 ADM_SOURCE 兜底取源码(common/proc_source.py);需执行账号有 ADM_SOURCE 读权限。
SOURCE_ADM_SCRIPT = "procinfo.source_adm"
# 过程找不到时代为排查用的三条脚本(common/proc_locate.py 按前缀拼名;这里写全名是给交付闸门看的——
# 白名单里每条脚本都要能在 skill 源码里按全名搜到):
LOCATE_SCRIPTS = ("procinfo.locate_context", "procinfo.locate_schema", "procinfo.locate_search")


def collect_gucs(runner) -> list[GUC]:
    rows = runner.run(KEY_GUCS_SCRIPT)
    return [GUC(r["name"], r["setting"], r["unit"]) for r in rows]


def fetch_proc_def(runner, qualified: str) -> pa.ProcDef:
    """经统一入口取数。名字支持 schema.package.proc(包内过程);同名过程不止一个时拒绝,不猜
    (common/procname.py)。走中间件还是直连由连接的 driver 决定，这里不感知。

    pg_proc 取不到(对象隔离下联表 0 行)或过程体为空时,按 ADM_SOURCE 兜底(common/proc_source.py);
    出处写进 ProcDef.origin / origin_note,报告里照实标出。"""
    r = proc_source.resolve(runner, PROC_DEF_SCRIPT, SOURCE_ADM_SCRIPT, qualified)
    d = pa.analyze(r.schema, r.name, r.lang, r.body, r.args)
    return dataclasses.replace(d, package=r.package, origin=r.origin, origin_note=r.note, context=r.context)


def proc_collect(runner, qualified: str) -> ProcEvidence:
    proc = fetch_proc_def(runner, qualified)
    embedded = [EmbeddedStmt(line=c.line, kind=f"cursor:{c.name}", sql=c.select_sql)
                for c in pa.extract_cursors(proc.body)]
    return ProcEvidence(
        proc=proc,
        structure=pa.scan_structure(proc.body),
        embedded=embedded,
        runtime_note=_RUNTIME_NOTE,
        gucs=collect_gucs(runner),
        runtime=proc_runtime.collect(runner, proc.schema, getattr(proc, "package", ""), proc.name, proc.body),
    )


# --- report (port of cli/proc.go procCollectReport) --------------------------

def _arg_string(args: list) -> str:
    return ", ".join(f"{a.name} {a.type}" for a in args)


def _source_lines(d: pa.ProcDef) -> list:
    """源码不是照常从 pg_proc 取到的,照实标出出处 —— 读报告的人要知道行号对应哪里、为什么跟 pg_proc 不一样。"""
    if d.origin == "pg_proc" and not d.origin_note:
        return []
    return [f"- Source: `{'ADM_SOURCE' if d.origin == 'adm_source' else d.origin}` — {d.origin_note}"]


def _context_block(d: pa.ProcDef) -> str:
    if not d.context.strip():
        return ""
    return ("\n## Package Declarations\n\n> 包级声明(变量、常量、类型、游标):过程体里引用的包级对象在这里定义,"
            "取自 ADM_SOURCE 的包体。\n\n" + render.code_block("", d.context))


def proc_info_report(pe: ProcEvidence, session: str = "") -> str:
    """session:本次的会话句柄,写进 ## Runtime Attribution 给的下一步命令里(见 common/proc_next_steps.py)。"""
    d = pe.proc
    b = ["# Proc Info（只读诊断）\n\n## Procedure Source\n",
         f"- Name: `{procname.qualified(d.schema, getattr(d, 'package', ''), d.name)}`"
         + ("（包内过程）" if getattr(d, "package", "") else ""),
         f"- Language: `{d.lang}`",
         "- Args: `" + _arg_string(d.args) + "`",
         *_source_lines(d),
         f"- Rollback-safe: {str(d.rollback_safe).lower()}\n"]
    out = ("\n".join(b) + "\n" + (proc_runtime_md.LINE_NO_NOTE + "\n" if d.body.strip() else "")
           + render.code_block("", proc_runtime_md.numbered_source(d.body)) + _context_block(d))
    out += proc_source.empty_body_limits(d.body, getattr(d, "origin_note", ""),
                                         procname.qualified(d.schema, getattr(d, "package", ""), d.name), SOURCE_ADM_SCRIPT)

    out += "\n## Structural Findings\n\n"
    if not pe.structure:
        out += "None.\n"
    else:
        rows = [[f"[H{i + 1}]", str(f.line), f.kind, render.truncate(f.snippet, 80)]
                for i, f in enumerate(pe.structure)]
        out += render.table(["Marker", "Line", "Kind", "Snippet"], rows)

    out += "\n## Embedded Statements\n\n"
    if not pe.embedded:
        out += "None statically extracted.\n"
    else:
        rows = [[str(e.line), e.kind, render.truncate(e.sql, 100)] for e in pe.embedded]
        out += render.table(["Line", "Kind", "SQL"], rows)

    out += "\n## Runtime Attribution\n\n> " + pe.runtime_note + "\n"
    if pe.runtime is not None:
        out += "\n" + proc_runtime_md.markdown(pe.runtime)
    out += proc_next_steps.markdown(session, lock_first=proc_runtime_md.lock_check_due(pe.runtime))

    out += "\n## Key Parameters (GUC)\n\n"
    out += render.table(["NAME", "SETTING", "UNIT"],
                        [[g.name, g.setting, g.unit] for g in pe.gucs])
    return out


def _to_jsonable(pe: ProcEvidence, session: str = "") -> dict:
    p = pe.proc
    return {
        "proc": {"schema": p.schema, "package": getattr(p, "package", ""), "name": p.name, "lang": p.lang,
                 "args": [a.__dict__ for a in p.args], "vars": p.vars,
                 "rollback_safe": p.rollback_safe,
                 "source": {"origin": p.origin, "note": p.origin_note, "package_decls": p.context}},
        "structure": [f.__dict__ for f in pe.structure],
        "embedded": [e.__dict__ for e in pe.embedded],
        "runtime_note": pe.runtime_note,
        "runtime": proc_runtime_md.as_json(pe.runtime) if pe.runtime is not None else None,
        "runtime_next_steps": proc_next_steps.as_json(session, lock_first=proc_runtime_md.lock_check_due(pe.runtime)),
        "gucs": [g.__dict__ for g in pe.gucs],
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="procinfo.py",
        description="Read-only stored-procedure structural diagnostic")
    ap.add_argument("proc", help="schema.proc")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)

    try:
        runner = stale.PartialGuard(access.for_conn(args.conn, timeout=args.timeout), ("procinfo.key_gucs",))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        pe = proc_collect(runner, args.proc)
        if args.format == "json":
            out = json.dumps(_to_jsonable(pe, args.session), ensure_ascii=False, indent=2)
        else:
            out = proc_info_report(pe, args.session)
        print(runner.annotate(out, args.format), end="\n" if args.format == "json" else "")
        return 0
    except stale.StaleScriptError as exc:
        print(stale.unavailable(exc, args.format))
        return 1
    except proc_source.TooLong as exc:
        # 源码超长:讲清做不到的原因、请 DBA 提供源码(stdout,模型原样转达;2026-11-30 口径)
        print(proc_source.too_long_report(exc), end="")
        return 1
    except procname.NotFound as exc:
        # 找不到不再只是一句 error:代为排查连的库 / 权限 / 本身在不在,给用户问题清单(stdout,模型原样转达)。
        print(proc_locate.report(runner, "procinfo", exc, fmt=args.format), end="")
        return 1
    except (ValueError, KeyError, common.DBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:          # 渲染/协议层的失败也要清楚报出来
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
