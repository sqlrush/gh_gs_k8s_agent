"""告警核实的库内取数(v1.7.0 巡检):把告警指标换成库内同一口径的「此刻值」,全部走白名单 SQL。

**累计量只看增量(设计 §3.7 第 3 条)。** CPU 时间、事务数、死锁次数、操作系统的忙 / 闲时间都是累计计数,
这里隔 SAMPLE_GAP_S 秒取两次相减;计数倒退(重启、统计重置)时不算,写明原因。不拿累计值比阈值。
主机 CPU 与库内 CPU 用同两次采样:主机口径是操作系统忙时间占比(env.os_runtime,算法同 gaussdb-health 的主机 CPU),
库内口径是时间模型 CPU_TIME 的增量占全部核的比例(health.live_counters)—— 两者并列,才分得清「主机忙」与「库忙」。

每种取数单项降级:没取到时 value 为 None,note 写原因,不抛。
"""
from __future__ import annotations

import dataclasses
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import SafeResult, safe_run
from . import alert_metrics as am

OS_RUNTIME = "env.os_runtime"
LIVE_COUNTERS = "health.live_counters"
MEMORY = "memanalyze.instance"
CONN_STATES = "health.conn_states"
OVERVIEW = "health.overview"
REPLICATION = "health.replication"
LOCK_CHAIN = "lockwait.chain"
STMT_HIST = "diag.stmt_hist_series"

SAMPLE_GAP_S = 3.0              # 两次采样至少隔这么久(同 gaussdb-health 主机 CPU 的 MIN_GAP_S)
SLOW_LOOKBACK_MIN = 10          # 慢语句看此刻之前多少分钟的每分钟平均
_SAMPLED = frozenset({am.PROBE_HOST_CPU, am.PROBE_DB_CPU, am.PROBE_TPS, am.PROBE_DEADLOCK})


@dataclasses.dataclass(frozen=True)
class Probe:
    key: str
    value: Optional[float]          # None = 没取到 / 算不出
    unit: str
    text: str                       # 一句中文:库内口径 + 数(写作可直接引用)
    script: str                     # 主要依据的白名单脚本(Fact 的 source 用)
    pct: Optional[float] = None     # 同时有比例口径时(连接数 / 上限)
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.value is not None


@dataclasses.dataclass(frozen=True)
class _Sample:
    os: Mapping[str, float]
    live: Mapping[str, float]
    at: float
    errors: Tuple[str, ...]


def take(runner: Any, keys: Sequence[str], db_now: str, *, sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic) -> Dict[str, Probe]:
    """按口径取库内此刻值。keys 取 alert_metrics.PROBE_* ;未登记的口径抛错(调用方的 bug)。"""
    unknown = sorted(set(keys) - set(_SIMPLE) - _SAMPLED)
    if unknown:
        raise ValueError("未登记的库内口径:%s" % "、".join(unknown))
    out: Dict[str, Probe] = {k: _SIMPLE[k](runner, db_now) for k in keys if k in _SIMPLE}
    if _SAMPLED & set(keys):
        first = _sample(runner, clock)
        sleep(SAMPLE_GAP_S)
        second = _sample(runner, clock)
        out.update({k: _from_samples(k, first, second) for k in keys if k in _SAMPLED})
    return out


def _sample(runner: Any, clock: Callable[[], float]) -> _Sample:
    os_res, live_res = safe_run(runner, OS_RUNTIME), safe_run(runner, LIVE_COUNTERS)
    errors = tuple("%s 没取到(%s)" % (r.script, r.reason) for r in (os_res, live_res) if not r.ok)
    return _Sample(_kv(os_res, "name", "value"), _kv(live_res, "item", "value"), clock(), errors)


def _kv(res: SafeResult, key: str, val: str) -> Dict[str, float]:
    out = {}
    for r in res.rows if res.ok else ():
        num = _num(r.get(val))
        if num is not None:
            out[str(r.get(key) or "").strip().upper()] = num
    return out


