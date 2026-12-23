#!/usr/bin/env python3
"""health — read-only OpenGauss/GaussDB health check, 8 local dimensions +
3 sub-skill dimensions aggregated via subprocess.

Port of internal/probe/health/* + internal/cli/health.go. Runs every selected
read-only collector, assembles an evidence pack, and derives deterministic,
threshold-based findings (4 severity bands: 🟢健康/🟡关注/🟠告警/🔴严重).
Per-collector failures degrade (dimension marked unavailable) instead of
aborting. NEVER executes any fix (no kill/VACUUM/DDL/DML).

**waits/lwlock/bloat/locks 不再是本地 collector。** 它们现在由
gaussdb-waitevent / gaussdb-vacuum / gaussdb-lockwait 三个子 skill 各自采集，
health 通过 aggregate.py 以子进程调用、汇总它们的 findings —— 见 collectors.py
顶部的说明。这四个名字在 --include/--exclude 里继续有效，只是改成路由到
对应子 skill（见 `_sub_skill_in_scope` / `SUB_SKILL_DIMS`），保证已有命令行
不因为这次内部重组而失效。

Usage:
    health.py -c <conn> [--include dims] [--exclude dims] [--top 10] [--format json]
    本地维度: overview,slowsql,xact,conn,logs,repl,schema,concurrency
    路由维度（本次采集，来自子 skill）: waits,lwlock -> gaussdb-waitevent；
                                       bloat -> gaussdb-vacuum；
                                       locks -> gaussdb-lockwait

退出码：
    0 报告完整（本地维度 + 所有纳入范围的子 skill 都采集到）
    1 参数/形状被拒绝，或渲染层出错
    2 连接建立失败，没有产出报告
    3 报告已经打印，但至少一个纳入范围的子 skill 采集失败——3 是附加信息，
      不是"没有报告"；报告本身照常完整打印，顶部会点名哪个子 skill 失败、
      为什么。
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import pathlib
import sys
import traceback
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import aggregate  # noqa: E402
import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import dbclock  # noqa: E402
from common import finding_triage  # noqa: E402
from common import output_split  # noqa: E402
from common import reports  # noqa: E402
from common.grmp import stale  # noqa: E402
import collectors  # noqa: E402
import listcut  # noqa: E402
import iitgroup  # noqa: E402
import counters as counters_mod  # noqa: E402
import hostcpu  # noqa: E402
import replnext  # noqa: E402
import snaprunner  # noqa: E402
from model import HealthEvidence, Severity, degraded, worst  # noqa: E402
from report import health_dict, render_health, render_health_json  # noqa: E402,F401
from thresholds import Thresholds, default_thresholds  # noqa: E402
import window as window_mod  # noqa: E402
import asp_series  # noqa: E402

# 四个退役的本地维度名，现在路由到对应子 skill 而不是本地 collector。
# waits 和 lwlock 出自同一份 gaussdb-waitevent 报告（同一次 DB time 分解的
# 两个切面：锁等待占比 / 轻量锁等待占比），没法只取其中一半 —— exclude 任
# 一个就整份跳过那次子进程调用，include 任一个就整份触发。
SUB_SKILL_DIMS: dict = {
    "gaussdb-lockwait": ("locks",),
    "gaussdb-waitevent": ("waits", "lwlock"),
    "gaussdb-vacuum": ("bloat",),
}


def _sub_skill_in_scope(skill: str, inc: set, exc: set) -> bool:
    """--include/--exclude 对子 skill 的过滤，语义与本地 8 个维度一致：
    exc 优先于 inc；inc 为空视为"没有限定，谁都算在内"。"""
    dims = SUB_SKILL_DIMS.get(skill, ())
    if any(d in exc for d in dims):
        return False
    if inc and not any(d in inc for d in dims):
        return False
    return True


def _exit_code(sub_results) -> int:
    """0 = 全部纳入范围的子 skill 都采集到；3 = 报告已打印，但至少一个失败。

    **只看 ok，不看 findings 是否为空。** ok=False 时 findings 必然是空列表
    （aggregate.py 的契约），跟"确实没查出风险"的 ok=True 在列表长度上长得
    一样——唯一能分辨两者的字段是 ok。这里特意不写 `if not r.findings`：
    那样会把一次真实的采集失败和一次干净的体检结果混为一谈，恰恰是
    Task 18/19 要防的静默失效。
    """
    if any(not r.ok for r in sub_results):
        return 3
    return 0


def run_health(runner, include: list[str], exclude: list[str], top: int,
               th: Thresholds, sub_results: list = ()) -> HealthEvidence:
    """Run every selected collector (read-only) and assemble the evidence pack.
    Per-collector failures degrade (available=False) —— 采集器自己抛了什么异常也一样(见 _collect_one)。

    sub_results：已经按 scope 过滤过的 aggregate.SubSkillResult 列表（locks/
    waits/lwlock/bloat 四个维度现在从这里来，不再是本地 collector）,或返回这个列表的无参函数
    (本地维度采完后才调用)。只并入 `r.ok is True` 的 findings —— 判断依据是 ok，不是 findings 是否为空。
    """
    local = collect_local(runner, include, exclude, top, th)
    # 可以传一个无参函数:本地维度采完才去取子 skill 结果(它们在后台并行跑,见 main 与 aggregate.start_all)
    return with_sub_results(local, sub_results() if callable(sub_results) else sub_results)


def collect_local(runner, include: list[str], exclude: list[str], top: int, th: Thresholds) -> HealthEvidence:
    """只采本地维度(子 skill 在后台并行跑时先做这一半,见 main 与 aggregate.start_all)。"""
    top = top if top > 0 else 10
    inc, exc = set(include), set(exclude)
    selected = [(key, fn) for key, fn in collectors.registry()
                if (not inc or key in inc) and key not in exc]
    local_at = _clock()
    # 一个采集器可以出几维(连接:按状态 + 按应用),按顺序摊平
    dims = [d for key, fn in selected for d in _as_dims(_collect_one(key, fn, runner, th, top))]
    dims = listcut.with_cuts(dims, top)         # 明细只列了前几条、汇总数更大的维度标上 cut(v1.7.1 rc6)
    dims = iitgroup.with_grouping(runner, dims)  # 事务中空闲明细不全时按语句归并(v1.7.2);取全了截断说明改指向归并
    checked_at, checked_clock = checked_time(dims, local_at)
    return with_sub_results(HealthEvidence(dims=dims, checked_at=checked_at, checked_clock=checked_clock), ())


# 口径文字与 gaussdb-lockwait「检查于」、台账「采集时间」同一来源(common/dbclock.py)
DB_CLOCK, LOCAL_CLOCK = dbclock.LABEL_DB, dbclock.LABEL_LOCAL


def checked_time(dims, local_at: str) -> tuple:
    """报告头「检查时间」(时刻, 口径)(v1.6.2)。本次已取到库的钟点(事务与并发维取 health.live_counters 时带回的
    now,不多一次中间件调用)就用它 —— 现场 Pod 的时区可能和数据库不同,本机时间会和库里的时刻对不上。
    取不到时先记成本机时间;入口(main)再按登录时记下的偏移换成库的钟点(with_db_clock)。"""
    db_now = next((str(d.raw["db_now"]) for d in dims if getattr(d, "raw", None) and d.raw.get("db_now")), "")
    return (db_now, DB_CLOCK) if db_now else (local_at, LOCAL_CLOCK)


def with_db_clock(ev: HealthEvidence, instance=None) -> HealthEvidence:
    """检查时间还是本机时间时,用 common/dbclock 推库的钟点(登录建档时测得的偏移,不新增中间件调用);
    它也没有偏移时保持本机时间与「本机时间」口径。返回新的证据包。"""
    if not ev.checked_at or ev.checked_clock == DB_CLOCK:
        return ev
    at, basis = dbclock.db_now(instance)
    if basis != DB_CLOCK:
        return ev
    return dataclasses.replace(ev, checked_at=at.strftime(dbclock.TEXT_FORMAT), checked_clock=basis)


def _clock_instance(conn_name: str):
    """dbclock 要的实例(本次 -c / --session 那条连接);解析不出时 None(dbclock 退回本次会话那台)。"""
    try:
        return common.config.resolve(conn_name)
    except (common.ConfigError, OSError, ValueError):
        return None


def _as_dims(got) -> list:
    return list(got) if isinstance(got, (list, tuple)) else [got]


def with_sub_results(ev: HealthEvidence, sub_results=()) -> HealthEvidence:
    """本地维度的发现 + 子 skill 的发现(只并 ok 的)→ 按严重度排好、重算总体状态。返回新的证据包。"""
    findings = [f for d in ev.dims for f in d.findings]
    findings += [f for r in sub_results if r.ok for f in r.findings]
    # Stable sort by severity desc (matches Go sort.SliceStable).
    findings = sorted(findings, key=lambda f: int(f.severity), reverse=True)
    return dataclasses.replace(ev, findings=findings, overall=worst([f.severity for f in findings]))


def _clock() -> str:
    """本机时刻(取不到库的钟点时才用,见 checked_time)。单列一个函数,单测可以换掉。"""
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _collect_one(key: str, fn, runner, th: Thresholds, top: int):
    """跑一个采集器;它抛出**任何**异常都只让这一维不可用,不掀翻整份报告。

    2026-12-01 v1.5.5(现场噪音报告 N2):采集器只接 access.QueryError,而 common/grmp/values.py
    认不出取回的值(M 兼容库布尔列取回 `[B@…`)时抛的是 ValueError —— 一路抛到 main,整份报告只剩一行
    error,其余九维明明取到了也看不到。不捕 BaseException:KeyboardInterrupt / SystemExit 照常往上抛。
    """
    try:
        return fn(runner, th, top)
    except Exception as exc:          # noqa: BLE001  信任边界:一维出错只影响这一维
        return _crashed_dim(key, exc)


# 报告里只说一句;原文(含堆栈)进本机诊断日志,按详情编号查
_CRASH_HEAD_MAX = 80
_CRASH_ACTION_MAX = 40


def _crash_summary(exc: Exception) -> str:
    """异常原文 → 一句话:首句(到「。」或「 —— 」为止,限长)+ 原文里给的那句动作(含「请」的最后一小句,
    如 values.py 的「现场请确认白名单已导入最新增量」)。"""
    text = " ".join(str(exc).split())
    head = text.split("。", 1)[0].split(" —— ", 1)[0]
    if len(head) > _CRASH_HEAD_MAX:
        head = head[:_CRASH_HEAD_MAX] + "…"
    pieces = [p.strip() for p in text.replace("；", "。").replace(";", "。").split("。")]
    action = next((p for p in reversed(pieces) if "请" in p and len(p) <= _CRASH_ACTION_MAX), "")
    return head + ("；" + action if action and action not in head else "")


def _crashed_dim(key: str, exc: Exception):
    """采集器异常 → 这一维不可用。说明一句话 + 详情编号;原文与堆栈进本机诊断日志
    (与中间件报错同一个日志、同一种详情编号:common/grmp/client.user_error)。"""
    from common.grmp.client import user_error
    summary = _crash_summary(exc)
    shown = "这一维的数据处理出错，已跳过（%s%s）" % (type(exc).__name__, "：" + summary if summary else "")
    raw = "health 维度 %s 采集出错:%s" % (key, traceback.format_exc())
    return degraded(collectors.DIM_OF_KEY.get(key, key), user_error(shown, raw))


def annotate_counters(ev: HealthEvidence, conn: str, full_run: bool) -> str:
    """把累计计数器换算成「距上次新增」,并据此修正判定。返回一句说明(空 = 没做)。

    **为什么必须做这件事。** 死锁数、回滚数都是**自上次统计重置以来**的累计值。
    一旦发生过一次死锁,`deadlocks` 就永远 > 0,健康检查从此每次都报「死锁累计数 24」。
    报了三个月,其中可能两个月零新增 —— 看报告的人分不出「正在发生」和「历史上发生过」,
    久了把这条当背景噪音,真的新增时也看不见了。

    有基线时:
      · 累计值照样显示(回答「历史上有没有」);
      · **判定改按增量**(回答「现在有没有」)—— 零新增时把死锁这条降级成信息行,
        并写明「累计 N 次,距上次巡检没有新增」;
      · 回滚率也按增量算 —— 累计回滚率会被历史摊平。

    只有完整巡检才更新基线(与存档同一个条件):局部巡检(--include)拿到的计数器是一样的,
    但如果它也更新基线,下一次完整巡检的「距上次」就被这次局部运行截断了。

    **给不出增量时,原因必须进报告**(维度表一行 + DEADLOCKS 那条的证据)。故障演练那轮
    (2026-10-24)死锁 80 → 96,报告只有累计值、一句没说为什么 —— 原因其实算出来了,
    只是从没写进报告。
    """
    dim = next((d for d in ev.dims if d.raw.get("deadlocks") is not None), None)
    if dim is None:
        return ""
    now = {k: int(dim.raw.get(k, 0) or 0) for k in counters_mod.TRACKED}
    # 口径(全实例合计 / 当前连接的那一个库)不同的基线不能相减,见 counters.py
    scope = dim.raw.get("scope") or counters_mod.SCOPE_DATABASE
    path = counters_mod.baseline_path(reports.reports_dir(), reports.instance_key(conn))
    before, since, why = counters_mod.load_baseline(path, scope)
    res = counters_mod.compute(now, before, since)
    saved = full_run and counters_mod.save(path, reports.utc_stamp(), now, scope)
    note = res.note if before else why + _baseline_outcome(path, full_run, saved)

    dl = res.items.get("deadlocks")
    if dl is not None and dl.delta is not None:
        _deadlocks_by_delta(ev, dim, dl)
    elif dl is not None and dl.now > 0:
        # 有基线却给不出:要么统计被重置过(note 已经说了),要么老基线里没记这一项
        _deadlocks_without_delta(ev, dim, note if (not before or res.reset)
                                 else "上一次巡检的基线里没有死锁计数")
    rb = counters_mod.rollback_pct(res, "delta")
    if rb is not None:
        dim.rows.append(["回滚率 距上次", "%.1f%%" % rb])
    return note


def _baseline_outcome(path, full_run: bool, saved: bool) -> str:
    """没有基线时,这次留没留下 —— 告诉读报告的人下次能不能给出增量。"""
    if path is None:
        return ""
    if not full_run:
        return "；局部巡检（--include/--exclude）不留基线"
    if saved:
        return "；本次已留基线，下次完整巡检可给出「距上次新增」"
    return "；本次基线也没存下来（存档目录不可写）"


def _replace_deadlock_finding(ev: HealthEvidence, dim, **changes) -> None:
    """Finding 是 frozen dataclass:**不能改字段,只能换一条新的**。
    (第一版直接赋值,报 "cannot assign to field 'metric'",而它发生在
     「确实有新增死锁」这条路径上 —— 正是最该报出来的时候整份报告挂掉。
     仓库的不可变规范本来也要求重建而不是原地改。)"""
    def _swap(f):
        return dataclasses.replace(f, **changes) if f.code == "DEADLOCKS" else f
    dim.findings[:] = [_swap(f) for f in dim.findings]
    ev.findings[:] = [_swap(f) for f in ev.findings]


def _deadlocks_by_delta(ev: HealthEvidence, dim, dl) -> None:
    dim.rows.append(["deadlocks 距上次新增", "%d（累计 %d）" % (dl.delta, dl.now)])
    # 判定按增量来:零新增就不该再占着一条发现
    if dl.delta <= 0:
        dim.findings[:] = [f for f in dim.findings if f.code != "DEADLOCKS"]
        ev.findings[:] = [f for f in ev.findings if f.code != "DEADLOCKS"]
        dim.rows.append(["deadlocks 判定", "累计 %d 次，但距上次巡检没有新增" % dl.now])
        return
    _replace_deadlock_finding(ev, dim, metric="死锁（距上次新增）",
                              value="%d（累计 %d）" % (dl.delta, dl.now), threshold=">0")


def _deadlocks_without_delta(ev: HealthEvidence, dim, reason: str) -> None:
    """给不出增量:值仍是累计值(不编增量),但要写明这是只增不减的累计值、为什么给不出。"""
    dim.rows.append(["deadlocks 距上次新增", "给不出：" + reason])
    prefix = ("累计值（自上次统计重置以来只增不减，不会自己清零），分不出是正在发生还是早就发生过；"
              "这次给不出「距上次新增」：%s。" % reason)
    found = next((f for f in dim.findings if f.code == "DEADLOCKS"), None)
    if found is not None:
        _replace_deadlock_finding(ev, dim, evidence=prefix + found.evidence)


def _split_dim_list(s: str) -> list[str]:
    return [p.strip() for p in (s or "").split(",") if p.strip()]


def _with_whitelist(ev, runner, conn_name: str, sub_results=()):
    """把这次认出的白名单问题挂到报告上,并按实例记下来(登录、自检读);这次取数正常的从记录里删掉。
    子技能(vacuum / waitevent / lockwait)在各自进程里认出的,经它们 JSON 里的 whitelist 一并列出(v1.5.9)。"""
    stale.record(runner, conn_name)
    found = list(getattr(runner, "found", []) or [])
    for r in sub_results:
        found += [f for f in getattr(r, "whitelist", ()) or () if all(f.script != x.script for x in found)]
    return dataclasses.replace(ev, whitelist=found)


def _resolve_instance_key(conn_name: str, fallback: str = "") -> str:
    try:
        from common.env_profile import store as ep_store
        c = common.config.resolve(conn_name)
        return ep_store.instance_key_for(c)
    except (common.ConfigError, OSError, ValueError) as exc:
        print("warn: 解析实例键降级(%s)" % exc, file=sys.stderr)
        return fallback or conn_name or "default"


def apply_exemptions(ev: HealthEvidence, conn_name: str, *, kb_dir: Optional[pathlib.Path] = None) -> int:
    """应用 D8 双层豁免(共享 <kb>/exemptions/*.yaml + 本地实例临时豁免),静默命中的发现并重算 overall。"""
    if not ev.findings:
        return 0
    try:
        from common.kb import config as kbconfig
        from common.memory import exemptions as ex_mod
    except ImportError:
        return 0
    try:
        eff_kb = kb_dir if kb_dir is not None else kbconfig.resolve_kb_dir(None)
        if eff_kb is not None and not pathlib.Path(eff_kb).is_dir():
            eff_kb = None
        inst_key = _resolve_instance_key(conn_name, fallback=ev.conn)
        exs = ex_mod.effective_exemptions(inst_key, kb_dir=eff_kb)
    except (OSError, ValueError, RuntimeError) as exc:
        print("warn: 豁免规则加载失败，本次按未豁免输出(%s)" % exc, file=sys.stderr)
        return 0
    if not exs:
        return 0
    active, skipped = ex_mod.filter_exempted(ev.findings, exs)
    if not skipped:
        return 0
    ev.findings[:] = active
    for d in ev.dims:
        if d.findings:
            d_active, _d_skip = ex_mod.filter_exempted(d.findings, exs)
            d.findings[:] = d_active
    ev.exempted[:] = [
        {
            "code": f.code,
            "object": ex.object,
            "source": ex.source,
            "reason": ex.reason,
            "approved_by": ex.approved_by,
            "expires_at": ex.expires_at,
            "metric": f.metric,
            "value": f.value,
        }
        for f, ex in skipped
    ]
    ev.overall = worst([f.severity for f in ev.findings])
    return len(skipped)


CURRENT_VALUE_MARK = "【当前值，不是时段内的】"


def _as_current_value(d):
    """时段体检(终点是此刻)里的瞬时维度:标明是当前值。抬头与正常时那一行(brief)都标 ——
    复制这类环境维度正常时文字只出 brief(2026-12-01 v1.5.5 N10),只标抬头会把标记弄丢。"""
    return dataclasses.replace(d, headline=CURRENT_VALUE_MARK + (d.headline or ""),
                               brief=(CURRENT_VALUE_MARK + d.brief) if d.brief else "")


def _run_window(runner, args) -> int:
    """时段体检。能回看的维度两端相减;瞬时维度终点是此刻时给当前值,否则明列回看不了。"""
    try:
        cov, clock = window_mod.plan(runner, args.from_, args.to, args.window, allow_samples=True)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    conn = common.config.resolved_name(args.conn)
    if cov.start is None:
        transaction = window_mod.transaction_dim(runner, cov, args.xact_seconds, args.top)
        series = asp_series.series_dim(runner, cov.want_from, cov.want_to)
        ev = _with_whitelist(HealthEvidence(conn=conn, target=cov.note, dims=[transaction, series]), runner, args.conn)
        data = health_dict(ev)
        data.update(mode="span", span_note=cov.note, window={"begin_ts": str(cov.want_from), "end_ts": str(cov.want_to)})
        if args.format == "json":
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print("# 时段体检 — %s\n\n口径：%s\n" % (conn, cov.note))
            print("## 历史长事务\n" + (transaction.headline if transaction.available else transaction.note))
            print("## 活跃会话采样\n" + (series.headline if series.available else series.note))
        reports.archive("health", data, name="%s.span" % reports.utc_stamp(), instance=conn, latest=False)
        return 0 if transaction.available or series.available else 3
    timeout = (args.timeout if args.timeout is not None
               else access.DEFAULT_SKILL_TIMEOUT_SECONDS)
    past = cov.want_to < clock.db_now
    # 终点是此刻:主机 CPU 开头取一次、采完时段数据再取一次相减(见 hostcpu.py);终点在过去不取
    host = None if past else hostcpu.take(runner)
    ev = window_mod.collect(runner, cov)
    ev.dims.append(window_mod.topsql_dim(cov, args.top, aggregate.script_path("gaussdb-topsql"),
                                         timeout, args.conn))
    # v1.6.1:按分钟、按应用的活跃会话走势(只读落表的 gs_asp,asp_series.py)。终点在过去、终点是此刻都出;
    # 采样不必对齐快照,按用户要的起止取(与锁阻塞回看同一口径)。旧白名单没有这条脚本时只这一维不可用
    ev.dims.append(asp_series.series_dim(runner, cov.want_from, cov.want_to))
    subs = []
    if not past:
        # 终点是此刻:瞬时维度给当前值,标明是当前值 —— 它们回答「现在怎么样」,
        # 不回答「那段时间里怎么样」
        # 只传用户给的 --timeout(没给是 None,不往子 skill 传 —— 2026-12-01 v1.5.5 N4,见 aggregate.sub_skill_argv)
        subs = [aggregate.run_sub_skill(s, args.conn, args.timeout)
                for s in ("gaussdb-lockwait", "gaussdb-vacuum")]
        cur = run_health(runner, ["conn", "xact", "repl", "storage"], [], args.top,
                         default_thresholds(), sub_results=subs)
        ev.dims += [_as_current_value(d) for d in cur.dims]
        ev.dims.append(_as_current_value(hostcpu.finish(runner, host, default_thresholds())))
        sub_findings = [f for r in subs if r.ok for f in r.findings]
    else:
        # 终点在过去:锁阻塞交给 gaussdb-lockwait --from/--to 读落表的活跃会话采样(gs_asp;2026-12-01 v1.5.5
        # 起不碰 ASP 内存视图,生产禁查)。最近还没落表的那段看不到,限制说明由 window.span_limits 带出
        # (文字顶部与 d["limits"] 同一份)。其余瞬时维度回看不了
        ev.dims.append(window_mod.lock_dim(cov, aggregate.script_path("gaussdb-lockwait"),
                                           timeout, args.conn))
        ev.dims.append(window_mod.transaction_dim(runner, cov, args.xact_seconds, args.top))
        ev.dims += window_mod.dims_unavailable_instant()
        sub_findings = []
    window_mod.finish(ev)
    ev.findings += sub_findings
    ev.findings.sort(key=lambda f: int(f.severity), reverse=True)
    ev.overall = worst([f.severity for f in ev.findings])
    ev.conn = conn
    apply_exemptions(ev, args.conn)
    ev = _with_whitelist(ev, runner, args.conn, subs)
    d = health_dict(ev, sub_results=subs)
    d["mode"] = "span"
    d["span_note"] = cov.note
    # 2026-12-01 v1.5.5:限制说明(锁维回看碰到 gs_asp 还没落表的那段时才有)也进 JSON,与文字输出顶部那段
    # 同一份(只加字段)。终点是此刻时锁维给的是当前值,空串
    d["limits"] = window_mod.span_limits(ev.dims) if past else ""
    # 存档索引按它筛时间段(common/reports._window_summary)
    d["window"] = {"begin_ts": cov.start.at.strftime("%Y-%m-%d %H:%M:%S"),
                   "end_ts": cov.end.at.strftime("%Y-%m-%d %H:%M:%S")}
    if args.format == "json":
        print(json.dumps(d, ensure_ascii=False, indent=2))
    else:
        out = render_health(ev, sub_results=subs,
                            no_sub_note=window_mod.past_sub_note(ev.dims) if past else "")
        _print_markdown(out.replace("# Health Evidence — ", "# 时段体检 — ", 1), ev.findings)
    # latest=False:大盘默认显示的「最近一次巡检」仍是此刻巡检,时段报告经 run= 直达(见 reports.archive)
    saved = reports.archive("health", d, name="%s.span" % reports.utc_stamp(), instance=conn, latest=False)
    reports.announce("health", saved, conn,
                     span=(cov.start.at.strftime("%Y-%m-%dT%H:%M"), cov.end.at.strftime("%Y-%m-%dT%H:%M")))
    return _exit_code(subs)


def _print_markdown(text, findings):
    print(text, end="")
    # 机器标识只用于工具轨迹；标准输出可直接作为可读报告保存。
    codes = list(dict.fromkeys(f.code for f in findings if f.code))
    if codes:
        print("本次命中的检查项：" + "、".join(codes), file=sys.stderr)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="health.py",
        description="Read-only health check: 8 local dimensions + 3 sub-skill "
                    "dimensions aggregated via subprocess (deterministic findings)")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--include", default="",
                    help="只采集这些维度(逗号分隔)。本地: overview,slowsql,xact,conn,logs,"
                         "repl,schema,concurrency；路由到子 skill: waits,lwlock,locks,bloat")
    ap.add_argument("--exclude", default="", help="排除这些维度（同上，含四个路由名）")
    ap.add_argument("--top", type=int, default=10, help="各 Top 列表条数")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--full", action="store_true", help="输出全部维度完整表格（不精简无异常维度）")
    ap.add_argument("--timeout", type=int, default=None)
    # 时段体检:回看「某个时间段 / 最近 N 分钟」。不带这三个 = 原来的「此刻」巡检。
    ap.add_argument("--from", dest="from_", default="", metavar="时间",
                    help="时段体检起点，支持数据库本地时间 YYYY-MM-DD HH:MM 或相对数据库此刻的 30m-ago")
    ap.add_argument("--to", default="", metavar="时间", help="时段体检终点，如 2m-ago；省略时截至数据库此刻")
    ap.add_argument("--xact-seconds", type=int, default=300, help="回看长事务的最短持续秒数（默认 300）")
    ap.add_argument("--window", default="", metavar="10m", help="时段体检:最近这么久(10m / 2h / 1d)")
    ap.add_argument("--grade", action="store_true",
                    help="巡检用:JSON 里附上每条发现的四桶分级与 P 级上限(grading 键);只对 --format json 生效")
    args = ap.parse_args(argv)
    if not 1 <= args.xact_seconds <= 2147483647:
        ap.error("--xact-seconds 必须是正整数且不超过 2147483647")
    cli.apply_session_arg(args)

    try:
        # Guard:认出没登记 / 还是旧版本的脚本(v1.5.9,白名单没对齐要一眼看到,见 common/grmp/stale.py)
        # SnapshotRunner:同一次巡检里同一条会话快照只取一次(见 snaprunner.py)
        runner = snaprunner.SnapshotRunner(stale.Guard(access.for_conn(args.conn, timeout=args.timeout)))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # 主库卡在备机回放时,下一步要给出那台备库的登记别名(按本次连接对别名,见 replnext.py)
    replnext.configure(replnext.lookup_for(args.conn))
    if args.from_ or args.to or args.window:
        if args.include or args.exclude:
            print("error: 时段体检不支持 --include/--exclude", file=sys.stderr)
            return 2
        return _run_window(runner, args)

    inc_list = _split_dim_list(args.include)
    exc_list = _split_dim_list(args.exclude)
    inc_set, exc_set = set(inc_list), set(exc_list)

    try:
        # 只有真的有子 skill 维度在范围内时才起子进程——用户只要本地维度
        # （比如 --include overview）时不必白跑三个子进程。
        # 超时只传用户给的(没给是 None):原先总拼 --timeout 30,经中间件时子 skill 每次都打
        # 「--timeout 不会生效」(2026-12-01 v1.5.5 N4,见 aggregate.sub_skill_argv)。
        # 子 skill 在后台并行跑,本地维度同时采,最后一起汇总(v1.6.2,见 aggregate.start_all)。
        if any(_sub_skill_in_scope(s, inc_set, exc_set) for s in aggregate.SUB_SKILLS):
            pending = aggregate.start_all(args.conn, args.timeout)
        else:
            pending = aggregate.Pending()

        def in_scope_subs() -> list:
            return [r for r in pending.results() if _sub_skill_in_scope(r.skill, inc_set, exc_set)]

        ev = run_health(runner, inc_list, exc_list, args.top, default_thresholds(), sub_results=in_scope_subs)
        sub_results = in_scope_subs()
        ev = _with_whitelist(ev, runner, args.conn, sub_results)
        ev = with_db_clock(ev, _clock_instance(args.conn))
        ev.conn = common.config.resolved_name(args.conn)
        # 累计计数器换算成「距上次新增」。必须在生成 d / 渲染**之前**做 ——
        # 它会改动判定(零新增时撤掉 DEADLOCKS 那条发现)。
        cnote = annotate_counters(ev, ev.conn, full_run=not inc_list and not exc_list)
        apply_exemptions(ev, args.conn)
        if cnote or ev.exempted:
            ev.overall = worst([f.severity for f in ev.findings])
        d = health_dict(ev, sub_results=sub_results)
        if args.grade:
            # 巡检分级(v1.7.0):豁免已在上面移出,这里只分需处理 / 观察项 / 环境事实,并按桶封顶 P 级
            d = dict(d, grading=finding_triage.grading_dict(finding_triage.grade_for_inspection(ev.findings)))
        if args.format == "json":
            print(json.dumps(d, ensure_ascii=False, indent=2))
        elif not args.full and not inc_list and not exc_list:
            full_md = render_health(ev, sub_results=sub_results)
            saved_md = output_split.persist_text_appendix(
                "gaussdb-health", full_md, name_prefix="health", instance_key=ev.conn,
            )
            _print_markdown(
                render_health(ev, sub_results=sub_results, compact=True, detail_file=str(saved_md or "")),
                ev.findings,
            )
        else:
            _print_markdown(render_health(ev, sub_results=sub_results), ev.findings)
        # 存档在输出之后:大盘读 latest.json;失败只 warn,不影响这次的输出与退出码。
        # 只有完整巡检才存:--include/--exclude 的局部运行(深挖时常见)存进去会成为「最近一次」,
        # 大盘只剩那一两张卡、历史里多一次假巡检(2026-09-23 user 反馈)。
        if not inc_list and not exc_list:
            saved = reports.archive("health", d, instance=d.get("conn", ""))   # 按实例分目录:大盘按库看
            reports.announce("health", saved, d.get("conn", ""))
        # 报告已经打印完——3 是附加信息，不是替代输出。exit code 只看 ok，
        # 见 _exit_code 的说明。
        return _exit_code(sub_results)
    except common.DBError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:          # 渲染/协议层的失败也要清楚报出来
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
