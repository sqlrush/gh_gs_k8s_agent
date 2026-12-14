#!/usr/bin/env python3
"""wdr — read-only OpenGauss/GaussDB WDR snapshot interpretation.

Port of internal/probe/wdr/* + internal/cli/wdr.go. Three subcommands:

  snaps      list WDR snapshots + preflight enable_wdr_snapshot (read-only)
  collect    self-compute snapshot-delta evidence across 7 dimensions +
             deterministic findings; best-effort留底 native generate_wdr_report
  render     no-DB: render the final report from evidence JSON + LLM interp JSON,
             after a mechanical anchoring recheck of the interp vs the evidence

NEVER creates snapshots, NEVER executes changes.

Usage:
    wdr.py snaps    -c <conn> [--limit 20] [--from 'YYYY-MM-DD HH:MM' [--to 'YYYY-MM-DD HH:MM']]
    wdr.py collect  -c <conn> --begin <id> --end <id> [--top 10] [--scope node|cluster] [--format json]
                    [--save-evidence <path>]
    wdr.py render   --evidence <collect 给的路径> --interp - [--format md|ansi] <<'JSON'
    {…判断…}
    JSON

2026-12-01 v1.5.5(试跑发现):生产容器禁止 shell 重定向写文件、禁止 write 工具。collect 自己把证据包
存盘(wdr_store.py)并在「给智能体的下一步」区块里给出 render 的确切命令;判断从标准输入读(`--interp -`,
加引号的 heredoc)。老写法 `--evidence ev.json --interp interp.json` 照样能用。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import sys
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import dbclock  # noqa: E402
from common import reports  # noqa: E402
from collectors import collect_evidence  # noqa: E402
from interp import load_evidence, load_interp  # noqa: E402
from finalreport import render_report  # noqa: E402
import followup  # noqa: E402
from model import DIM_TOPSQL, Options  # noqa: E402
from report import ranking_next_step, render_evidence, render_evidence_json, render_sql_ranking  # noqa: E402
from snaps import InstanceUnavailable, snaps as run_snaps  # noqa: E402
from thresholds import default_thresholds  # noqa: E402
import wdr_degrade  # noqa: E402
import wdr_store  # noqa: E402
import wdr_topsql  # noqa: E402

# 给模型的 render 命令里写的脚本路径:按调用时的路径写(不解析符号链接)—— 命令白名单只放行运行时那份技能目录
SCRIPT_PATH = os.path.abspath(__file__)


def _all_down(text: str) -> int:
    """一项都没查到(2026-12-01 v1.5.5 缺陷 B):实例级一句话进 stdout,「给智能体的下一步」只说别重试、照那句回答。
    退出码 0 —— 这是查明了的结论,不是脚本出错;报错退出模型会一遍遍重试、去翻源码。"""
    print(text, end="")
    sys.stdout.flush()
    print(followup.all_down_block(), end="", file=sys.stderr)
    return 0


def _cmd_snaps(args) -> int:
    try:
        runner = access.for_conn(args.conn, timeout=args.timeout)
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        print(run_snaps(runner, args.limit, args.t_from, args.t_to), end="")
        return 0
    except InstanceUnavailable as exc:
        return _all_down(exc.text)
    except common.DBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _cmd_collect(args) -> int:
    if args.begin <= 0 or args.end <= 0 or args.end <= args.begin:
        print(f"error: --begin/--end required with end>begin (run: wdr.py snaps -c {args.conn})",
              file=sys.stderr)
        return 1
    try:
        runner = access.for_conn(args.conn, timeout=args.timeout)
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        opt = Options(begin=args.begin, end=args.end, scope=args.scope, node=args.node,
                      top=args.top, focus=args.focus or "",
                      save_html=args.save_html or default_native_path(common.config.resolved_name(args.conn)),
                      thresholds=default_thresholds())
        ev = collect_evidence(runner, opt)
        ev.conn = common.config.resolved_name(args.conn)
        if args.format == "json":
            print(render_evidence_json(ev))
        elif args.focus == "top-sql":
            print(render_sql_ranking(ev), end="")
        else:
            print(render_evidence(ev, compact=not args.full), end="")
        # 2026-12-01 v1.5.5(N7):后面几行都走 stderr,「给智能体的下一步」区块要在输出最后。stdout 接到管道时
        # 有缓冲、stderr 没有 —— 不先冲掉,合并输出里那个区块会跑到证据包前面去。
        sys.stdout.flush()
        return _finish_collection(args, ev)
    except common.DBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _finish_collection(args, ev) -> int:
    focused = args.focus == "top-sql"
    if wdr_degrade.nothing_collected(ev.dims):
        # 一维都没取到:证据包里只有实例级一句话,不存档、不存证据、不发下一步检查(2026-12-01 v1.5.5 缺陷 B)
        if focused:
            print(ranking_next_step(ev), file=sys.stderr)
        else:
            print(followup.all_down_block(), end="", file=sys.stderr)
        return 0
    # 证据包自己存盘,render 按路径读 —— 模型不用重定向写文件(2026-12-01 v1.5.5 缺陷 A,见 wdr_store.py)
    evidence_path, save_error = wdr_store.save(ev.to_dict(), ev.conn, args.begin, args.end, args.save_evidence)
    # 存档在输出之后:大盘读 latest.json 与上一份做窗口对比;失败只 warn
    saved = reports.archive("wdr", _archive_payload(ev, args.save_html), instance=ev.conn)
    # 链接直接筛在**本次分析的窗口**上:用户说「生成这段时间的报告」时,
    # 点开就该是那一段,而不是全部历史再让他自己去顶栏选一次。
    # 快照时间形如 `2026-10-17 10:46:29`,大盘的时间段参数要 `2026-10-17T10:46`。
    reports.announce("wdr", saved, ev.conn, span=_dash_span(ev.window))
    if focused:
        if save_error:
            print(save_error, file=sys.stderr)
        print(ranking_next_step(ev), file=sys.stderr)
        return 0
    overview = args.focus == "overview"
    final = followup.render_step(SCRIPT_PATH, evidence_path, save_error, findings=ev.findings, overview=overview)
    _announce_followup(ev, final, session_handle=args.session, overview=overview, now=db_now(args.conn))
    return 0


def db_now(conn_name: str = ""):
    """判断快照新不新鲜用的「此刻」:库的钟点(登录时记下的偏移,common/dbclock,不新增中间件调用)。

    快照时刻是库的钟点,原先拿容器本机时间去减:库钟比容器慢时把刚打的快照判成旧的、撤掉只反映此刻的检查;
    库钟比容器快时算出负数被截成 0,隔了几小时的窗口也当成刚结束。没记下偏移时返回 None,退回本机时钟(原做法)。
    """
    try:
        instance = common.config.resolve(conn_name)
    except (common.ConfigError, OSError, ValueError):
        instance = None
    at, basis = dbclock.db_now(instance)
    return at if basis == dbclock.LABEL_DB else None


def _cmd_render(args) -> int:
    if not args.evidence or not args.interp:
        print("error: --evidence 与 --interp 均必填:--evidence 用 collect 在「给智能体的下一步」里给的路径,"
              "判断用 --interp - 从标准输入给(<<'JSON' … JSON)", file=sys.stderr)
        return 1
    try:
        ev = load_evidence(args.evidence)
        if getattr(args, "session", "") and common.config.resolved_name("") != ev.conn:
            raise ValueError("所选会话与 WDR 证据属于不同连接")
        in_ = load_interp(args.interp)       # `-` = 标准输入(主流程);文件路径照样能用(老流程)
        report = render_report(
            ev, in_, fmt=args.format, no_color=args.no_color,
            compact_appendix=getattr(args, "compact_appendix", False),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.out:
        try:
            pathlib.Path(args.out).write_text(report, encoding="utf-8")
        except OSError as exc:
            print(f"error: 写报告文件失败：{exc}", file=sys.stderr)
            return 1
        print(f"report written to {args.out}", file=sys.stderr)
        return 0
    print(report, end="")
    return 0


def _archive_payload(ev, explicit_path: str) -> dict:
    """给大盘存档的那份。显式 --save-html 时原生报告落在用户指定处(常是 /tmp),大盘的
    「下载 HTML →」按文件名去报告目录找会 404 —— 所以在报告目录里再留一份副本,存档指向它。
    屏幕上的输出不动:用户要的那个路径照样是他要的。复制失败只影响大盘那个链接,不报错。"""
    d = ev.to_dict()
    src = ev.native.saved_path
    if not (explicit_path and ev.native.generated and src):
        return d
    dst = default_native_path(ev.conn)
    if not dst:
        return d
    try:
        shutil.copyfile(src, dst)
    except OSError:
        d["native"].pop("saved_path", None)      # 宁可大盘不给链接,也不给一个 404 的链接
        return d
    d["native"]["saved_path"] = dst
    return d


def default_native_path(instance: str, now: Optional[str] = None) -> str:
    """原生 WDR 报告的默认落点:本人 reports/wdr/<实例键>/<ts>.native.html,大盘上「下载 HTML →」
    链接的就是 /reports/wdr/<实例键>/<文件名>。没设 GSDB_REPORTS_DIR 时返回空串 —— 与现在一样
    不落盘。目录在这里先建好:native.py 落盘失败只会把失败写进 note,不会自己建目录。"""
    base = reports.reports_dir()
    if base is None:
        return ""
    d = base / "wdr" / reports.instance_key(instance)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return ""
    return str(d / (reports.utc_stamp(now) + ".native.html"))


def _announce_followup(ev, final: str = "", session_handle: str = "", *, overview=False, now=None) -> None:
    """在**标准错误**给出「## 给智能体的下一步（不转述给用户）」区块,放在整个输出的最后(2026-12-01 v1.5.5 N7)。

    为什么走标准错误、而不是写进报告:见 `followup.py` 的模块说明。一句话是 ——
    报告是给用户看的最终输出,把 `python3 …/explain.py --sql-id 123` 写进去,
    用户拿到的是一行命令而不是执行计划,而模型渲染完报告就收工了,那条命令也不会被执行。
    这里在 collect 阶段就交代清楚,模型还没写 interp.json,正好拿去跑、把结论写进来。
    `--format json` 时 stdout 是 render 要读回的证据包,区块也不能进 stdout。
    """
    stale = followup.staleness_s(getattr(ev.window, "end_ts", ""), now)    # now:库的钟点,见 db_now
    fresh = stale is not None and stale <= followup.STALE_AFTER_S
    top = next((d for d in (ev.dims or []) if d.dimension == DIM_TOPSQL), None)
    steps = followup.plan(ev.findings, ev.window,
                          top_sql_headers=getattr(top, "headers", []) if top else [],
                          top_sql_rows=getattr(top, "rows", []) if top else [],
                          fresh=fresh)
    # Top SQL 表里文本被截断的:先弄清这条 SQL 做什么,再去看计划(2026-12-01 v1.5.6,试跑发现)
    cuts = wdr_topsql.cut_texts(getattr(top, "rows", []) if top else [], getattr(ev, "sql_texts", {}) or {})
    fetch_steps, cut_notes = followup.fulltext_items(cuts)
    # 概览依据快照回答整个窗口的负载和风险，当前膨胀或锁链证实不了历史归因。
    # DB time 判定为全体一起变慢时,两窗口等待事件对比那一步排第一(2026-12-09,见 followup._broad_step)
    all_steps = fetch_steps if overview else followup.ordered(fetch_steps, steps)
    # api 模式的句柄直接填进命令,模型照抄也能跑(2026-12-09)
    all_steps = followup.with_session(all_steps, session_handle)
    plan = followup.build_wdr_dispatch_plan(all_steps, session_handle=session_handle)
    dispatch_hint = ""
    if plan.mode == "fanout" and len(plan.branches) >= 2:
        dispatch_hint = (
            "调度计划：mode=fanout（并行上限 %d，可一步并发派发 gsdb-worker 子代理执行上述 %d 个独立查证分支，每支返回 ≤1 KB JSON）"
            % (plan.max_parallel, len(plan.branches))
        )
        from common.triage.dispatch import branch_command
        dispatch_hint += "\n" + "\n".join(branch_command(br, plan) for br in plan.branches)
    text = followup.render_plan(all_steps, stale,
                                manual=followup.manual_notes(ev.findings),
                                look=cut_notes + followup.look_instead_notes(ev.findings),
                                final=("\n".join(x for x in (dispatch_hint, final) if x)))
    if text:
        print(text, end="", file=sys.stderr)


def _dash_span(w) -> tuple:
    """快照窗口 → 大盘时间段参数。取不到就返回空,announce 会照常只给普通链接。

    大盘的 WDR 页按**快照时间**筛(lib/range.js),所以这里给的就是窗口两端的快照时间;
    为了把边界上的那一份也包含进去,两头各放宽一分钟 —— 不放宽的话,窗口起点正好等于
    筛选起点时,浮点/秒级取整偶尔会把这一份自己筛掉。
    """
    import datetime as _dt

    def fmt(ts, delta):
        # 快照时间**两种长度都会出现**:`2026-10-17 10:46:29` 与 `2026-10-17 10:46`
        # (wdr.window 这条脚本按分钟给)。只认带秒的那种会一个都解析不出来、
        # 链接静默地不带时间段 —— 第一版就是这样,日志里什么都看不到。
        t = str(ts or "").strip()
        for pat, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
            if len(t) < n:
                continue
            try:
                d = _dt.datetime.strptime(t[:n], pat) + _dt.timedelta(minutes=delta)
                return d.strftime("%Y-%m-%dT%H:%M")
            except ValueError:
                continue
        return ""
    a, b = fmt(getattr(w, "begin_ts", ""), -1), fmt(getattr(w, "end_ts", ""), 1)
    return (a, b) if a and b else ()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="wdr.py",
                                 description="Read-only WDR snapshot interpretation")
    sub = ap.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("snaps", help="list WDR snapshots + preflight")
    ps.add_argument("-c", "--conn", default="")
    cli.add_session_arg(ps)
    ps.add_argument("--limit", type=int, default=20, help="列出最近 N 个快照")
    ps.add_argument("--from", dest="t_from", default="", metavar="'YYYY-MM-DD HH:MM'",
                    help="按时间段找窗口:开始时间(数据库所在时区)")
    ps.add_argument("--to", dest="t_to", default="", metavar="'YYYY-MM-DD HH:MM'",
                    help="按时间段找窗口:结束时间;不给 = 到最新快照")
    ps.add_argument("--timeout", type=int, default=None)

    pc = sub.add_parser("collect", help="collect snapshot-delta evidence + findings")
    pc.add_argument("-c", "--conn", default="")
    cli.add_session_arg(pc)
    pc.add_argument("--begin", type=int, default=0, help="begin snapshot id (required)")
    pc.add_argument("--end", type=int, default=0, help="end snapshot id (required, > begin)")
    pc.add_argument("--scope", default="node", help="cluster | node")
    pc.add_argument("--node", default="", help="node name (empty → auto-detect)")
    pc.add_argument("--top", type=int, default=10, help="各 Top 列表条数")
    pc.add_argument("--save-html", dest="save_html", default="",
                    help="落盘原生 WDR 原文到此路径（审计，默认不落）")
    pc.add_argument("--save-evidence", dest="save_evidence", default="",
                    help="证据包存到这个路径(默认自动存到状态目录的 wdr-evidence/ 下,路径在「给智能体的下一步」里给出)")
    pc.add_argument("--format", choices=["markdown", "json"], default="markdown")
    pc.add_argument("--full", action="store_true", help="输出全部维度完整表格（不精简无异常噪声表）")
    pc.add_argument("--focus", choices=["top-sql", "overview"], help="生成 SQL 排名或窗口负载与风险概览，完整采集按同一窗口归档")
    pc.add_argument("--timeout", type=int, default=None)

    pr = sub.add_parser("render", help="render final report from evidence + interp (no DB)")
    cli.add_session_arg(pr)
    pr.add_argument("--evidence", default="", help="证据包路径:collect 自动存的那份(路径见它的「给智能体的下一步」)")
    pr.add_argument("--interp", default="",
                    help="判断(interp JSON):`-` 从标准输入读(用 <<'JSON' … JSON 传,主流程);也可以是文件路径(老流程)")
    pr.add_argument("--format", choices=["md", "ansi", "overview"], default="md")
    pr.add_argument("--no-color", dest="no_color", action="store_true", help="ansi 模式去掉颜色")
    pr.add_argument("--compact-appendix", dest="compact_appendix", action="store_true",
                    help="大体积全景附录落盘为 .md 文件,正文仅留摘要与路径")
    pr.add_argument("--out", default="", help="落盘到文件（默认打印到 stdout）")

    args = ap.parse_args(argv)

    cli.apply_session_arg(args)
    if args.cmd == "snaps":
        return _cmd_snaps(args)
    if args.cmd == "collect":
        return _cmd_collect(args)
    return _cmd_render(args)


if __name__ == "__main__":
    raise SystemExit(main())
