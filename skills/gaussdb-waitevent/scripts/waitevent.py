#!/usr/bin/env python3
"""waitevent — 多窗口 DB time 分解 + 等待事件下钻（OpenGauss/GaussDB，只读）。

回答"最近几个采样窗口里 DB time 都花到哪了"：合并两个数据源——
`waitevent.instance_time`（`snap_global_instance_time` 十项时间模型的
窗口增量）与 `waitevent.events`（`snap_global_wait_events` 下钻到
event 级的窗口增量，时间模型里没有"锁"，这部分只能从这里补）。

**渲染上的核心约束：DB time 九项一律平铺，不画包含树。**
`tools/probe_dbtime_containment.py` 实测过：EXECUTION_TIME+PARSE_TIME+
PLAN_TIME+REWRITE_TIME<=DB_TIME 在 5 个窗口全部成立，但 CPU_TIME+
DATA_IO_TIME+NET_SEND_TIME<=EXECUTION_TIME 在全部 5 个窗口都不成立（超出
15%~24%）。一真一假时画树最危险——树暗示"总量减子项=剩余"，读者会去做
这个减法，在不成立的那一半上得到负数或无意义的数字，且没有任何报错提示。
所以 `dbtime.breakdown()` 把九项平铺返回，这里渲染成一张单层表格（没有
标题嵌套、没有缩进层级），并把 `Breakdown.note` 原样带进输出，提示读者
不要在项之间相加或相减。

**跨实例重启的窗口只报"数据不可用"，不算、不列任何百分比。**
`waitevent.instance_time` 的增量能算出负数，重启一眼可见；但
`waitevent.events` 继承自 `wdr.waits` 的 `HAVING SUM(e.wt-b.wt) > 0`，
重启窗口里这个谓词会把负增量行悄悄过滤掉——那一侧只是"行变少了"，看不出
重启。所以本模块对重启窗口**整节跳过等待事件**，不把"行变少"渲染成
"没有等待"。

Usage:
    waitevent.py -c <conn> [--snapshots 6] [--begin ID --end ID] [--format json] [--timeout N]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import dataclass, field
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

for parent in _HERE.parents:
    if (parent / "common" / "sql.py").exists():
        sys.path.insert(0, str(parent))
        break

# SQL 已迁到 scripts/registry/waitevent/*.yaml —— 两条路径共用同一份定义

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import kbsection  # noqa: E402
from common.finding import findings_to_json  # noqa: E402
from common.grmp import stale  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_int  # noqa: E402

import baseline  # noqa: E402
import dbtime  # noqa: E402
import eventstats  # noqa: E402
import parseplan  # noqa: E402
import rangesum  # noqa: E402
import readio  # noqa: E402
import render  # noqa: E402
import snaplist  # noqa: E402

SKILL = "gaussdb-waitevent"
DEFAULT_SNAPSHOTS = 6

SNAPSHOTS_SCRIPT = snaplist.SNAPSHOTS_SCRIPT   # 复用 wdr 的，不新写
WINDOW_SCRIPT = "wdr.window"             # 复用
TIME_SCRIPT = "waitevent.instance_time"  # 本 skill 新增
EVENTS_SCRIPT = "waitevent.events"       # 本 skill 新增

EVENTS_TOP = 20


@dataclass(frozen=True)
class Window:
    begin: int
    end: int
    label: str
    breakdown: object          # dbtime.Breakdown
    events: list
    seconds: Optional[float] = None    # 窗口时长;取不到时 None(不做空闲判断,不猜)
    findings: tuple = ()               # 本窗口的发现(时间模型 + 解析 / 计划),渲染与汇总共用这一份
    partial: Optional[dict] = None


@dataclass(frozen=True)
class WaitReport:
    windows: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    plan: object = None                # snaplist.Plan:窗口怎么划的(区间截断说明在这里)
    baseline: object = None            # baseline.Baseline:最近窗口与昨天同一时段;不比时 None


def _plan(runner, snapshots: int, begin: int, end: int, compare_yesterday: bool) -> tuple:
    """返回 (snaplist.Plan, 快照列表)。只有区间跨多个快照或要和昨天比时才列快照。"""
    if begin and end:
        if int(end) - int(begin) == 1 and not compare_yesterday:
            return snaplist.Plan(pairs=((int(begin), int(end)),), ranged=True), ()
        try:
            snaps = snaplist.list_snapshots(runner, snaplist.SCAN_LIMIT)
        except stale.StaleScriptError:
            if int(end) - int(begin) != 1:
                raise
            return snaplist.Plan(pairs=((int(begin), int(end)),), ranged=True), ()
        return snaplist.range_plan(snaps, int(begin), int(end)), snaps
    limit = max(int(snapshots), snaplist.SCAN_LIMIT) if compare_yesterday else int(snapshots)
    snaps = snaplist.list_snapshots(runner, limit)
    return snaplist.recent_plan(snaps, snapshots), snaps


def _one_window(runner, b: int, e: int, prev: Optional[Window]) -> Window:
    """取一个窗口的时间模型与等待事件,逐项判定。prev 是时间上紧挨在前的窗口(解析 / 计划要和它比)。"""
    time_rows = runner.run(TIME_SCRIPT, {"b": b, "e": e})
    event_rows = runner.run(EVENTS_SCRIPT, {"b": b, "e": e, "top": EVENTS_TOP})
    win = runner.run(WINDOW_SCRIPT, {"begin": b, "end": e})
    missing = getattr(runner, "omitted", set()) & {TIME_SCRIPT, EVENTS_SCRIPT, WINDOW_SCRIPT}
    if missing:
        if TIME_SCRIPT in missing and EVENTS_SCRIPT in missing:
            raise stale.StaleScriptError(stale.missing_finding(TIME_SCRIPT))
        partial = {"begin": b, "end": e, "missing": sorted(missing), "time": time_rows, "events": event_rows,
                   "window": win}
        return Window(begin=b, end=e, label="%d→%d" % (b, e), breakdown=None, events=event_rows, partial=partial)
    bd = dbtime.breakdown(time_rows)
    label = ("%s → %s" % (win[0]["b_start"], win[0]["e_start"])) if win else "%d→%d" % (b, e)
    secs = _window_seconds(win)
    idle = dbtime.gate(bd, event_rows, secs).idle
    adjacent = prev is not None and prev.end == b
    prev_bd, prev_events = (prev.breakdown, prev.events) if adjacent else (None, None)
    found = (tuple(dbtime.judge_dbtime(bd, event_rows, secs)) + tuple(parseplan.judge(bd, prev_bd, idle))
             + tuple(readio.judge(bd, event_rows, prev_bd, prev_events, idle)))
    return Window(begin=b, end=e, label=label, breakdown=bd, events=event_rows, seconds=secs, findings=found)


def collect(runner, snapshots: int = DEFAULT_SNAPSHOTS,
            begin: int = 0, end: int = 0, compare_yesterday: bool = False) -> WaitReport:
    """按窗口取时间模型增量 + 等待事件明细，逐窗口判定，汇总成一份报告。

    每个窗口独立判定（`dbtime.judge_dbtime`），不跨窗口合并阈值——
    这样才能分清"持续存在的问题"与"某个窗口内的一次性尖峰"。--begin/--end 跨多个快照时同样逐个窗口算
    (snaplist.range_plan),不合成一个大窗口。compare_yesterday 时另取最近窗口在昨天同一时段的数(baseline)。
    """
    plan, snaps = _plan(runner, snapshots, begin, end, compare_yesterday)
    windows = []
    for b, e in plan.pairs:
        windows.append(_one_window(runner, b, e, windows[-1] if windows else None))
    findings = [f for w in windows for f in w.findings]
    complete = windows and not any(w.partial for w in windows)
    bl = baseline.collect(runner, snaps, windows[-1]) if compare_yesterday and complete and snaps else None
    return WaitReport(windows=windows, findings=findings, plan=plan, baseline=bl)


def _window_seconds(win) -> Optional[float]:
    """wdr.window 的 dur 是分钟(四舍五入)。0 或取不到 → None:不到半分钟的窗口算不出可靠的平均活跃会话。"""
    try:
        minutes = as_int(win[0].get("dur")) if win else 0
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return minutes * 60.0 if minutes > 0 else None


# ---------------------------------------------------------------------------
# 渲染 —— 纯函数，不连库
# ---------------------------------------------------------------------------

def _pct(ratio: float) -> str:
    return "%.1f%%" % (ratio * 100)


def _items_table(bd) -> str:
    """DB time 九项**平铺**成一张单层表格 —— 不加标题嵌套、不加缩进，
    任何一项都不比另一项更"高一级"。表格本身没有父子关系可读，这是
    避免让读者把 CPU/IO/NET 读成 EXECUTION_TIME 子项的关键。
    """
    if not bd.items:
        return "本窗口 DB_TIME=0，没有可分解的 DB time。\n"
    rows = [[name, str(delta), _pct(share)] for name, delta, share in bd.items]
    return render.table(["Item（平铺，互不隶属）", "Delta (us)", "Share of DB_TIME"], rows)


def _events_block(events: list) -> str:
    """等待事件按 wait_class 分组，下钻到 event。这是等待事件自身真实存在的
    二级结构（与被否定的 DB time 包含树无关），所以允许分组展示。
    """
    out = ["### 等待事件（按 wait_class 分组，下钻到 event）\n"]
    if not events:
        out.append(
            "本窗口没有等待事件耗时数据 —— 已排除 STATUS/NONE（会话空等客户端"
            "命令的空闲时间），且 `waitevent.events` 只返回增量>0 的行；"
            "真的没有锁/轻量锁等待时也会呈现为空，这是合法结果，不代表取数出错。\n")
        return "\n".join(out)
    by_class: dict = {}
    for row in events:
        cls = row.get("wait_class") or "(未知)"
        by_class.setdefault(cls, []).append(row)
    for cls in sorted(by_class):
        class_rows = sorted(by_class[cls], key=lambda r: -as_int(r.get("wait_us")))
        rows = [[r.get("event", ""), str(as_int(r.get("waits"))), str(as_int(r.get("wait_us"))),
                 eventstats.avg_text(eventstats.avg_us(r))] for r in class_rows]
        out.append("#### %s\n" % cls)
        out.append(render.table(["Event", "Waits", "Wait (us)", "单次平均（µs）"], rows))
    return "\n".join(out)


# 读盘多(数据 IO 耗时高 / 读盘类等待靠前或暴涨)时同时指向两处(1.6.2):WDR 窗口 SQL 排名带每条 SQL 的物理读和
# 物理读冠军,topsql --by self 按自身耗时排。耗时长的语句可能只是缓存被大扫描挤掉的受害者,所以要两边对照。
# {sb}/{se} 是窗口起止快照号,{b}/{e} 是起止时刻(_fill 填)
_IO_STEP = ("数据 IO / 读盘耗时高:同时看两样 —— ① WDR 窗口 SQL 排名 `gaussdb-wdr collect --begin {sb} --end {se} --focus top-sql`,"
            "表里有每条 SQL 的物理读(块),「各维度元凶」一行点出物理读冠军(读盘最多的那条);耗时长、读盘也多的语句可能只是"
            "缓存被这条大扫描挤掉的受害者,先对照物理读冠军再下结论;② 同一时段自身耗时最长的 SQL "
            "`gaussdb-topsql --from '{b}' --to '{e}' --by self`")

# 实例级指标 → 追到 SQL / 会话的下一步(安全红线「站在应用 DBA / 运维 DBA 的角度」:不能停在指标)
_NEXT = {
    "DBTIME_IO_HEAVY": _IO_STEP,
    readio.CODE: _IO_STEP,
    # 按纯 CPU 时间排(`--by cpu`),不用 `--by self`:自身耗时含数据 IO,读盘多的大报表会排上来盖住真正吃 CPU 的语句
    # (1.6.1)
    "DBTIME_CPU_HEAVY": "CPU 耗时高:看这段时间 CPU 花在哪些 SQL 上 —— `gaussdb-topsql --from '{b}' --to '{e}' --by cpu`",
    "DBTIME_NET_HEAVY": "发送耗时高:多是 SQL 返回结果集过大或客户端取数慢 —— `gaussdb-topsql --from '{b}' --to '{e}' --by rows` 看返回行数最多的 SQL",
    # 2026-12-01 v1.5.5:gaussdb-lockwait 的时段回看改为只读落表的活跃会话采样(gs_asp;生产环境禁止查询 ASP 内存视图),
    # 最近还没落表的那段看不到 —— 这一句写明;那段时间主要在等的 SQL 另看同一时段 Top SQL 的「等待占比」(topsql 的 waits.py)
    "WAIT_LOCK_HEAVY": "锁等待耗时高:看这段时间谁堵了谁、阻塞链的根是哪个会话 —— `gaussdb-lockwait --from '{b}' --to '{e}'`"
                       "(只读已落表的活跃会话采样,最近还没落表的那段看不到);主要在等的 SQL 看 "
                       "`gaussdb-topsql --from '{b}' --to '{e}'` 里「等待占比」高的那几条",
    "WAIT_LWLOCK_HEAVY": "轻量锁耗时高:多是大量会话并发访问同一批数据、或写入量大(WAL 类) —— "
                         "`gaussdb-topsql --from '{b}' --to '{e}'` 看这段时间的热点 SQL;WAL 类等待看 `gaussdb-health` 的 WAL 维度(写入来源)",
    # 解析 / 计划耗时高(1.6.2,parseplan.py):按执行次数排,找只差常量、没用绑定变量、每次都硬解析的那一类语句
    "DBTIME_PARSE_HEAVY": "解析 / 计划耗时高:看这段时间执行次数最多的语句,是否同一类语句只差常量、没用绑定变量(每次都硬解析) —— "
                          "`gaussdb-topsql --from '{b}' --to '{e}' --by calls`;若语句本身没变,再看这段时间有没有统计信息更新、DDL 让计划缓存成批失效",
}


def _minute(ts: str) -> str:
    return str(ts or "")[:16]


def _fill(hint: str, win) -> str:
    """填同一窗口的快照号与起止时刻;取不到的那一样连同参数名一起去掉,只留技能名。"""
    b, e = win.label.split(" → ", 1) if win is not None and " → " in win.label else ("", "")
    if win is not None:
        hint = hint.replace("{sb}", str(win.begin)).replace("{se}", str(win.end))
    else:
        hint = hint.replace(" --begin {sb} --end {se}", "")
    return hint.format(b=_minute(b), e=_minute(e)) if b and e else hint.replace(" --from '{b}' --to '{e}'", "")


def _next_steps(findings, win) -> list:
    """每条发现对应的下一步(同一时段的命令)。窗口时间取不到时只给技能名。几条发现指向同一步时只写一次。"""
    hints = dict.fromkeys(_NEXT[c] for c in dict.fromkeys(f.code for f in findings) if c in _NEXT)
    lines = ["- " + _fill(hint, win) for hint in hints]
    if not lines:
        return []
    return ["", "**下一步：追到具体的 SQL 与会话**（以上是实例级指标，还没落到是哪条 SQL、哪个会话、哪个应用引起的）：", ""] + lines


def _findings_block(findings: list, idle: bool = False, win=None) -> str:
    if not findings and idle:
        # 空闲窗口没判 —— 不能写「未发现越过阈值的问题」,那读起来是「查过了、没问题」
        return "### Findings（本窗口）\n\n本窗口几乎空闲，没有做比例判定（见上）。\n"
    if not findings:
        return "### Findings（本窗口）\n\n未发现越过阈值的问题。\n"
    rows = [[f.severity.label(), f.code, f.metric, f.value, f.threshold] for f in findings]
    out = ["### Findings（本窗口）\n",
           render.table(["级别", "代码", "指标", "实测值", "阈值"], rows), ""]
    for f in findings:
        out.append("- **%s**（%s）：%s" % (f.code, f.severity.label(), f.evidence))
    out.extend(_next_steps(findings, win))
    return "\n".join(out) + "\n"


def _window_block(win: Window, prev: Optional[Window] = None) -> str:
    """prev 是紧挨在前、没跨重启的窗口;有它时等待事件后面附一段逐事件对照(eventstats)。"""
    bd = win.breakdown
    out = ["## 窗口 %s（快照 %d → %d）\n" % (win.label, win.begin, win.end)]

    if bd.restarted:
        # 只报不可用——不算、不列任何百分比。等待事件那一侧的 HAVING 谓词
        # 会在重启窗口里悄悄滤掉负增量行，"行变少了"不等于"没有等待"，
        # 所以这里整节跳过等待事件，不把不可信的数据当正常结果展示。
        out.append("**该窗口累计计数倒退，数据不可用。**\n")
        out.append("> %s\n" % bd.note)
        out.append(
            "等待事件明细在此类窗口里同样不可信（`waitevent.events` 的 "
            "HAVING 谓词会把负增量行悄悄过滤掉，行数变少不代表没有等待），"
            "本节跳过，不展示。\n")
        return "\n".join(out)

    out.append("DB_TIME = %d us\n" % bd.db_time_us)
    out.append("> %s\n" % bd.note)
    # 哪些比例没判、为什么(空闲窗口 / 自相矛盾)—— 放在表格前,先说哪些数不能信
    g = dbtime.gate(bd, win.events, win.seconds)
    for note in g.notes:
        out.append("> %s\n" % note)
    out.append(_items_table(bd))
    out.append(_events_block(win.events))
    usable = prev is not None and prev.end == win.begin and not prev.breakdown.restarted
    compare = eventstats.render_block(prev.events if usable else None, win.events)
    if compare:
        out.append(compare)
    # 本窗口的发现在 collect() 里已经算好(时间模型 + 解析 / 计划,后者要和前一窗口比),渲染与汇总共用同一份
    out.append(_findings_block(list(win.findings), idle=g.idle, win=win))
    return "\n".join(out)


# 等待事件排除了 STATUS 类(会话空等客户端命令的空闲时间),同步复制下提交等备库确认的等待也在这一类里,
# 本报告看不到 —— 写明去哪里看(1.6.2)
STATUS_NOTE = ("> 等待事件不含 STATUS 类：其中除了会话空等客户端命令的空闲时间，还有同步复制下提交等备库确认的等待"
               "（如 wait wal sync），本报告看不到。怀疑提交慢在等备库时，看 `gaussdb-health` 的复制维度"
               "（同步提交配置、各备库落后在哪一段），以及同一时段 `gaussdb-topsql --from … --to …` 里提交语句的平均耗时与等待占比。\n")


def _range_parts(rep: WaitReport) -> list:
    plan = rep.plan
    if plan is None or not plan.ranged or len(rep.windows) < 2:
        return []
    return [rangesum.render_block(rep.windows, rep.windows[0].begin, rep.windows[-1].end)]


def _baseline_parts(rep: WaitReport) -> list:
    """与昨天同一时段对比,放在报告最前面:输出常被只看开头一段(接 head 截断),
    这一段是判断「逐小时上涨是不是日内规律」的参照物,不能排在几个窗口之后被截掉。"""
    if rep.baseline is None:
        return []
    win = rep.windows[-1]
    wdr_cmd = "`%s`" % _fill("gaussdb-wdr collect --begin {sb} --end {se} --focus top-sql", win)
    topsql_cmd = "`%s`" % _fill("gaussdb-topsql --from '{b}' --to '{e}' --by self", win)
    hint = readio.yesterday_hint(rep.baseline, wdr_cmd, topsql_cmd)
    return [baseline.render_block(rep.baseline)] + ([hint] if hint else [])


def render_markdown(rep: WaitReport) -> str:
    parts = ["# DB Time 分解与等待事件下钻\n"]
    if rep.plan is not None and rep.plan.note:
        parts.append("> %s\n" % rep.plan.note)
    parts.extend(_baseline_parts(rep))
    if not rep.windows:
        parts.append("没有可用窗口。\n")
    else:
        parts.extend(_window_block(w, rep.windows[i - 1] if i else None) for i, w in enumerate(rep.windows))
    parts.extend(_range_parts(rep))
    parts.append(
        "\n> 多个窗口逐个列出（`--begin/--end` 跨多个快照时也按相邻快照逐个算），不合并成单一均值——用来区分"
        "「持续存在的问题」与「某个窗口内的一次性尖峰」。\n"
        "> 锁的详细堵塞关系（谁堵了谁、阻塞链的根在哪）见 `gaussdb-lockwait`，"
        "本报告只给锁/轻量锁耗时占比。\n")
    parts.append(STATUS_NOTE)
    # 本行知识库对这些发现怎么说(各窗口的发现合在一起查)。只在 markdown 里查:health 用 --format json
    # 拉本脚本,它会对汇总后的发现统一检索,JSON 里再查就是同一份发现查两遍(见 common/kbsection.py)。
    parts.append(kbsection.markdown(rep.findings))
    return "\n".join(parts)


def _partial_report(rep: WaitReport, runner, fmt: str) -> str:
    """时间模型与事件来自独立快照查询。材料不全时只展示已取回的增量。"""
    data = [w.partial for w in rep.windows if w.partial]
    if fmt == "json":
        payload = json.loads(findings_to_json(rep.findings, skill=SKILL))
        payload.update(partial_windows=data, summary="取数不全，无法完整判断等待瓶颈")
        return runner.annotate(json.dumps(payload, ensure_ascii=False), fmt)
    lines = ["# 等待事件", "", "取数不全，以下仅列可用的快照增量。无法核实跨重启和时间占比，不作瓶颈判断。"]
    for w in rep.windows:
        if not w.partial:
            lines.append(_window_block(w))
            continue
        lines.append("\n## 快照 %s → %s" % (w.begin, w.end))
        for row in w.partial["time"]:
            lines.append("- %s  %s 微秒" % (row.get("stat_name"), row.get("delta_us")))
        for row in w.events:
            lines.append("- %s  %s 次，%s 微秒" % (row.get("event"), row.get("waits"), row.get("wait_us")))
        if not w.partial["time"] and not w.events:
            lines.append("其余脚本也没有返回读数，无法判断。")
    return runner.annotate("\n".join(lines), fmt)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="waitevent.py",
                                 description="多窗口 DB time 分解 + 等待事件下钻（只读）")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--snapshots", type=int, default=DEFAULT_SNAPSHOTS, help="取最近几个快照")
    ap.add_argument("--begin", type=int, default=0, help="起始快照 ID（与 --end 一起给）")
    ap.add_argument("--end", type=int, default=0, help="结束快照 ID")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)

    try:
        # Guard:认出没登记 / 还是旧版本的脚本,与健康检查同一口径(v1.5.9,common/grmp/stale.py)
        runner = stale.PartialGuard(access.for_conn(args.conn, timeout=args.timeout),
                                    (TIME_SCRIPT, EVENTS_SCRIPT, WINDOW_SCRIPT))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        # 和昨天同一时段比只在 markdown 里给:health 以 --format json 拉本脚本,只要发现,不多取数
        rep = collect(runner, snapshots=args.snapshots, begin=args.begin, end=args.end,
                      compare_yesterday=args.format == "markdown")
    # ValueError 在这里覆盖"快照不足两个"、--begin/--end 区间不合法（snaplist），以及
    # dbtime.breakdown() 发现的数据缺项/空值——都是"取到的数据或给的参数不能用
    # 来算窗口"，同一类失败，同一个退出码。
    except (common.DBError, access.QueryError, ValueError) as exc:
        stale.record(runner, args.conn)
        print(stale.error_line(runner, exc), file=sys.stderr)
        return 2
    stale.record(runner, args.conn)

    try:
        if any(w.partial for w in rep.windows):
            print(_partial_report(rep, runner, args.format))
        elif args.format == "json":
            print(stale.json_with(findings_to_json(rep.findings, skill=SKILL), runner.found))
        else:
            print(stale.prepend(render_markdown(rep), runner.found), end="")
        return 0
    except (ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