def _num(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _delta(a: Mapping[str, float], b: Mapping[str, float], key: str) -> Optional[float]:
    """两次采样的增量;缺列或计数倒退返回 None(倒退 = 重启或统计重置,不拿重置后的值相减)。"""
    if key not in a or key not in b or b[key] < a[key]:
        return None
    return b[key] - a[key]


def _from_samples(key: str, a: _Sample, b: _Sample) -> Probe:
    gap = max(b.at - a.at, 1e-6)
    why = ";".join(a.errors + b.errors)
    if key == am.PROBE_HOST_CPU:
        return _host_cpu(a, b, why)
    if key == am.PROBE_DB_CPU:
        return _db_cpu(a, b, gap, why)
    if key == am.PROBE_TPS:
        commits = [_delta(a.live, b.live, k) for k in ("XACT_COMMIT", "XACT_ROLLBACK")]
        if None in commits:
            return _missing(key, "个/秒", LIVE_COUNTERS, why or "事务计数缺列或倒退(重启 / 统计重置)")
        tps = round(sum(commits) / gap, 1)
        return Probe(key, tps, "个/秒", "库内每秒事务数(提交 + 回滚,%.0f 秒内的增量)%s 个" % (gap, tps), LIVE_COUNTERS)
    dl = _delta(a.live, b.live, "DEADLOCKS")
    if dl is None:
        return _missing(key, "次", LIVE_COUNTERS, why or "死锁计数缺列或倒退(重启 / 统计重置)")
    return Probe(key, dl, "次", "库内 %.0f 秒内新增死锁 %d 次" % (gap, dl), LIVE_COUNTERS)


def _host_cpu(a: _Sample, b: _Sample, why: str) -> Probe:
    parts = [_delta(a.os, b.os, k) for k in ("BUSY_TIME", "IDLE_TIME", "IOWAIT_TIME")]
    if None in parts or sum(parts) <= 0:
        return _missing(am.PROBE_HOST_CPU, "%", OS_RUNTIME, why or "操作系统忙 / 闲时间缺列或两次之间没涨")
    pct = round(100.0 * parts[0] / sum(parts), 1)
    return Probe(am.PROBE_HOST_CPU, pct, "%", "主机 CPU 使用率(操作系统口径)%s%%" % pct, OS_RUNTIME)


def _db_cpu(a: _Sample, b: _Sample, gap: float, why: str) -> Probe:
    cpu_us = _delta(a.live, b.live, "CPU_TIME_US")
    cpus = b.os.get("NUM_CPUS") or 0
    if cpu_us is None or cpus <= 0:
        return _missing(am.PROBE_DB_CPU, "%", LIVE_COUNTERS, why or "时间模型 CPU 时间或核数取不到")
    pct = round(100.0 * cpu_us / (gap * 1e6 * cpus), 1)
    return Probe(am.PROBE_DB_CPU, pct, "%", "库内 CPU(时间模型 CPU_TIME 增量占 %d 核)%s%%" % (cpus, pct),
                 LIVE_COUNTERS)


def _missing(key: str, unit: str, script: str, why: str) -> Probe:
    return Probe(key, None, unit, "", script, note=why)


def _memory(runner: Any, _now: str) -> Probe:
    res = safe_run(runner, MEMORY)
    mem = _kv(res, "memorytype", "memorymbytes")
    pairs = (("动态内存", "DYNAMIC_USED_MEMORY", "MAX_DYNAMIC_MEMORY"),
             ("进程内存", "PROCESS_USED_MEMORY", "MAX_PROCESS_MEMORY"))
    pcts = [(name, round(100.0 * mem[u] / mem[m], 1)) for name, u, m in pairs if mem.get(m) and u in mem]
    if not pcts:
        return _missing(am.PROBE_MEMORY, "%", MEMORY, res.reason if not res.ok else "内存明细里没有已用 / 上限两项")
    top = max(pcts, key=lambda p: p[1])
    text = "、".join("%s已用 %s%%" % p for p in pcts)
    return Probe(am.PROBE_MEMORY, top[1], "%", "库内%s(占各自上限)" % text, MEMORY)


def _active(runner: Any, _now: str) -> Probe:
    res = safe_run(runner, CONN_STATES)
    if not res.ok:
        return _missing(am.PROBE_ACTIVE, "个", CONN_STATES, res.reason)
    active = sum(_num(r.get("cnt")) or 0 for r in res.rows if str(r.get("state") or "").strip() == "active")
    return Probe(am.PROBE_ACTIVE, active, "个", "库内此刻活跃会话 %d 个" % active, CONN_STATES)


def _conn(runner: Any, _now: str) -> Probe:
    res = safe_run(runner, OVERVIEW)
    row = res.rows[0] if res.ok and res.rows else {}
    used, cap = _num(row.get("numbackends")), _num(row.get("max_conn"))
    if used is None:
        return _missing(am.PROBE_CONN, "个", OVERVIEW, res.reason if not res.ok else "概览里没有会话数")
    pct = round(100.0 * used / cap, 1) if cap else None
    tail = "(max_connections %d,占 %s%%)" % (cap, pct) if pct is not None else ""
    return Probe(am.PROBE_CONN, used, "个", "库内此刻客户端会话 %d 个%s" % (used, tail), OVERVIEW, pct=pct)


def _repl(runner: Any, _now: str) -> Probe:
    res = safe_run(runner, REPLICATION)
    if not res.ok:
        return _missing(am.PROBE_REPL, "字节", REPLICATION, res.reason)
    lags = [v for v in (_num(r.get("lag_bytes")) for r in res.rows) if v is not None]
    if not lags:
        return Probe(am.PROBE_REPL, 0.0, "字节", "库内没有下游备库在复制(或本节点是备库)", REPLICATION)
    return Probe(am.PROBE_REPL, max(lags), "字节", "库内各备库回放落后最大 %d 字节" % max(lags), REPLICATION)


def _lock(runner: Any, _now: str) -> Probe:
    res = safe_run(runner, LOCK_CHAIN)
    if not res.ok:
        return _missing(am.PROBE_LOCK, "个", LOCK_CHAIN, res.reason)
    waiting = len({str(r.get("sessionid")) for r in res.rows})
    return Probe(am.PROBE_LOCK, waiting, "个", "库内此刻在等锁的会话 %d 个" % waiting, LOCK_CHAIN)


def _slow(runner: Any, db_now: str) -> Probe:
    try:
        end = datetime.strptime(db_now, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return _missing(am.PROBE_SLOW, "条/分钟", STMT_HIST, "数据库此刻的时间写法不对:%r" % db_now)
    begin = (end - timedelta(minutes=SLOW_LOOKBACK_MIN)).strftime("%Y-%m-%d %H:%M:%S")
    res = safe_run(runner, STMT_HIST, {"begin_time": begin, "end_time": db_now, "limit": SLOW_LOOKBACK_MIN + 1})
    if not res.ok:
        return _missing(am.PROBE_SLOW, "条/分钟", STMT_HIST, res.reason)
    total = sum(_num(r.get("slow_cnt")) or 0 for r in res.rows)
    per_min = round(total / SLOW_LOOKBACK_MIN, 1)
    return Probe(am.PROBE_SLOW, per_min, "条/分钟",
                 "库内最近 %d 分钟慢语句 %d 条(每分钟 %s 条)" % (SLOW_LOOKBACK_MIN, total, per_min), STMT_HIST)


_SIMPLE: Mapping[str, Callable[[Any, str], Probe]] = {
    am.PROBE_MEMORY: _memory, am.PROBE_ACTIVE: _active, am.PROBE_CONN: _conn, am.PROBE_REPL: _repl,
    am.PROBE_LOCK: _lock, am.PROBE_SLOW: _slow,
}
