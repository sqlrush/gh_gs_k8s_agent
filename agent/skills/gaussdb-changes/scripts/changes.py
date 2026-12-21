#!/usr/bin/env python3
"""gaussdb-changes — 实例近期变更追溯(DDL / 统计与回收 / GUC 差异 / 重启重置)。

只读。默认输出概要(≤1.5 KB),支持 --detail 展开明细与 --format json 输出结构化结果。
"""
from __future__ import annotations

import argparse
import dataclasses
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

from common import access, change_hints, cli, config, stats_trace, windata  # noqa: E402
from common.config import ConfigError  # noqa: E402
from common.env_profile import instance_key_for, load_profile  # noqa: E402
from common.env_profile.store import is_expired, public_environment  # noqa: E402
from common.triage import guc_narrow  # noqa: E402
from common.triage.changes import auto_diff_range, collect_changes, render_changes_markdown  # noqa: E402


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


def _with_table_stats(runner, report):
    """统计 / 回收更新的表补上统计行数与页数(common/stats_trace.py);取不到写进降级项,原行照旧。"""
    if not report.stats_items:
        return report
    rows, reason = stats_trace.enrich(runner, report.stats_items)
    skipped = report.skipped_items + (("统计行数与页数没取到(%s)" % reason,) if reason else ())
    return dataclasses.replace(report, stats_items=rows, skipped_items=skipped)


def _narrowed(runner, points, begin, end, report):
    """参数差异缩到相邻两次快照(v1.7.3 rc10,common/triage/guc_narrow.py):所比的两次快照之间还有别的快照时逐段比对,
    每行带上自己的 snapshots;整段的 config_diff_snapshots 照旧。没有参数差异时不多查。"""
    if not report.config_diffs:
        return report
    return dataclasses.replace(report, config_diffs=guc_narrow.narrow(runner, points, begin, end, report.config_diffs))


def _diff_range(args, points):
    """GUC 差异比哪两次快照:给了 --begin-snap/--end-snap 用给的;都没给时按回溯小时数自动取(v1.7.3 rc5,
    auto_diff_range),第三项标明是自动取的。"""
    if args.begin_snap is not None or args.end_snap is not None:
        return args.begin_snap, args.end_snap, False
    auto = auto_diff_range(points, max(1, int(args.hours)))
    return (auto[0], auto[1], True) if auto else (None, None, False)


def _diff_snapshots(points, begin, end, auto=False) -> dict:
    """GUC 差异所比的两次快照:编号与时刻(数据库时钟,取自 WDR 快照列表)。参数是在这两个时刻之间改的,
    参数变更作根因时据此对时间。没给快照或不成区间时为空;取不到时刻只给编号。"""
    if begin is None or end is None or int(begin) >= int(end):
        return {}
    at = {p.ref: p.at.strftime("%Y-%m-%d %H:%M:%S") for p in points}
    return {"begin_snap": int(begin), "end_snap": int(end), "begin_at": at.get(int(begin), ""),
            "end_at": at.get(int(end), ""), **({"auto": True} if auto else {})}


AUTO_NOTE = "（没指定快照，自动取最近一次与回溯窗口起点前最近的一次）"


def _snapshot_line(snaps: dict) -> str:
    if not snaps:
        return ""
    when = ("（%s → %s）" % (snaps["begin_at"], snaps["end_at"])) if snaps["begin_at"] and snaps["end_at"] else ""
    return "- GUC 参数差异比的是 WDR 快照 %s → %s%s%s：参数是在这两次快照之间改的。\n" % (
        snaps["begin_snap"], snaps["end_snap"], when, AUTO_NOTE if snaps.get("auto") else "")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cli.apply_session_arg(args)
    try:
        conn = config.resolve(args.conn)
        runner = access.runner_for(conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    points = windata.snapshot_points(runner)
    begin_snap, end_snap, auto = _diff_range(args, points)
    report = collect_changes(
        runner,
        hours=max(1, int(args.hours)),
        limit=max(1, int(args.limit)),
        begin_snap=begin_snap,
        end_snap=end_snap,
        timeout_s=max(1.0, float(args.timeout if args.timeout is not None else 10.0)),
    )
    report = _narrowed(runner, points, begin_snap, end_snap, _with_table_stats(runner, report))
    key = instance_key_for(conn)
    profile = load_profile(key)
    environment = public_environment(profile.summary_line, key, os.environ.get("GSDB_ENV_QUESTION", "")) if (
        profile and profile.instance_key == key and not is_expired(profile)) else {}
    usage, why = change_hints.index_usage(runner, report.ddl_items)
    snaps = _diff_snapshots(points, begin_snap, end_snap, auto)
    if args.format == "json":
        print(json.dumps({**({"environment": environment["sentence"]} if environment else {}), **report.to_dict(),
                          **({"config_diff_snapshots": snaps} if snaps else {}),
                          "new_index_scans": usage, **({"new_index_scans_unavailable": why} if why else {}),
                          "hints": change_hints.as_json(report.ddl_items, usage)},
                         ensure_ascii=False, indent=2))
    else:
        print(render_changes_markdown(report, detail=args.detail, environment=environment.get("sentence", "")), end="")
        print(_snapshot_line(snaps) + "".join(line + "\n" for line in guc_narrow.lines(report.config_diffs)), end="")
        print(("- " + stats_trace.LEGEND + "\n" if report.stats_items else "")
              + change_hints.markdown(report.ddl_items, usage)
              + ("- 新建索引的扫描次数没取到(%s)。\n" % why if why else ""), end="")
    call = os.environ.get("GSDB_RENDER_CALL")
    if call and environment:
        print("GSDB_CHANGES_ENV " + json.dumps({"call": call, "environment": environment}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
