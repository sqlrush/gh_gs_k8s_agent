"""窗口模式首诊摘要补的两句(1.6.2)。

  · 时段对比命令:首诊只看等待类与事件级的增量,不知道还能用 diagnose.py compare 深挖(两段的语句、新上榜语句、
    解析耗时、参数变更、IO 事件次数与单次耗时)。有基线快照对时给一条填好快照号、照抄即可执行的命令;
  · 全体同步变慢:窗口内前几条语句调用次数都没暴涨、单次耗时一起变长时,说明是整体变慢(资源侧、库外争用等),
    不是哪一条语句造成的,免得模型挑一条语句当元凶。
两句都只在窗口模式出现;取不到快照对 / 语句对比时不写。
"""
from __future__ import annotations

from typing import Any, List, Sequence

COMPARE_HINT = "深挖时段对比（两段的语句、IO 事件次数与单次耗时、参数变更）："
SYNC_TOP = 3                    # 看窗口内前几条有基线对比的业务语句
SYNC_MIN = 2                    # 至少这么多条才谈得上「全体」
SYNC_SLOW_RATIO = 1.3           # 单次耗时都至少涨到基线的这么多倍
SYNC_DRIVERS = ("stable", "per_call_slower")    # 调用次数没有暴涨(calls_surge / both / new_sql 不算)


def compare_command(model: Any, entry: str, session_handle: str = "", ledger_path: str = "") -> str:
    """填好两段快照号的 compare 命令;时间模型没记下快照对(没有基线)时为空。"""
    cur, base = tuple(getattr(model, "window_snaps", ())), tuple(getattr(model, "baseline_snaps", ()))
    if len(cur) != 2 or len(base) != 2:
        return ""
    session = " --session %s" % session_handle if session_handle else ""
    ledger = " --ledger %s" % ledger_path if ledger_path else ""
    return "%s compare%s --cur-begin %d --cur-end %d --base-begin %d --base-end %d%s" % (
        entry, session, cur[0], cur[1], base[0], base[1], ledger)


def sync_slowdown(sqls: Sequence[Any]) -> str:
    """前几条有基线对比的业务语句调用次数都没暴涨、单次耗时同步变长时的一句话;否则为空。"""
    top = [s for s in sqls if not s.is_maintenance and s.delta_db_ms is not None][:SYNC_TOP]
    if len(top) < SYNC_MIN or any(s.driver not in SYNC_DRIVERS for s in top):
        return ""
    if any(s.avg_time_ratio is None or s.avg_time_ratio < SYNC_SLOW_RATIO for s in top):
        return ""
    ratios = "、".join("%.1f" % s.avg_time_ratio for s in top)
    return ("窗口内前 %d 条语句调用次数没有暴涨、单次耗时同步变长（分别为基线的 %s 倍）："
            "全体同步变慢，不是单条语句造成" % (len(top), ratios))


def lines(pack: Any, entry: str, session_handle: str = "", ledger_path: str = "") -> List[str]:
    """窗口模式首诊摘要的补充行(entry 是 diagnose.py 的调用前缀)。"""
    if (pack.eval_window or {}).get("mode") != "window":
        return []
    out = []
    sync = sync_slowdown(pack.sql_deltas)
    if sync:
        out.append(sync)
    explained = getattr(getattr(pack, "stop_decision", None), "code", "") == "STOP_EXPLAINED"     # 已确证、下一步直接提交时不再引去深挖
    command = "" if explained else compare_command(pack.time_model, entry, session_handle, ledger_path)
    if command:
        out.append(COMPARE_HINT + command)
    return out
