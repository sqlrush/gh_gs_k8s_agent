#!/usr/bin/env python3
"""gaussdb-whitelist — GRMP 白名单取数与 SQL 申请(只读)。

子命令:search(按需求与草稿找候选)/ show(看一条候选的结构)/ run(按编号执行 + 本地再加工)/
propose(白名单里没有时提交申请)/ proposals(运维:列出或导出申请)/ doctor(部署自检)。
退出码:0 成功;2 用法或参数错误(没有发出请求);3 拒绝(不可执行、只读判定不过、预算用完、开关关闭、申请检查不过);
1 中间件或其他错误。条目的 SQL 正文不出现在任何输出里。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import traceback
from typing import Any, Dict, Optional, Sequence

_HERE = pathlib.Path(__file__).resolve()
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common import access, cli  # noqa: E402
from common.config import ConfigError  # noqa: E402
from common.grmp.errors import GrmpError, QueryError  # noqa: E402
from common.wl import budget, render  # noqa: E402
from common.wl import settings as wlsettings  # noqa: E402
from common.wl.cmds import (Refused, Usage, cmd_doctor, cmd_proposals, cmd_propose, cmd_run,  # noqa: E402
                            cmd_search, cmd_show)


def _add_common(p: argparse.ArgumentParser) -> None:
    cli.add_session_arg(p)
    p.add_argument("--format", choices=("md", "json"), default="md", help="输出格式(默认 md)")


def _add_sql(p: argparse.ArgumentParser, flag: str, required: bool, what: str) -> None:
    g = p.add_mutually_exclusive_group(required=required)
    g.add_argument("--%s" % flag, default=None, help="%s(一行写完时用)" % what)
    g.add_argument("--%s-stdin" % flag, action="store_true", help="%s从标准输入读(多行用 heredoc)" % what)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="whitelist.py", description="GRMP 白名单取数与 SQL 申请(只读)")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("search", help="按需求与 SQL 草稿在白名单里找候选")
    _add_common(s)
    s.add_argument("--need", required=True, help="一句话:要什么数据、用来判断什么")
    _add_sql(s, "sql", False, "想要的 SQL 草稿")
    s.add_argument("--top", type=int, default=5, help="最多列几个候选(默认 5,上限 10)")
    s.add_argument("--refresh", action="store_true", help="先重拉白名单清单")
    s.add_argument("--ledger", default="", help="证据台账(只用于按问题计次数)")
    s = sub.add_parser("show", help="看一条候选的结构(不含正文)")
    _add_common(s)
    s.add_argument("--id", required=True, help="条目编号")
    s.add_argument("--ledger", default="", help="巡检本轮台账，查看计入检索次数")
    s = sub.add_parser("run", help="按编号执行,可带本地再加工")
    _add_common(s)
    s.add_argument("--id", required=True, help="条目编号")
    s.add_argument("--param", action="extend", nargs="+", default=[], metavar="名=值",
                   help="参数(可多次,或一次跟几个);dbName 自动带")
    _add_sql(s, "local-sql", False, "本地 SQL(SQLite 语法,表名 t)")
    s.add_argument("--max-rows", type=int, default=None, help="进入本地加工的行数上限(默认取部署配置)")
    s.add_argument("--fresh", action="store_true",
                   help="重新取数(默认 10 分钟内同一条目、同样参数复用上次取回的行,不再请求、不占执行次数)")
    s.add_argument("--ledger", default="", help="证据台账(只用于按问题计次数,不影响执行)")
    s = sub.add_parser("propose", help="白名单里没有时提交 SQL 申请")
    _add_common(s)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--sql", default=None, help="申请的只读 SQL({{参数名}} 为参数,一行写完时用)")
    g.add_argument("--sql-stdin", action="store_true", help="申请的 SQL 从标准输入读(<<'SQL' 输入块)")
    g.add_argument("--json-stdin", action="store_true",
                   help="整份申请从标准输入读一个 JSON(<<'JSON' 输入块):sql、purpose、gap、decides、impact、params、exec_db、columns_checked;"
                        "说明长、含斜杠或引号时用它,命令行只剩 --session / --ledger")
    for name, what in (("purpose", "这条 SQL 能拿到什么"), ("gap", "现在缺什么"), ("decides", "拿到后怎么判断(引用输出列名)"),
                       ("impact", "对结论的影响")):
        s.add_argument("--%s" % name, default="", help=what)
    s.add_argument("--param", action="extend", nargs="+", default=[], metavar="名:类型:说明:示例",
                   help="参数(可多次,或一次跟几个)")
    s.add_argument("--remedy", default="", help="可选:判读确认后由 DBA 经审批人工执行的一条处置语句"
                   "(只收授权、推进序列、启停触发器、重建或新建索引;没有合适的就不填)")
    s.add_argument("--exec-db", choices=("postgres", "business"), default=None, help="执行库(默认按数据来源推断)")
    s.add_argument("--columns-checked", action="store_true",
                   help="声明 SQL 里本地列字典查不到的列确实存在:只有这一列在本轮技能输出或白名单结果里出现过、"
                        "或 GaussDB 文档明确有时才加;预检没做成时申请区块写「列名由提交方声明」并记进台账,"
                        "预检报列不存在时照样退回")
    s.add_argument("--ledger", default="", help="证据台账:申请编号记进待补证据")
    s = sub.add_parser("proposals", help="运维:列出或导出申请清单(不要求会话)")
    _add_common(s)
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true", help="列出申请")
    g.add_argument("--export", choices=("dml",), help="导出登记语句")
    s.add_argument("--ids", default="", help="只导出这些编号(逗号分隔)")
    s = sub.add_parser("doctor", help="部署自检:白名单规模、正文可见性、可执行条目数")
    _add_common(s)
    s.add_argument("--refresh", action="store_true", help="先重拉白名单清单")
    return p


def _emit(args: argparse.Namespace, out: Dict[str, Any], md: str) -> None:
    if getattr(args, "format", "md") == "json":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(md, end="" if md.endswith("\n") else "\n")


def _fail(args: argparse.Namespace, code: int, message: str, problems: Sequence[str] = (),
          extra: Optional[Dict[str, Any]] = None) -> int:
    payload = {"error": message, "problems": list(problems), **(extra or {})}
    if getattr(args, "format", "md") == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render.error(message, problems), end="", file=sys.stderr)
    return code


HANDLERS = {"search": cmd_search, "show": cmd_show, "run": cmd_run, "propose": cmd_propose,
            "proposals": cmd_proposals, "doctor": cmd_doctor}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return 2
    settings = wlsettings.load()
    for warning in settings.warnings:
        print("注意：%s" % warning, file=sys.stderr)
    refusal = settings.refusal(args.cmd)
    if refusal:
        return _fail(args, 3, refusal)
    if args.cmd != "proposals":
        cli.apply_session_arg(args)
    try:
        out, md, code = HANDLERS[args.cmd](args, settings)
    except Usage as exc:
        return _fail(args, 2, exc.message, exc.problems)
    except (Refused, budget.BudgetExceeded) as exc:
        return _fail(args, 3, getattr(exc, "message", str(exc)), getattr(exc, "problems", ()),
                     getattr(exc, "extra", None))
    except (ConfigError, access.AccessError) as exc:
        return _fail(args, 2, str(exc))
    except (GrmpError, QueryError) as exc:
        return _fail(args, 1, "中间件调用失败：%s" % exc)
    except Exception as exc:  # noqa: BLE001 —— 意料之外的错误:退出码 1,原因写清,调用栈进 stderr
        traceback.print_exc(file=sys.stderr)
        return _fail(args, 1, "内部错误：%s: %s" % (type(exc).__name__, exc))
    _emit(args, out, md)
    return code


if __name__ == "__main__":
    sys.exit(main())
