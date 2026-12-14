"""连到备库、本机回放落后时:此刻有没有查询可能挡住回放(v1.6.2)。

**为什么要查。** 原来 STANDBY_REPLAY_LAG 的证据一律写「先看本机上运行时间长的查询（报表类）是否与回放冲突」。
试跑发现:备机磁盘慢、本机一条长查询都没有时,这句照样出现,把读报告的人引去找并不存在的报表查询。
回放被挡住要有一个**正在跑、持着快照或锁**的查询;没有它,回放慢就是本机回放能力 / 磁盘的事。

**取数复用 health.long_xact,参数与慢 SQL 维度(running_sql.py)相同** —— 完整巡检里同一次取数由
snaprunner.py 复用,不多调一次;只取复制维度时才单独取。

按此刻的事实说:
  · 有事务已持续超过阈值的会话 → 点名最长的几个(pid、账号、状态、已持续多久),早于最后回放事务开始的写明;
  · 没有 → 写明本机此刻没有长查询,回放慢不是被查询挡住,方向是本机回放与磁盘 IO;
  · 取不到 → 写明没核实,不下结论。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import List, Optional, Sequence

import running_sql
from thresholds import Thresholds, go_duration
from util import HINT_MARK, summarize_err, trunc

from common import access  # noqa: E402
from common.grmp.values import is_null  # noqa: E402

# 点名几个会话
MAX_NAMED = 3
_STATES = ("active", "idle in transaction")

NO_QUERY = ("本机此刻没有事务持续超过 %s 的会话，回放慢不是被本机查询挡住；"
            "方向是本机回放跟不上（备机磁盘 IO、CPU，由运维核对），同步备时这块盘也会拖慢主库提交")
UNVERIFIED = "本机此刻在跑的查询没取到（%s），是否有查询挡住回放未核实"
ACTION = "这些会话是否与回放冲突、要不要结束，由 DBA 评估后执行"


def _secs(row: dict, key: str) -> float:
    value = row.get(key)
    return 0.0 if is_null(value) else float(value)


def long_sessions(rows: Sequence, floor_s: int) -> List[dict]:
    """事务已持续 ≥ floor_s 秒的会话(执行中 / 事务内空闲都算 —— 都持着快照),最久的在前。"""
    hit = [r for r in rows or [] if isinstance(r, dict) and r.get("state") in _STATES
           and _secs(r, "xact_age_s") >= floor_s]
    return sorted(hit, key=lambda r: -_secs(r, "xact_age_s"))


def _one(row: dict, replay_delay_s: Optional[int]) -> str:
    age = _secs(row, "xact_age_s")
    early = "，早于最后回放的事务开始" if replay_delay_s is not None and age >= replay_delay_s else ""
    return "pid %s（%s，%s）事务已持续 %.0f 秒%s：%s" % (
        row.get("pid"), row.get("usename") or "?", row.get("state"), age, early,
        trunc(str(row.get("query") or ""), 60))


def describe(rows: Sequence, floor_s: int, replay_delay_s: Optional[int], streaming_delay: str) -> str:
    """long_xact 的行 → 证据里的一段话。纯函数。"""
    hit = long_sessions(rows, floor_s)
    if not hit:
        return NO_QUERY % go_duration(floor_s)
    named = "；".join(_one(r, replay_delay_s) for r in hit[:MAX_NAMED])
    more = "等 %d 个" % len(hit) if len(hit) > MAX_NAMED else ""
    wait = "，max_standby_streaming_delay=-1 时与回放冲突的查询会让回放一直等" if streaming_delay == "-1" else ""
    return "本机有事务持续超过 %s 的会话%s：%s%s；%s" % (go_duration(floor_s), more, named, wait, ACTION)


def evidence(runner, th: Thresholds, replay_delay_s: Optional[int], streaming_delay: str) -> str:
    """取本机此刻的会话并给出那段话;取不到时说未核实。"""
    try:
        rows = runner.run(running_sql.SCRIPT, {"limit": running_sql.RUNNING_FETCH})
    except access.QueryError as exc:
        reason = trunc(summarize_err(exc).partition(HINT_MARK)[0].strip(), 80)
        return UNVERIFIED % reason
    return describe(rows or [], th.standby_query_notice, replay_delay_s, streaming_delay)
