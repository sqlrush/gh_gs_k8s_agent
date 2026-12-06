#!/usr/bin/env python3
"""gaussdb-changes — 实例近期变更追溯(DDL / 统计与回收 / GUC 差异 / 重启重置)。

只读。默认输出概要(≤1.5 KB),支持 --detail 展开明细与 --format json 输出结构化结果。
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Optional, Sequence

_HERE = pathlib.Path(__file__).resolve()
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common import access, cli, config  # noqa: E402
from common.config import ConfigError  # noqa: E402
from common.env_profile import instance_key_for, load_profile  # noqa: E402
from common.env_profile.store import is_expired, public_environment  # noqa: E402
from common.triage.changes import collect_changes, render_changes_markdown  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="查询数据库近期 DDL、统计信息更新、参数差异与重启时间(只读)")
    p.add_argument("-c", "--conn", default=None, help="连接名(登录之后可省略)")
    cli.add_session_arg(p)
    p.add_argument("--hours", type=int, default=24, help="回溯小时数(默认 24)")
    p.add_argument("--limit", type=int, default=50, help="单类变更最大返回条数(默认 50)")
    p.add_argument("--begin-snap", type=int, default=None, help="WDR 起始快照编号(用于 GUC 参数对比)")
    p.add_argument("--end-snap", type=int, default=None, help="WDR 结束快照编号(用于 GUC 参数对比)")
    p.add_argument("--detail", action="store_true", help="输出完整变更明细(默认输出 ≤1.5 KB 概要)")
    p.add_argument("--format", choices=("md", "json"), default="md", help="输出格式(默认 md)")
    p.add_argument("--timeout", type=float, default=None, help="单项查询超时秒数(默认 10)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cli.apply_session_arg(args)
    try:
        conn = config.resolve(args.conn)
        runner = access.runner_for(conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    report = collect_changes(
        runner,
        hours=max(1, int(args.hours)),
        limit=max(1, int(args.limit)),
        begin_snap=args.begin_snap,
        end_snap=args.end_snap,
        timeout_s=max(1.0, float(args.timeout if args.timeout is not None else 10.0)),
    )
    key = instance_key_for(conn)
    profile = load_profile(key)
    environment = public_environment(profile.summary_line, key, os.environ.get("GSDB_ENV_QUESTION", "")) if (
        profile and profile.instance_key == key and not is_expired(profile)) else {}
    if args.format == "json":
        print(json.dumps({**({"environment": environment["sentence"]} if environment else {}), **report.to_dict()},
                         ensure_ascii=False, indent=2))
    else:
        print(render_changes_markdown(report, detail=args.detail, environment=environment.get("sentence", "")), end="")
    call = os.environ.get("GSDB_RENDER_CALL")
    if call and environment:
        print("GSDB_CHANGES_ENV " + json.dumps({"call": call, "environment": environment}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
