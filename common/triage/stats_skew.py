"""首诊里「大表的统计信息与实际严重不符」一路(1.6.2)。

**为什么要有。** 统计信息在整表装载还没提交时被收集(插入的行对 ANALYZE 不可见),就会被记成 0 行;表又关了自动
收集时,之后没有任何机制再收一次。优化器按统计里的行数做计划,把这张大表当成几乎没有行,读它的语句改走嵌套循环
逐行探查,一跑几个小时。首诊原先只数「近 24 小时更新过统计的表有几张」,看不出哪张表的统计是坏的;用户又先入为主
认定是上线引起的,模型拿不到这条线索。

**怎么查(不加白名单脚本)。** 问的是变慢、计划、统计或上线 / 变更之后的问题时,首轮并发里加一条体检已有的
health.stale_stats(冻结页数 / 行数与实时页数、统计列数、上次收集时间),取实时够大、统计严重失真的表:
统计记成 0 行、从没收集过(没有统计列),或实时页数是统计里页数的几倍。判据只用不会被 pg_stat_reset 清掉的信号
(与 gaussdb-health「统计新鲜度」同一口径);活元组数与上次收集时间照实写进摘要,只作参考。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import safe_run

SCRIPT = "health.stale_stats"
SOURCE = "triage.stats_skew"
METRIC = "stats_skew_pages"
SOURCES = (SOURCE,)
# 与 gaussdb-health collectors._SCHEMA_SYS_FILTER 同一份受控常量(脚本参数直接拼进 SQL,只能取自常量)
SCHEMA_FILTER = ("('pg_catalog','information_schema','snapshot','dbe_perf',"
                 "'dbe_pldeveloper','cstore','pg_toast')")
MIN_ROWS = 10000
BIG_PAGES = 12800            # 实时约 100 MB(8 KB 一页)以上的表才看:小表统计偏一点,计划差不了多少
GROW_RATIO = 2.0             # 实时页数是统计里页数的这么多倍才算严重失真
LIMIT = 20
MAX_ITEMS = 2
READERS_MAX = 5              # 此刻仍在读这张表的长语句,挂作候选上下文、列进止血项的最多这么多条

TITLE = "大表的统计信息与实际严重不符，读它的语句按失真的行数做计划"
BASIS = "这张表统计信息里记录的行数、页数与实际相差悬殊，优化器按统计做计划。"
FIX_VERIFY = "复查该表统计里的行数与实际一致；之后新开始的、读这张表的语句耗时回到平时水平。"
FIX_RISK = "收集要读取表的采样页，占用一些磁盘读写；收集后读这张表的语句会换计划。已经在执行的语句计划不会变。"
# 止血:仍在按失真计划跑的长语句。收集统计信息改不了已经在执行的计划,只有取消后重跑才会换计划。
CANCEL_VERIFY = "这些会话的语句已结束；统计信息收集完成后重跑的语句换了计划，耗时回到平时水平。"
CANCEL_RISK = ("取消后这次执行的结果作废，改过数据的语句已做的修改随之撤销；重跑要排在统计信息收集完成之后，"
               "否则还会按失真的计划跑。")

_QUESTION = re.compile(r"慢|卡|性能|耗时|跑不完|没跑完|执行计划|计划|统计|上线|发布|发版|变更|升级|版本|回滚|报表|跑批", re.I)


def relevant(question: str) -> bool:
    return bool(_QUESTION.search(question or ""))


def task(runner: Any) -> Callable[[], Any]:
    return lambda: safe_run(runner, SCRIPT, {"min_rows": MIN_ROWS, "min_pages": BIG_PAGES,
                                             "schema_filter": SCHEMA_FILTER, "limit": LIMIT})


def _int(value: Any) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _skew(row: Mapping[str, Any]) -> Tuple[str, float]:
    """(哪种失真, 统计没算进去的页数);不算失真时返回 ("", 0)。"""
    frozen_pages, cur_pages = _int(row.get("frozen_pages")), _int(row.get("cur_pages"))
    frozen_rows, columns = _int(row.get("frozen_tuples")), _int(row.get("stat_columns"))
    if cur_pages is None or cur_pages < BIG_PAGES:
        return "", 0.0
    if columns == 0:
        return "never", float(cur_pages)
    if frozen_rows == 0:
        return "zero_rows", float(cur_pages)
    if frozen_pages and cur_pages >= GROW_RATIO * frozen_pages:
        return "grown", float(cur_pages - frozen_pages)
    return "", 0.0


def _text(row: Mapping[str, Any], kind: str) -> str:
    name = str(row.get("tbl_name") or "")
    frozen_pages, cur_pages = _int(row.get("frozen_pages")) or 0, _int(row.get("cur_pages")) or 0
    frozen_rows, live = _int(row.get("frozen_tuples")) or 0, _int(row.get("live_tuples"))
    recorded = {"never": "没有任何统计列（从没收集过统计信息）",
                "zero_rows": "统计信息里记的是 0 行（reltuples = 0）、%d 页" % frozen_pages,
                "grown": "统计信息里记的是 %d 行（reltuples）、%d 页" % (frozen_rows, frozen_pages)}[kind]
    live_text = "、活元组约 %d 行" % live if live else ""
    when = "上次收集统计信息：手工 %s、自动 %s" % (row.get("last_analyze") or "never", row.get("last_autoanalyze") or "never")
    return ("表 %s 的%s，实际已有 %d 页%s；%s。优化器按统计里的行数估算，会把这张大表当成几乎没有那么多行，"
            "读它的语句计划失真（如改走嵌套循环逐行探查），导致执行耗时成倍拉长") % (
        name, recorded, cur_pages, live_text, when)


def evidence(rows: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """统计严重失真的大表(最多 MAX_ITEMS 张),objects 首项是表名。"""
    picked: List[Tuple[float, Mapping[str, Any], str]] = []
    for row in rows or ():
        if not isinstance(row, Mapping) or not str(row.get("tbl_name") or "").strip():
            continue
        kind, weight = _skew(row)
        if kind:
            picked.append((weight, row, kind))
    picked.sort(key=lambda p: (-p[0], str(p[1].get("tbl_name"))))
    return tuple({"source": SOURCE, "category": "statistics", "metric": METRIC,
                  "value": _int(row.get("cur_pages")), "summary": _text(row, kind),
                  "objects": (str(row.get("tbl_name")),)} for _, row, kind in picked[:MAX_ITEMS])


def fix_text(item: Any, readers: bool = False) -> str:
    table = str(item.objects[0]) if item.objects else "该表"
    rest = ("已经在执行、按旧计划跑的长语句见同一根因下的止血项：确认可中断后由人工取消，统计收集完再重跑。" if readers
            else "已经在执行的语句仍按旧计划跑，需要时确认可中断后取消，统计收集完再重跑。")
    return ("对 %s 重新收集统计信息（ANALYZE %s），让优化器拿到真实的行数；收集后新开始的语句才会用新计划，%s"
            % (table, table, rest))


def cancel_text(item: Any, pids: Sequence[str], apps: Sequence[str] = ()) -> str:
    """止血:取消仍在读这张表、按失真计划跑的长语句(pids 取自挂在候选上的长语句证据,apps 是这些会话的应用名)。
    「取消」紧跟要取消的会话,哪个应用、读哪张表放在括号里;括号里不用逗号分号,免得展示时被拆成两条要点。"""
    table = str(item.objects[0]) if item.objects else "该表"
    names = [a for a in dict.fromkeys(str(a).strip() for a in apps) if a]
    who = "应用 %s " % "、".join(names) if names else ""
    return ("先确认这些执行可以中断，再由人工（DBA 或应用侧）取消%s（%s仍在读 %s 的长语句）；"
            "统计信息收集完成后再重跑，只有新开始的语句才会用新计划。") % (
        "、".join("会话 pid=%s" % pid for pid in pids), who, table)
