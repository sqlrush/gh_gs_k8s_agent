"""Tunable WDR deterministic-finding thresholds — port of wdr/thresholds.go.

OLTP-oriented; v1 has no override flag (parity with the Go version).
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass


@dataclass(frozen=True)
class Thresholds:
    top_sql_dbtime_notice: float = 30   # 单条 SQL 占窗口 DB time %
    top_sql_dbtime_warn: float = 50
    top_sql_dbtime_crit: float = 80
    top_sql_low_cpu_ratio: float = 0.10  # CPU/elapsed 低于此 → 时间不在 CPU 上,再按数据 IO 分流(见下两项)
    # CPU 极低时再看数据 IO 占自身耗时多少(2026-12-08 v1.6.1,wdr_lowcpu.py):
    # 原来 CPU 一低就断言「阻塞/睡眠主导」,可读盘慢的语句也是 CPU 低 —— 单次耗时大半在读盘的语句
    # 也会被说成在等锁。IO 不低于 io_bound → 读盘主导;IO 低于 low_io(其余七成以上既不在 CPU 也不在读盘)
    # → 才是阻塞/睡眠主导;介于两者之间或取不到 IO 分项 → 只说时间去向待定,不断言是锁。
    top_sql_io_bound_ratio: float = 0.5
    top_sql_low_io_ratio: float = 0.2
    # 「等了很久而 CPU≈0」要能**独立**报出来,不挂在占比门槛后面。
    # 2026-10-17 实测:榜首那条等了 5963 秒、CPU 0.03 秒,占 DB time 25.4% —— 没够 30% 的线,
    # 于是整个 Top SQL 维度一条发现都没出、判成健康。而「等几千秒、CPU 近零」本身就是
    # 被锁住的典型信号,和它占 DB time 多少无关。
    top_sql_low_cpu_min_elapsed_s: float = 60
    # CPU 占自身耗时高于此 → 这条语句是在**真干活**(算、排序、扫数据),
    # 不是被锁住 —— 该看执行计划。与 low_cpu 那条是一对:
    # 两种语句的下一步完全不同(一个去 sqltune,一个去 lockwait),
    # 报告必须把它们分开,否则用户拿着「锁受害者」去调执行计划,方向就错了。
    top_sql_cpu_heavy_ratio: float = 0.5
    # Top SQL 入榜门槛(2026-12-01 v1.5.5 噪音报告 N8):耗时占窗口 DB time 低于此 % 的不上榜。
    # 依据:① 一条语句占 DB time 不到 0.5%,把它整条优化掉也只省下不到 0.5% 的负载,对这个窗口「为什么慢」
    # 没有解释力;现场报告里 0.03 秒的条目照样占着榜位,读的人还得逐行排除。② 默认 10 行的榜要全部达标,
    # 合计也只覆盖 5% 的 DB time,门槛再高会把「负载分散、没有单条主导」的窗口截成空榜,再低则挡不住噪音。
    # 只在拿到真实 DB time 时生效(分母退成本榜合计时不截);各维度元凶(CPU / 溢出 / 物理读 / 调用)照常从
    # 耗时前 200 条里找,不在榜上的仍按「榜外·X冠军」另列。
    top_sql_min_dbtime_pct: float = 0.5
    # CPU 占 DB time 低于此 → 这个窗口的时间主要花在等待上,不是在干活。
    # 取 30% 与 gaussdb-waitevent/scripts/dbtime.py 的 _IO_HEAVY_RATIO 对齐,
    # 免得两个 skill 对同一个窗口给出不一样的口径。
    cpu_share_notice: float = 30
    rollback_pct_notice: float = 5      # 回滚率 %
    rollback_pct_warn: float = 15
    rollback_floor: int = 1000          # 事务总数下限才判回滚率
    deadlock_notice: int = 1            # 窗口内死锁数
    deadlock_warn: int = 5
    cache_hit_notice: float = 99        # 缓存命中率 %（低于即告）
    cache_hit_warn: float = 95
    temp_spill_notice: int = 512 << 20  # 临时文件溢出字节
    temp_spill_warn: int = 2 << 30
    wait_skew_notice: float = 40        # 单一非空闲等待类占比 %
    wait_skew_warn: float = 60
    ckpt_req_notice: float = 30         # checkpoint_req 占比 %
    ckpt_req_warn: float = 50
    # 解析 + 生成计划占 DB time 的 %(2026-12-09,试跑发现:collect 取了实例时间模型却只用 DB time、CPU 两项,
    # 硬解析暴涨在报告里一个字都没有;见 wdr_timemodel.py)。走计划缓存的 OLTP 负载这两项通常只占几个百分点。
    # 占比不低于 notice、且较上一窗口涨到 rise_factor 倍以上 → 提示;不低于 warn 且同样上涨 → 警告;
    # 没有上一窗口可比时,只在占比不低于 warn 时提示(并写明没比较)。上一窗口占比稳定在高位不报:那是负载本来的样子。
    parse_plan_share_notice: float = 5
    parse_plan_share_warn: float = 15
    parse_plan_rise_factor: float = 3.0
    # 「DB time 元凶」要和上一窗口比(2026-12-09,试跑发现:窗口里耗时第一的语句被直接标成 DB time 元凶,
    # 而它的调用次数、物理读与上一窗口都一样,DB time 上升是全体一起变慢;见 wdr_culprit.py)。
    # 每秒 DB time 较上一窗口涨了不少于 dbtime_rise_pct % 才判断「上升来自谁」;
    # 单条语句的耗时增量占 DB time 增量不少于 dbtime_culprit_delta_share 才点名(大头 = 过半);
    # 榜首调用次数、物理读与上一窗口相差都在 culprit_flat_tolerance_pct % 以内算持平,单次耗时涨过这个幅度算变慢;
    # 两个窗口都在的语句里,单次耗时变慢的不少于 broad_slow_fraction 才说「全体一起变慢」。
    dbtime_rise_pct: float = 20
    dbtime_culprit_delta_share: float = 0.5
    culprit_flat_tolerance_pct: float = 20
    broad_slow_fraction: float = 0.5


def default_thresholds() -> Thresholds:
    return Thresholds()
