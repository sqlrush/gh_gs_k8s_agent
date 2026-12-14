"""Top SQL 榜首「高耗时但 CPU 极低」的分流:读盘主导 / 阻塞睡眠主导 / 去向待定(2026-12-08 v1.6.1)。

**为什么要分流。** 原来的判定只比 CPU 和总耗时:CPU 占比低于 10% 就一律写「阻塞/睡眠主导(锁/等待/pg_sleep)」。
可 CPU 低的语句不一定在等锁 —— 读盘慢的也是 CPU 低:单次耗时大半花在读盘的语句,
报告却说它在等锁,把读的人引到 lockwait 上,方向就错了。所以 CPU 低时再看**数据 IO** 占多少:

  · IO 占大头(≥ top_sql_io_bound_ratio)        → WDR_TOPSQL_IO_BOUND:读盘主导,看物理读、缓存命中与执行计划;
  · IO 也低(< top_sql_low_io_ratio)             → WDR_TOPSQL_LOW_CPU:剩下的才是锁 / 等待 / 睡眠,阻塞睡眠主导;
  · IO 介于两者之间,或数据 IO 分项取不到       → WDR_TOPSQL_LOW_CPU_UNCLEAR:只说时间不在 CPU 上,不断言是锁。

**数据 IO 从哪来。** wdr.top_sql 只带 CPU,不带数据 IO。不新增白名单脚本,改用白名单里已有的
diag.sql_baseline_compare(v1.6.0 起导入;快照窗口两端求差的口径与 wdr.top_sql 一致,也按 sql_id / 用户 / 节点
配对,带 cur_io_ms)。它本来是「故障窗对基线窗」:这里把基线窗也传成本窗口,增量列全为 0,排序就退成按本窗口
DB time 降序,榜首那条必在前几行。本行白名单还是 v1.6.0 之前的、取数失败、本窗口两端配不齐时,都按「取不到」处理。
只有榜首真的 CPU 极低时才多取这一次,其余情况不多发查询。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Callable, Optional, Tuple

from common import access
from model import DIM_TOPSQL, Finding, Severity
from util import i64, summarize_err

IO_SPLIT_SCRIPT = "diag.sql_baseline_compare"
# 榜首按本窗口耗时排第一,换成按 DB time 排也只会差几名;取 50 行足够,又不把结果撑大
IO_SPLIT_LIMIT = 50

CODE_IO_BOUND = "WDR_TOPSQL_IO_BOUND"
CODE_BLOCKED = "WDR_TOPSQL_LOW_CPU"
CODE_UNCLEAR = "WDR_TOPSQL_LOW_CPU_UNCLEAR"

IoLookup = Callable[[str], Tuple[Optional[int], str]]


def _ms_to_us(value) -> Optional[int]:
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    try:
        us = round(float(text) * 1000)
    except ValueError:
        return None
    return us if us >= 0 else None


def io_split_us(runner, begin: int, end: int, sql_id: str) -> Tuple[Optional[int], str]:
    """这条语句在本窗口(begin → end 两个快照)的数据 IO 微秒数;取不到时返回 (None, 原因)。"""
    params = {"cur_b": begin, "cur_e": end, "base_b": begin, "base_e": end, "limit": IO_SPLIT_LIMIT}
    try:
        rows = runner.run(IO_SPLIT_SCRIPT, params)
    except access.QueryError as exc:
        return None, summarize_err(exc)
    row = next((r for r in rows or [] if str(r.get("sql_id", "")).strip() == str(sql_id)), None)
    if row is None:
        return None, "本窗口两端快照里这条语句的数据 IO 配不齐"
    io_us = _ms_to_us(row.get("cur_io_ms"))
    if io_us is None:
        return None, "这条语句的数据 IO 计数为空或回退"
    return io_us, ""


def is_candidate(t_elapsed: int, t_cpu: Optional[int], top_pct: float, db_time_us: int, th) -> bool:
    """榜首是否「高耗时但 CPU 极低」:CPU 占比低于门槛,且占 DB time 够高或绝对耗时够长。"""
    if t_cpu is None or t_elapsed <= 0:
        return False
    long_enough = t_elapsed / 1e6 >= th.top_sql_low_cpu_min_elapsed_s
    heavy = db_time_us > 0 and top_pct > th.top_sql_dbtime_notice
    return t_cpu / t_elapsed < th.top_sql_low_cpu_ratio and (heavy or long_enough)


def _pct(part: float, whole: float) -> str:
    return f"{100.0 * part / whole:.1f}%" if whole > 0 else "?"


def finding(item: tuple, brief: str, io_us: Optional[int], why_missing: str, th) -> Finding:
    """按数据 IO 占比分流出一条发现。item 是 Top SQL 的元组 (sql_id, query, calls, elapsed_us, cpu_us, spill_kb, phys)。"""
    sid, _query, _calls, elapsed, cpu, _spill, phys = item
    cpu_txt = _pct(cpu, elapsed)
    head = f"sqlid {sid}（{brief}）elapsed {elapsed / 1e6:.1f}s / cpu {cpu / 1e6:.1f}s"
    phys_txt = f"物理读（本窗 {i64(phys)} 块）" if phys is not None else "物理读"
    low_cpu = f"CPU<{th.top_sql_low_cpu_ratio * 100:.0f}%"
    if io_us is None:
        return Finding(
            DIM_TOPSQL, CODE_UNCLEAR, Severity.NOTICE, "高 DB time 但 CPU 极低（时间去向待定）",
            f"CPU 仅占其耗时 {cpu_txt}（数据 IO 分项取不到）", low_cpu,
            f"{head} → 时间不在 CPU 上，可能在读盘，也可能在锁等待或睡眠上"
            f"（数据 IO 分项取不到：{why_missing}）；对照本报告的等待类、{phys_txt}与缓存命中率再定，不能直接当成锁",
            sql_id=sid)
    io_ratio = io_us / elapsed if elapsed > 0 else 0.0
    other = max(0.0, 1.0 - (cpu + io_us) / elapsed) if elapsed > 0 else 0.0
    head = f"{head} / 数据 IO {io_us / 1e6:.1f}s"
    if io_ratio >= th.top_sql_io_bound_ratio:
        return Finding(
            DIM_TOPSQL, CODE_IO_BOUND, Severity.NOTICE, "高 DB time 但 CPU 极低，时间主要在读盘",
            f"数据 IO 占其耗时 {_pct(io_us, elapsed)}，CPU {cpu_txt}",
            f"{low_cpu} 且 IO≥{th.top_sql_io_bound_ratio * 100:.0f}%",
            f"{head} → IO 主导（读盘），不是被锁住；看这条的{phys_txt}与缓存命中率，"
            "再看执行计划是不是在大范围读冷数据；读盘多也可能是缓存被别的大扫描挤掉，对照本报告的物理读冠军",
            sql_id=sid)
    if io_ratio < th.top_sql_low_io_ratio:
        return Finding(
            DIM_TOPSQL, CODE_BLOCKED, Severity.NOTICE, "高 DB time 但 CPU 极低",
            f"CPU 仅占其耗时 {cpu_txt}，数据 IO {_pct(io_us, elapsed)}",
            f"{low_cpu} 且 IO<{th.top_sql_low_io_ratio * 100:.0f}%",
            f"{head} → 其余约 {other * 100:.0f}% 既不在 CPU 也不在读盘，"
            "阻塞/睡眠主导(锁/等待/pg_sleep)，非资源消耗；真凶看 CPU time 与等待事件",
            sql_id=sid)
    return Finding(
        DIM_TOPSQL, CODE_UNCLEAR, Severity.NOTICE, "高 DB time 但 CPU 极低（时间去向待定）",
        f"CPU 仅占其耗时 {cpu_txt}，数据 IO {_pct(io_us, elapsed)}", low_cpu,
        f"{head} → 读盘约 {io_ratio * 100:.0f}%、其余约 {other * 100:.0f}%（锁、轻量锁、网络、睡眠等都算在内），"
        f"没有单一主导项；对照本报告的等待类、{phys_txt}与缓存命中率再定，不能直接当成锁",
        sql_id=sid)


def lookup_for(runner, begin: int, end: int) -> IoLookup:
    """给 _topsql_findings 用的按 sql_id 取数据 IO 的函数(只在榜首 CPU 极低时才调用)。"""
    return lambda sql_id: io_split_us(runner, begin, end, sql_id)
