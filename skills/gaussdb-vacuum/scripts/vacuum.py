#!/usr/bin/env python3
"""vacuum — 死元组 / autovacuum 健康度评估：哪些表堆积了太多死元组、
autovacuum 有没有追上、手工 VACUUM 值不值得跑。

只评估，不执行任何 VACUUM/ANALYZE。所有触发线与规则判定都在 `rules.py`/
`thresholds.py`（纯函数，不连库）；本文件只管取数、拼装报告。

Usage:
    vacuum.py -c <conn> [--limit 20] [--format json] [--timeout N]

**R4（xmin 阻塞）的报告口径，是本文件存在的一个专门理由：**
`rules.evaluate()` 里 R4 是逐表规则，命中门槛之一是「这张表本身有没有
死元组」（`n_dead_tup > 0`）——这个门槛对逐表规则是对的：一个 instance
级别的事实（有更老事务/复制槽挡着回收）如果在每一行死元组表上都重复一遍，
就是噪音。

但这留下一个真实的缺口：**如果没有任何一张表恰好命中 R4——包括「当前
每张表死元组都是 0」这种情况——报告就会对这个阻塞源只字不提。** 而这个
阻塞源恰恰是最早的先行信号：只要它还在，死元组只会继续堆积，跑多少次
VACUUM 都回收不掉。

所以本文件的 xmin 小节（`_xmin_blockers_section`）**只看
`rep.oldest_xmin` 是否非空**，完全不看任何一张表的 `hits` 里有没有 R4——
`collect()` 直接把 `vacuum.oldest_xmin` 的原始查询结果整份挂在
`VacuumReport.oldest_xmin` 上，渲染时独立于逐表判定读取。见
tests/test_vacuum_entry_units.py 里
`test_xmin_blocker_is_reported_even_when_no_table_hits_r4` 与
`test_xmin_blocker_is_reported_even_with_zero_raw_dead_tuple_rows`。

复制槽（replication_slot）来源的 `xmin_age_s` 在这个内核上恒为空——
`pg_replication_slots` 没有任何时间戳列，不是取数出错。年龄显示成
「未知」，绝不能被 `as_float()` 的默认值悄悄折成 0，读成「刚连上，
问题不大」。

**报告绝不给空间回收量的预估**（「可回收 X GB」「预计释放」之类）——
清理后能回收多少空间，只有真的跑一次才知道；猜测值摆在一堆真实测量值
旁边会被当成承诺来读。见 test_report_never_estimates_reclaimable_space。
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
for _anc in _HERE.parents:                      # locate common/
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import kbsection  # noqa: E402
from common.finding import findings_to_json  # noqa: E402
from common.grmp import deltas  # noqa: E402
from common.grmp import stale  # noqa: E402
from common.wl import supplement  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、NULL 渲染成空串而不是 None。
# 类型/空值还原一律走这里，不用裸 int()/float()/`is None`/`or 默认值`。
from common.grmp.values import as_float, is_null  # noqa: E402
import autovac  # noqa: E402
import bloat as bloat_mod  # noqa: E402
import freeze as freeze_mod  # noqa: E402
import holdwait  # noqa: E402
import inflight  # noqa: E402
from vacuum_recovery import Recovery  # noqa: E402
import render  # noqa: E402
import rules  # noqa: E402
import table_freeze as table_freeze_mod  # noqa: E402
import xidspan  # noqa: E402
from rules import default_thresholds  # noqa: E402

SKILL = "gaussdb-vacuum"
DIM = "Dead Tuples"

DEAD_SCRIPT = "vacuum.dead_tuples"
SETTINGS_SCRIPT = "vacuum.autovac_settings"
WORKERS_SCRIPT = "vacuum.autovac_workers"
XMIN_SCRIPT = "vacuum.oldest_xmin"
HOLDER_SCRIPT = "vacuum.xmin_holder"     # 精确定位持有最老 xmin 的事务(2026-11-05)
# 持有者取数上限(v1.6.1):原先按 --limit(默认 20)取,「阻塞回收的事务/复制槽数」在截断后的行上数 ——
# 持有者多于 20 个时会严重少算。现在按这个上限取全,个数与 R4 判定按全部算,「回收阻塞源」一节仍按 --limit 只列最老的几个。
HOLDER_FETCH_CAP = 2000
BLOCKERS_NAMED = 3          # 「只是在做 lazy VACUUM」那句最多点名几个会话
XID_LAG_SCRIPT = "vacuum.xid_lag"
FREEZE_SCRIPT = "vacuum.freeze_age"
# 冻结水位下钻到表(1.6.1):业务库里事务号年龄最高的表与分区。读按库各存一份的目录,要切到业务库执行。
TABLE_FREEZE_SCRIPT = "vacuum.table_freeze_age"
BLOAT_SCRIPT = "vacuum.bloat_estimate"
# 内核事务水位(vacuum.kernel_info,gs_get_kernel_info 原样四列)2026-11-05 起不再取:报告站在应用 / 运维 DBA 角度,
# 不印内核内存态指标;「卡在哪个 xid、被谁卡住」由 vacuum.xmin_holder 给出。白名单里的这条脚本保留(本行已导入)。

# 死元组、膨胀估算读的是按库各记一份的表统计,要切到业务库执行(common/grmp/routing.py)。没切过去时中间件在实例的
# postgres 库上执行,那里没有业务表、结果为空 —— 不能读成「没有风险表 / 没有膨胀」,报告要写明在哪查的、为什么没切过去
# (v1.6.1,2026-12-04 现场:白名单里 vacuum.bloat_estimate 没声明 dbName,膨胀小节整段消失、模型翻耗时日志才查出来)。
POSTGRES_NOTE = "**这次是在实例的 postgres 库上查的，不是业务库**："

MB = 1024 * 1024


@dataclass(frozen=True)
class VacuumReport:
    tables: list = field(default_factory=list)      # 每项含原行 + trigger_line + hits
    settings: dict = field(default_factory=dict)
    workers: list = field(default_factory=list)
    oldest_xmin: list = field(default_factory=list)   # 卡住回收的来源(rules.blockers 的结果)
    lazy_vacuum: list = field(default_factory=list)   # 持有事务号但只是在做 lazy VACUUM 的会话(不算阻塞源)
    waiting_holders: list = field(default_factory=list)  # 持有事务号但排在锁队列里的被挡方(不算阻塞源,holdwait.py)
    findings: list = field(default_factory=list)
    holder_note: str = ""                               # 持有者取不到时的原因(白名单还没导入新脚本等)
    xmin_shown: int = 0         # 「回收阻塞源」一节里事务类阻塞源最多列几个(= --limit);0 = 全列
    holders_capped: bool = False  # 持有者取满了 HOLDER_FETCH_CAP,个数可能偏少
    xid_lag: list = field(default_factory=list)         # 每个节点:oldest_xmin / next_xid
    freeze: list = field(default_factory=list)         # 每个库一行:datname/freeze_age/max_age
    freeze_note: str = ""                              # 取不到时的原因(中文);取到了为空
    table_freeze: list = field(default_factory=list)   # 冻结水位下钻:年龄最高的表与分区(vacuum.table_freeze_age)
    table_freeze_note: str = ""                        # 取不到时的原因(白名单没导 1.6.1 增量等)
    table_freeze_unrouted: str = ""                    # 没切到业务库的原因;空 = 切过去了 / 直连
    bloat: list = field(default_factory=list)          # 膨胀估算的输入行
    bloat_note: str = ""                               # 取不到时的原因(中文)
    table_db: str = ""          # 死元组、膨胀、表级冻结年龄都切到了哪个业务库;空 = 直连(就在登录连的库上)或至少一项没切过去
    recovered: dict = field(default_factory=dict)
    unavailable: dict = field(default_factory=dict)
    partial_tables: list = field(default_factory=list)
    dead_note: str = ""
    dead_source: str = ""
    dead_unrouted: str = ""     # vacuum.dead_tuples 没切到业务库的原因;空 = 切过去了 / 直连
    bloat_unrouted: str = ""    # vacuum.bloat_estimate 同上


def _holders(runner, limit: int) -> tuple:
    """持有 xmin 的事务,取全(上限 HOLDER_FETCH_CAP)。取不到返回 (None, 原因) —— 退回只看长事务的旧口径,并在报告里说明。"""
    try:
        return runner.run(HOLDER_SCRIPT, {"limit": max(int(limit), HOLDER_FETCH_CAP)}), ""
    except (access.QueryError, common.DBError) as exc:
        return None, ("持有最老 xmin 的事务取不到,下面按「此刻有哪些长事务」列出(指不出确切的持有者):"
                      + str(exc))


def _xid_lag(runner) -> list:
    try:
        return runner.run(XID_LAG_SCRIPT, {})
    except (access.QueryError, common.DBError):
        return []


def _freeze(runner) -> tuple:
    """冻结水位。取不到只记原因,不影响主报告 —— 死元组那部分照常出。

    这条脚本是后加的(2026-10-17),现场可能还没重导白名单,那时会报
    「脚本未登记」。这种情况要如实说明,不能静默当成「水位正常」。
    """
    try:
        return runner.run(FREEZE_SCRIPT, {}), ""
    except (access.QueryError, common.DBError) as exc:
        return [], "冻结水位取不到:" + str(exc)


def _table_freeze(runner, limit: int) -> tuple:
    """冻结水位下钻到表。取不到只记原因,库级水位与其余各节照常出。

    1.6.1 新加的脚本:现场没导这份增量时 Guard 报「未登记」(StaleScriptError,也是 QueryError),
    这一节写明「指不出是哪张表」,报告开头另有「白名单没对齐」一节说怎么补。
    """
    try:
        return runner.run(TABLE_FREEZE_SCRIPT, {"limit": int(limit)}), ""
    except (access.QueryError, common.DBError) as exc:
        return [], str(exc)


def _bloat(runner, limit: int) -> tuple:
    """膨胀估算的输入。取不到只记原因 —— 这一项是后加的,现场可能还没重导白名单。"""
    try:
        return runner.run(BLOAT_SCRIPT, {"limit": int(limit)}), ""
    except (access.QueryError, common.DBError) as exc:
        return [], "膨胀估算取不到:" + str(exc)


def _unrouted(runner, script: str) -> str:
    """读业务库对象的脚本这次没切到业务库的原因(含怎么补救);空串 = 切过去了,或直连(就在登录连的库上)。"""
    client = getattr(runner, "client", None)
    if client is None:
        return ""
    try:
        if client.routes(script):
            return ""
    except Exception:  # noqa: BLE001 —— 命令清单取不到:判断不了,不臆测;取数本身的错由取数去报
        return ""
    target = getattr(client, "target_db", "") or ""
    if not target:
        return ("会话没有切到业务库（登录时没给业务库，或登录写了「未直连」，原因见登录输出）。"
                "要看业务库的表：登录时带 `--database <业务库>`，登录写「已直连」后再查")
    return ("现场白名单里这条脚本（`%s`）没有声明 dbName，中间件没按会话的业务库「%s」切库。%s"
            % (script, target, deltas.advice(misrouted={script})))


def _routed_db(runner, dead_unrouted: str, bloat_unrouted: str) -> str:
    """业务库类各项(死元组;膨胀与表级冻结年龄由调用方合成第二个参数)都切到业务库时返回库名(报告开头注明);
    直连或有一项没切过去返回空。"""
    client = getattr(runner, "client", None)
    if client is None or dead_unrouted or bloat_unrouted:
        return ""
    return getattr(client, "target_db", "") or ""


def _split_waiting(runner, xmin: list, workers, holders) -> tuple:
    """持有者里排在锁队列后面的被挡方从阻塞源里拿掉(holdwait.py);只有事务类阻塞源时才去取阻塞边。"""
    if not any(x.get("source") == "xmin_holder" for x in xmin):
        return xmin, []
    return holdwait.split(xmin, holdwait.edges(runner), workers, holders)


def _partial_tables(rows, limit):
    tables = []
    for row in rows:
        live, dead = row.get("n_live_tup"), row.get("n_dead_tup")
        if not row.get("schemaname") or not row.get("relname") or is_null(dead):
            raise ValueError("表名或死元组数缺失")
        tables.append({"schema": row["schemaname"], "table": row["relname"],
                       "n_live_tup": None if is_null(live) else int(live),
                       "n_dead_tup": int(dead), "last_autovacuum": row.get("last_autovacuum"),
                       "last_vacuum": row.get("last_vacuum")})
    return sorted(tables, key=lambda t: t["n_dead_tup"], reverse=True)[:limit]


def _dead_data(runner, limit, unavailable):
    try:
        rows = runner.run(DEAD_SCRIPT, {"limit": limit})
    except stale.StaleScriptError as exc:
        rows = []
        unavailable[DEAD_SCRIPT] = str(exc)
    unrouted = _unrouted(runner, DEAD_SCRIPT)
    if not unrouted and DEAD_SCRIPT not in unavailable:
        return rows, "", "", ""
    if unrouted and not getattr(runner.client, "target_db", "") and DEAD_SCRIPT not in unavailable:
        return rows, unrouted, "", ""
    result = supplement.fetch(runner, DEAD_SCRIPT)
    if result.rows is None:
        return rows, unrouted, result.note + " 全库死元组排名未核实。按容量筛选的大表清单只代表入选表。", ""
    note = result.note + "返回 %d 行，死元组数为统计估算。缺少表级参数，无法判断清理触发线和风险等级。" % len(result.rows)
    return result.rows, "", note, result.source


def collect(runner, limit: int, th) -> VacuumReport:
    runner = Recovery(runner)
    unavailable = {}

    def auxiliary(script):
        try:
            return runner.run(script, {})
        except stale.StaleScriptError as exc:
            unavailable[script] = str(exc)
            return []

    # 先保留主问题的补查预算，其他辅助项不得挤掉死元组补查。
    rows, dead_unrouted, dead_note, source = _dead_data(runner, int(limit), unavailable)
    settings = {r["name"]: r["setting"] for r in auxiliary(SETTINGS_SCRIPT)}
    workers = auxiliary(WORKERS_SCRIPT)
    running = inflight.vacuuming(workers)
    partial = []
    if source or any(k in unavailable or k in runner.notes for k in (SETTINGS_SCRIPT, WORKERS_SCRIPT)):
        if not source:
            rows = [dict(r, schemaname=r.get("schema"), relname=r.get("table")) for r in rows]
            if not dead_note:
                dead_note = "清理配置或运行信息缺失，仅列统计，不判断清理风险。"
        try:
            partial = _partial_tables(rows, int(limit)) if not dead_unrouted else []
        except (KeyError, TypeError, ValueError, OverflowError):
            source = ""
            dead_note += " 统计列缺失或格式异常，业务库未核实。"
    raw = [] if dead_note or dead_unrouted else [inflight.mark(row, running) for row in rows]
    holders, holder_note = _holders(runner, limit)
    capped = holders is not None and len(holders) >= max(int(limit), HOLDER_FETCH_CAP)
    xmin, waiting = _split_waiting(runner, rules.blockers(holders, auxiliary(XMIN_SCRIPT), th), workers, holders)
    freeze_rows, freeze_note = _freeze(runner)
    tf_rows, tf_note = _table_freeze(runner, limit)
    bloat_rows, bloat_note = _bloat(runner, limit)
    tables = []
    for row in raw:
        line = rules.trigger_line(as_float(row["reltuples"]), settings,
                                  row.get("reloptions") or "")
        tables.append(dict(row, trigger_line=line,
                           hits=rules.evaluate(row, settings, xmin, th)))
    bloat_unrouted = _unrouted(runner, BLOAT_SCRIPT)
    tf_unrouted = "" if tf_note else _unrouted(runner, TABLE_FREEZE_SCRIPT)
    # 没切到业务库时取回的是 postgres 库自己的表,不能写进业务库那条发现的证据
    freeze_findings = freeze_mod.judge(freeze_rows)
    if not tf_unrouted:
        freeze_findings = table_freeze_mod.enrich(freeze_findings, tf_rows, freeze_mod.metric_of)
    xid_lag = _xid_lag(runner)
    if dead_unrouted and rows:
        # 仅在 postgres 独立提示里展示，不能进入业务库风险、清理建议和结构化发现。
        dead_note += " postgres 库返回的表（与业务库无关）：" + "、".join(
            "%s.%s" % (r.get("schema"), r.get("table")) for r in rows[:limit])
    return VacuumReport(tables=tables, settings=settings, workers=workers,
                        recovered=runner.notes, unavailable=unavailable, partial_tables=partial, dead_note=dead_note, dead_source=source,
                        oldest_xmin=xmin, lazy_vacuum=rules.lazy_vacuum_holders(holders, th),
                        waiting_holders=waiting,
                        findings=(rules.judge_tables(raw, settings, xmin, th)
                                  + freeze_findings
                                  + ([] if bloat_unrouted else bloat_mod.judge(bloat_rows))
                                  + xidspan.findings(xmin, xid_lag)),     # 事务号跨度越过 2^31(v1.7.3)
                        holder_note=holder_note, xmin_shown=max(int(limit), 1), holders_capped=capped,
                        xid_lag=xid_lag,
                        freeze=freeze_rows, freeze_note=freeze_note,
                        table_freeze=tf_rows, table_freeze_note=tf_note, table_freeze_unrouted=tf_unrouted,
                        bloat=bloat_rows, bloat_note=bloat_note,
                        table_db=_routed_db(runner, dead_unrouted, bloat_unrouted or tf_unrouted),
                        dead_unrouted=dead_unrouted, bloat_unrouted=bloat_unrouted)


# ---------------------------------------------------------------------------
# 渲染：三段固定结构——风险表 → autovacuum 近期运行情况（含 GUC / worker /
# xmin 阻塞源）→ 手工清理评估。
# ---------------------------------------------------------------------------

_RULE_MEANINGS = {
    "R1": "死元组已过触发线，且这张表从未被 autovacuum 服务过，或距上次服务已经很久",
    "R2": "reloptions 里 autovacuum_enabled=false，不管死元组堆多少都不会被处理",
    "R3": "死元组比例到了门槛，且这张表大到值得管",
    "R4": "更老的事务/复制槽还在，现在跑 VACUUM 也回收不掉",
}
_BLOCKED = rules.RULE_NAMES["R4"]


def _rule_names(codes) -> str:
    """报告里只写规则名,不写 R1~R4 编号(编号只在内部判定用)。"""
    return "、".join(rules.RULE_NAMES.get(c, c) for c in codes)

# 逐表判定用得到的 GUC 之外，报告里还要单独摆出来的「关键 GUC」——
# 名字来自 pg_settings 实测（见 SKILL.md）。有的名字在个别内核上可能不
# 存在，缺失时明说「未取到」，不能悄悄跳过那一行（跳过会被读成没查）。
_KEY_GUCS = (
    ("autovacuum", "autovacuum"),
    ("autovacuum_naptime", "naptime"),
    ("autovacuum_max_workers", "max_workers"),
    ("autovacuum_mode", "mode"),
    ("autovacuum_vacuum_threshold", "threshold"),
    ("autovacuum_vacuum_scale_factor", "scale_factor"),
)

_XMIN_SOURCE_LABELS = {
    "xmin_holder": "持有 xmin 的事务",
    "long_xact": "长事务",
    "prepared_xact": "两阶段（prepared）事务",
    "replication_slot": "复制槽",
}


def _dead_ratio_pct(row: dict) -> float:
    live = as_float(row.get("n_live_tup"))
    dead = as_float(row.get("n_dead_tup"))
    denom = live + dead
    if denom <= 0:
        return 0.0
    return dead / denom * 100.0


def _last_autovac_display(row: dict) -> str:
    """last_autovacuum_age_s 为 NULL（协议里是空串）代表「从未被 autovacuum
    服务过」，为 0 代表「刚跑完」——两个相反的事实，绝不能用 `or` 类写法
    把 0 吞成「未知/从未」。"""
    age = row.get("last_autovacuum_age_s")
    if is_null(age):
        return "从未运行"
    return "%.0f 秒前" % as_float(age)


def _running_display(t: dict) -> str:
    secs = t.get(inflight.RUNNING_KEY)
    return "" if secs is None else "（autovacuum 清理中，已运行 %.0f 秒）" % as_float(secs)


def _cleaning_over_line(t: dict) -> bool:
    """超了触发线、但 autovacuum 正在清它(R1 因此不报)、别的规则也没命中:不能归进「未超触发线观察表」。"""
    return (not t["hits"] and t.get(inflight.RUNNING_KEY) is not None
            and as_float(t.get("n_dead_tup")) > as_float(t.get("trigger_line")))


def _hits_cell(t: dict) -> str:
    if t["hits"]:
        return _rule_names(t["hits"]) + _running_display(t)
    return "无（已超触发线，" + _running_display(t)[1:]


def _risk_table_section(rep: VacuumReport) -> str:
    if rep.dead_note or rep.dead_unrouted:
        text = "## 风险表\n\n"
        if rep.dead_unrouted:
            text += "> " + POSTGRES_NOTE + rep.dead_unrouted + "。不能说明业务库没有死元组风险表。\n"
        text += rep.dead_note + "\n"
        if rep.partial_tables:
            data = []
            for t in rep.partial_tables:
                pct = "未知" if t["n_live_tup"] is None else "%.1f%%" % _dead_ratio_pct(t)
                data.append([t["schema"] + "." + t["table"],
                             str(t["n_live_tup"]) if t["n_live_tup"] is not None else "未知",
                             str(t["n_dead_tup"]), pct, t.get("last_autovacuum") or "未知",
                             t.get("last_vacuum") or "未知"])
            text += render.table(["表", "活元组", "死元组", "死元组比例", "上次自动清理", "上次手工清理"], data)
        elif rep.dead_source:
            text += "未取得可用的表统计。\n"
        return text
    risk = [t for t in rep.tables if t["hits"] or _cleaning_over_line(t)]
    obs = [t for t in rep.tables if not t["hits"] and not _cleaning_over_line(t)
           and as_float(t.get("n_dead_tup")) > 0]
    parts: list[str] = []
    if not risk:
        parts.append("## 风险表\n\n未发现死元组风险表 —— 查询正常返回，当前没有超过阈值的表。\n")
    if risk:
        rows = []
        for t in risk:
            name = "%s.%s" % (t.get("schema"), t.get("table"))
            live = as_float(t.get("n_live_tup"))
            dead = as_float(t.get("n_dead_tup"))
            size_mb = as_float(t.get("table_bytes")) / MB
            rows.append([
                name, "%d" % int(live), "%d" % int(dead),
                "%.1f%%" % _dead_ratio_pct(t), "%.0f MB" % size_mb,
                "%.0f" % t["trigger_line"], _last_autovac_display(t),
                _hits_cell(t),
            ])
        parts.append(("" if rep.dead_unrouted else "## 风险表\n\n") + render.table(
            ["表", "活元组", "死元组", "死元组比例", "表大小", "触发线",
             "last_autovacuum", "命中规则"], rows))
    if obs:
        obs_rows = []
        for t in obs[:5]:
            name = "%s.%s" % (t.get("schema"), t.get("table"))
            live = as_float(t.get("n_live_tup"))
            dead = as_float(t.get("n_dead_tup"))
            size_mb = as_float(t.get("table_bytes")) / MB
            relopts = str(t.get("reloptions") or "").strip() or "沿用库默认"
            obs_rows.append([
                name, "%d" % int(live), "%d" % int(dead),
                "%.2f MB" % size_mb, "%.0f" % t["trigger_line"],
                relopts, _last_autovac_display(t),
            ])
        parts.append("\n### 未超触发线观察表（暂无需手工处理）\n\n" + render.table(
            ["表", "活元组", "死元组", "表大小", "按表级参数算出的触发线",
             "表级 reloptions", "last_autovacuum"], obs_rows))
    return "\n".join(parts)


def _guc_section(rep: VacuumReport) -> str:
    rows = []
    for key, label in _KEY_GUCS:
        if key not in rep.settings:
            rows.append([label, "未取到（本实例可能没有这个 GUC）"])
            continue
        val = rep.settings[key]
        rows.append([label, "（空值）" if is_null(val) else str(val)])
    rows += autovac.cost_rows(rep.settings)
    note = autovac.throttle_note(rep.settings, rep.workers)
    return "### 关键 GUC\n\n" + render.table(["GUC", "当前值"], rows) + ("\n" + note if note else "")


def _workers_section(rep: VacuumReport) -> str:
    if WORKERS_SCRIPT in rep.unavailable:
        return "### 当前正在运行的 autovacuum worker\n\n运行信息未采集。\n"
    if not rep.workers:
        return ("### 当前正在运行的 autovacuum worker\n\n"
                "当前没有正在运行的 autovacuum 线程。\n")
    rows = []
    for w in rep.workers:
        age = w.get("xact_age_s")
        age_display = "未知" if is_null(age) else "%.0f 秒" % as_float(age)
        rows.append([str(w.get("pid")), str(w.get("sessionid")), age_display,
                    render.truncate(w.get("query") or "", 80), autovac.reason(w, rep.tables, [] if rep.table_freeze_unrouted else rep.table_freeze)])
    return "### 当前正在运行的 autovacuum worker\n\n" + render.table(
        ["pid", "sessionid", "已运行", "query", "触发原因"], rows)


def _xmin_age_display(row: dict) -> str:
    """复制槽这一路的 `xmin_age_s` 恒为空——不是取数失败，是
    `pg_replication_slots` 在这个内核上没有任何时间戳列。空值必须显示成
    「未知」，绝不能被 `as_float()` 的默认值悄悄折成 0、读成「刚连上，
    问题不大」。"""
    age = row.get("xmin_age_s")
    if is_null(age):
        return ("年龄未知（这一路没有时间戳列，算不出已经挡了多久，"
                "但它照样在挡回收，不能当成刚发生、无害）")
    return "已持续 %.0f 秒" % as_float(age)


def _blocker_cut_notes(rep: VacuumReport, shown: list) -> list:
    """事务类阻塞源被 --limit 截断、或持有者取到上限时说清楚:个数按全部算,下面只列最老的几个(v1.6.1)。"""
    out = []
    if len(shown) < len(rep.oldest_xmin):
        out.append("> 持有 xmin 的事务只列 xmin 最老的 %d 个（共 %d 个来源，--limit 调整）；"
                   "上面的个数和「%s」的判定按全部 %d 个算。两阶段事务、复制槽总是全部列出。\n"
                   % (rep.xmin_shown, len(rep.oldest_xmin), _BLOCKED, len(rep.oldest_xmin)))
    if rep.holders_capped:
        out.append("> 持有 xmin 的事务取到了上限 %d 行，可能没取全，个数可能偏少。\n" % HOLDER_FETCH_CAP)
    return out


def _lazy_vacuum_line(rep: VacuumReport) -> str:
    if not rep.lazy_vacuum:
        return ""
    return ("\n另有 %d 个会话持有事务号、但只是在做 lazy VACUUM（含 autovacuum worker：%s）—— lazy VACUUM 不挡别的 VACUUM "
            "回收死元组，没有算进上面的阻塞源，也不要去取消它们。\n\n"
            % (len(rep.lazy_vacuum), "；".join(rep.lazy_vacuum[:BLOCKERS_NAMED])))


def _waiting_line(rep: VacuumReport) -> str:
    if not rep.waiting_holders:
        return ""
    return ("\n另有 %d 个会话持有事务号、但自己正排在锁队列里（还没拿到锁）：%s。—— 它们是被挡方：快照从它开始执行时算，"
            "只挡它开始以来这一段产生的死元组，不是更早那批死元组回收不掉的原因；挡住它的会话结束、它拿到锁做完，这一段就能回收。"
            "没有算进上面的阻塞源，也不要把它们当成问题源头 —— 要看的是挡住它们的会话（锁等待用 gaussdb-lockwait 看）。\n\n"
            % (len(rep.waiting_holders), "；".join(rep.waiting_holders[:BLOCKERS_NAMED])))


def _xmin_blockers_section(rep: VacuumReport) -> str:
    """独立于任何一张表是否命中 R4——只看 `vacuum.oldest_xmin` 有没有返回
    行。见本文件头部注释与
    test_xmin_blocker_is_reported_even_when_no_table_hits_r4。"""
    lag = _waiting_line(rep) + _lazy_vacuum_line(rep) + _xid_lag_line(rep)
    note = ("> %s\n\n" % rep.holder_note) if rep.holder_note else ""
    if not rep.oldest_xmin and XMIN_SCRIPT in rep.unavailable:
        return "### 回收阻塞源\n\n阻塞源信息不完整。\n" + lag
    if not rep.oldest_xmin:
        return ("### 回收阻塞源（长事务 / 两阶段事务 / 复制槽）\n\n" + note +
                "当前没有发现阻塞死元组回收的长事务、两阶段事务或复制槽"
                + ("（持有 xmin 够久的事务都是下面排在锁队列里的被挡方）" if rep.waiting_holders
                   else "（持有 xmin 的事务都在正常并发范围内）") + "。\n" + lag)
    shown = rules.shown_blockers(rep.oldest_xmin, rep.xmin_shown)
    lines = [
        "### 回收阻塞源（长事务 / 两阶段事务 / 复制槽）\n",
        note.rstrip("\n") + ("\n" if note else ""),
        "发现 %d 个可能阻塞死元组回收的来源——只要它们存在，`VACUUM` 就"
        "无法回收这些快照仍可能用到的死元组，与本报告风险表里有没有表"
        "命中「%s」无关：\n" % (len(rep.oldest_xmin), _BLOCKED),
    ] + _blocker_cut_notes(rep, shown)
    for x in shown:
        source = x.get("source", "?")
        label = _XMIN_SOURCE_LABELS.get(source, source)
        identifier = x.get("identifier", "?")
        if source == "xmin_holder":       # 标识已是整句(会话、应用、用户),不再套「标识」
            line = "- %s：%s —— `VACUUM` 无法回收它快照之前产生的死元组" % (identifier, _xmin_age_display(x))
        else:
            line = ("- %s（标识 %s）：%s —— `VACUUM` 无法回收它快照之前产生的死"
                    "元组" % (label, identifier, _xmin_age_display(x)))
        # detail 带着 usename/state/query 之类的原始上下文——不只是给人看
        # 的补充信息：它也是唯一能证明"这一行确实是一个独立于取数会话
        # 本身的真实事务"的证据。见 tools/matrix_vacuum.py 的
        # 「gsql 不自证阻塞源」用例：不能只查 pid 是否还活着就判定，某些
        # 环境下（本实例 pid/线程号池很小、回收很快）一个已经关闭的自证
        # 连接留下的 pid 可能在检查这一刻已经被别的、完全无关的新连接
        # 复用，单看 pid 活不活会给出假阳性的"通过"。
        detail = x.get("detail")
        if not is_null(detail):
            line += "（%s）" % render.truncate(str(detail), 240)
        if x.get("is_oldest"):
            line += " —— **持有当前最老的 xmin**"
        if source == "replication_slot" and not is_null(detail):   # 差值对照 2^31 / 2^32(v1.7.3,xidspan.py)
            span = xidspan.slot_note(identifier, detail, _next_xid(rep))
            line += "\n  - " + span if span else ""
        lines.append(line)
    lines.append("")
    return "\n".join(lines) + lag


def _next_xid(rep: VacuumReport):
    """下一个事务号(取第一个节点的读数;没取到为 None)。"""
    return next((b for r in rep.xid_lag or [] if (b := as_float(r.get("next_xid")))), None)


def _xid_lag_line(rep: VacuumReport) -> str:
    """最老 xmin 落后下一个事务号多少:给「xmin 推不动」一个量;超过 2^31 / 2^32 时直接写出对照(v1.7.3)。"""
    out = []
    for r in rep.xid_lag or []:
        a, b = as_float(r.get("oldest_xmin")), as_float(r.get("next_xid"))
        if a and b and b >= a:
            out.append("%s 落后 %s 个%s" % (r.get("node") or "本节点", "{:,}".format(int(b - a)), xidspan.lag_note(a, b)))
    if not out:
        return ""
    return "\n最老 xmin 落后下一个事务号:%s(几百、几千是正常并发;持续涨到几十万以上,说明有事务长时间不结束)。\n" % "；".join(out)


def _i64(n: int) -> str:
    """事务号这种量级必须带千分位 —— 148366977 和 1483669770 裸着看一眼分不出差一个数量级。"""
    return "{:,}".format(int(n))


def _freeze_section(rep: VacuumReport) -> str:
    """冻结水位。按百分比列出每个库,并把这个内核的语义写清楚。

    **那句「不会像 PostgreSQL 那样停写」必须留着。** 读报告的 DBA 多数是
    PG 背景,看到「冻结水位 85%」第一反应是「库要停写了」,会去做一次没必要的
    停机抢救。这个内核是 64 位事务号,实测 `autovacuum_freeze_max_age` 默认
    4000000000(超过 2^31)、也没有 xid_stop_limit —— 真实后果是全表冻结扫描
    的 IO 风暴与 clog 不能截断,不是停写。
    """
    if rep.freeze_note:
        return "\n### 事务号冻结水位\n\n> " + rep.freeze_note + "\n"
    if not rep.freeze:
        return ""
    rows = []
    for r in rep.freeze:
        pct = freeze_mod.freeze_pct(r)
        rows.append([str(r.get("datname", "")),
                     _i64(as_float(r.get("freeze_age")) or 0),
                     _i64(as_float(r.get("max_age")) or 0),
                     "算不出" if pct < 0 else "%.1f%%" % pct])
    worst = freeze_mod.worst_pct(rep.freeze)
    head = "最高 %.1f%%" % worst if worst >= 0 else "算不出占比"
    return ("\n### 事务号冻结水位（%s）\n\n"
            "> 占比到 100%% 时 autovacuum 会对大表做**全表冻结扫描** —— 不择时的 IO 风暴，"
            "现场表现是「某天夜里突然很慢，却没有慢 SQL、没有锁」；水位不推进时事务状态文件"
            "也一直清理不掉、持续占盘。\n"
            "> **本内核是 64 位事务号，不会像 PostgreSQL 那样到 2^31 就拒绝写入** —— "
            "看到占比高不必做停机抢救，在低峰期手工 `VACUUM FREEZE` 即可。\n\n"
            % head + render.table(["库", "水位", "max_age", "占比"], rows))


# 有回收阻塞源时膨胀一节补一句(v1.7.2 rc9):先处理阻塞源、等下一轮清理,不拿 VACUUM FULL 当这时的处置
BLOAT_BLOCKED = ("> 现在有回收阻塞源（见「回收阻塞源」一节）：先处理它、等下一轮清理把死元组清掉再看膨胀，"
                 "这时不要做 `VACUUM FULL` —— 阻塞源还在时它同样清不掉这些死元组，还要锁表。\n")


def _bloat_section(rep: VacuumReport) -> str:
    """膨胀估算。**估不出来的那些也要列出来并说明原因** —— 不列等于让人
    以为所有表都估过了,而恰恰是统计陈旧的那几张表最可能真的在膨胀。
    """
    if rep.bloat_note:
        return "\n### 表膨胀（估算）\n\n> " + rep.bloat_note + "\n"
    where = ""
    if rep.bloat_unrouted:
        where = ("> " + POSTGRES_NOTE + rep.bloat_unrouted + "。\n"
                 "> 页数、行数按库各记一份，postgres 库里没有业务表 —— 这里查不到（或只列出 postgres 库自己的表）"
                 "**不等于业务库没有膨胀**。\n")
        if not rep.bloat:
            return "\n### 表膨胀（估算）\n\n" + where + "\n业务库这次没有估算。\n"
    if not rep.bloat:
        return ""
    ests = [bloat_mod.estimate(r) for r in rep.bloat]
    sized = [e for e in ests if e.pct is not None]
    sized.sort(key=lambda e: e.pct, reverse=True)
    out = ("\n### 表膨胀（估算）\n\n" + (where + ">\n" if where else "") +
           "> **这是估算，不是测量** —— 本内核没装 `pgstattuple`，只能按「行数 × 平均行宽」"
           "推算应占空间，误差来自 fillfactor、已删列、TOAST 外联。\n"
           "> 和死元组比例是**两件事**：死元组高 → `VACUUM` 能回收；"
           "死元组低而这里高 → 空间已经膨出去了，`VACUUM` 不还盘，"
           "要 `VACUUM FULL` 或重建（**都锁表**，须安排窗口）。\n" + (BLOAT_BLOCKED if rep.oldest_xmin else "") + "\n")
    if sized:
        rows = [[e.name, _mb(e.real_bytes), _mb(e.expect_bytes or 0), "%.0f%%" % e.pct]
                for e in sized[:10]]
        out += render.table(["表", "真实", "估算应占", "估算膨胀"], rows)
    else:
        out += "没有一张表估得出来（原因见下）。\n"
    skipped = bloat_mod.skipped(rep.bloat)
    if skipped:
        out += "\n估不了的表（**不是没问题，是没有依据**）：\n\n"
        for e in skipped[:8]:
            out += "- `%s`：%s\n" % (e.name, e.reason)
    return out


def _mb(n: int) -> str:
    return bloat_mod._mb(n)


def _table_freeze_section(rep: VacuumReport) -> str:
    """库级水位之后下钻到表(table_freeze.py)。三种降级各有说法:取不到、没切到业务库、没取到行。"""
    if not (rep.table_freeze or rep.table_freeze_note or rep.table_freeze_unrouted):
        return ""
    return table_freeze_mod.section(rep.table_freeze, rep.table_freeze_note, rep.table_freeze_unrouted,
                                    POSTGRES_NOTE, rep.freeze, freeze_mod.freeze_pct)


def _autovac_status_section(rep: VacuumReport) -> str:
    return ("\n## autovacuum 近期运行情况\n\n" + _guc_section(rep) + "\n" +
            _workers_section(rep) + "\n" + _xmin_blockers_section(rep) +
            _freeze_section(rep) + _table_freeze_section(rep) + _bloat_section(rep))



def _freeze_due(rep: VacuumReport) -> float:
    """冻结水位到了该主动手工冻结的程度时返回最高占比:库级到告警线(freeze.FREEZE_PCT_WARN),
    或业务库下钻里有表到了强制冻结阈值;都没到返回 -1。"""
    worst = freeze_mod.worst_pct(rep.freeze) if not rep.freeze_note else -1.0
    tables = [] if (rep.table_freeze_note or rep.table_freeze_unrouted) else rep.table_freeze
    top = max([table_freeze_mod.pct(r) for r in tables or []] + [-1.0])
    if worst >= freeze_mod.FREEZE_PCT_WARN or top >= 100.0:
        return max(worst, top)
    return -1.0


def _freeze_pointer(rep: VacuumReport) -> str:
    """死元组规则之外,冻结水位要手工处置时接的一句(1.6.2):免得结语写成「没有需要手工介入的表」,
    和上一节「事务号冻结水位」的手工 VACUUM FREEZE 处置自相矛盾。"""
    due = _freeze_due(rep)
    if due < 0:
        return ""
    return ("**但冻结水位已到 %.1f%%（到 %.0f%% 就该在低峰期主动冻结）—— 见上文「事务号冻结水位」"
            "的手工 `VACUUM FREEZE` 处置（需人工执行），不能说没有需要手工介入的地方。**\n"
            % (due, freeze_mod.FREEZE_PCT_WARN))


# R4 命中时紧跟的两点(v1.7.2 rc9):曾有回答写成「事务断开后，正在跑的 autovacuum 就能继续回收」(说反了),
# 或照膨胀一节去评估 VACUUM FULL;另把根治写成一套(持有方及时提交、空闲事务超时、最老事务告警)
R4_FOLLOWUP = ("> 不要用 `VACUUM FULL` 代替：挡住回收的事务还在时它同样清不掉这些死元组，还要锁表。"
               "挡住回收的事务结束后，正在跑的这一轮清理也清不掉（能回收到哪儿在这一轮开始时就定下了），"
               "要等下一轮清理（autovacuum 下一轮或之后手工 VACUUM）才见效，复查放在下一轮之后。"
               "根治：持有方在业务完成时及时提交或开自动提交，由 DBA 评估设空闲事务超时，巡检加最老事务时长的告警。\n\n")


def _manual_cleanup_section(rep: VacuumReport) -> str:
    """逐表列出命中了哪几条规则及各自含义。

    findings（rules.judge_tables() 的产出）不带表标识——Finding 的字段里
    没有 schema/table，多张表命中同一条规则时无法从 findings 反查是哪一张，
    所以这里改用 `rep.tables`（自带 hits）直接渲染，不经过 findings。
    """
    risk = [t for t in rep.tables if t["hits"]]
    lines = ["\n## 手工清理评估\n"]
    if rep.dead_note and not rep.dead_unrouted:
        return lines[0] + "统计信息不完整，无法判断是否需要手工清理。\n"
    if not risk and rep.dead_unrouted:
        lines.append("postgres 库里没有命中清理规则的表；死元组这次没在业务库上查（原因见「风险表」一节），"
                     "**不能据此说业务库没有需要手工介入的表**。\n")
        return "".join(lines)
    if not risk:
        lines.append("没有表命中死元组规则 —— 不需要为死元组手工 VACUUM。")
        lines.append(_freeze_pointer(rep) or "当前没有需要手工介入的表。\n")
        return "".join(lines)
    if any("R4" in t["hits"] for t in risk):
        lines.append(
            "> **命中「%s」的表：其死元组回收被更老的事务/复制槽挡住 —— "
            "先处理该事务，现在跑 VACUUM 不会有效果，再看其余规则。**\n" % _BLOCKED)
        lines.append(R4_FOLLOWUP)
    for t in risk:
        name = "%s.%s" % (t.get("schema"), t.get("table"))
        detail = "、".join("「%s」（%s）" % (rules.RULE_NAMES.get(c, c), _RULE_MEANINGS.get(c, ""))
                          for c in t["hits"])
        lines.append("- **%s** 命中%s\n" % (name, detail))
    pointer = _freeze_pointer(rep)
    return "".join(lines) + ("\n" + pointer if pointer else "")


def _outcomes(rep):
    result = {script: "该项未核实。" for script in rep.unavailable}
    if rep.dead_source:
        result[DEAD_SCRIPT] = ("%s 补回死元组统计，列出 %d 行，仅限返回范围。" %
                               (rep.dead_source, len(rep.partial_tables)) if rep.partial_tables
                               else "%s 返回空，死元组未核实。" % rep.dead_source)
    result.update(rep.recovered)
    if WORKERS_SCRIPT in rep.unavailable:
        result[WORKERS_SCRIPT] = "清理线程运行信息未采集，是否正在清理未知。" + rep.recovered.get(WORKERS_SCRIPT, "")
    return result


def render_markdown(rep: VacuumReport) -> str:
    out = ["# 死元组 / autovacuum 健康度评估\n"]
    if rep.unavailable:
        out.extend("> " + v for v in rep.unavailable.values())
    if rep.table_db and not rep.dead_note:
        out.append("> 死元组、膨胀估算、表级冻结年龄在业务库「%s」上取（GUC、worker、回收阻塞源、库级冻结水位是整个实例的）。\n"
                   % rep.table_db)
    out.append(_risk_table_section(rep))
    out.append(_autovac_status_section(rep))
    # 本行知识库对这些发现怎么说 —— 放在「手工清理评估」之前:处置以本行的先例与口径为首选依据。
    # 只在 markdown 里查:health 用 --format json 拉本脚本,会对汇总后的发现统一检索(见 common/kbsection.py)。
    out.append("\n" + kbsection.markdown(rep.findings))
    out.append(_manual_cleanup_section(rep))
    return "\n".join(out)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="vacuum.py",
        description="死元组 / autovacuum 健康度评估（只评估，不执行 VACUUM）")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--limit", type=int, default=20, help="风险表返回条数上限")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)

    try:
        # Guard:认出没登记 / 还是旧版本的脚本,与健康检查同一口径(v1.5.9,common/grmp/stale.py)
        runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        rep = collect(runner, args.limit, default_thresholds())
    except (common.DBError, access.QueryError) as exc:
        stale.record(runner, args.conn)
        print(stale.error_line(runner, exc), file=sys.stderr)
        return 2
    stale.record(runner, args.conn)
    try:
        if args.format == "json":
            text = stale.json_with(findings_to_json(rep.findings, skill=SKILL), runner.found)
            if rep.dead_note or rep.dead_unrouted or rep.unavailable or rep.recovered:
                payload = json.loads(text)
                payload["collection"] = {"missing": rep.unavailable, "source": rep.dead_source, "outcomes": _outcomes(rep),
                                         "note": rep.dead_unrouted or rep.dead_note, "rows": rep.partial_tables}
                text = json.dumps(payload, ensure_ascii=False, indent=2)
            print(text)
        else:
            print(stale.prepend(render_markdown(rep), runner.found, outcomes=_outcomes(rep)), end="")
        return 0
    except (ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
