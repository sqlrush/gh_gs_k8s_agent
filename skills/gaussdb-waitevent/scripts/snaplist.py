"""快照列表与窗口划分 —— 决定逐个算哪几个窗口。

**--begin / --end 跨多个快照时逐个窗口列出(1.6.2)。** 原先把首尾两个快照直接相减,合成一个大窗口:
跨两个小时就是两小时摊薄后的数,和报告末尾「多个窗口逐个列出」的说明对不上;要做「出事那一小时 vs 前一小时」
的对照只能分几次跑,只跑一次的话倍数被压低。现在按区间内相邻的快照两两成对,和 --snapshots N 的输出一致;
窗口个数有上限(MAX_WINDOWS),超过时只列最后那几个并写明截到了哪里。

快照号取自 wdr.snapshots(最近的若干个,倒序);区间的起止快照即使没出现在列表里也照样作端点 ——
用户给的号以用户为准,真不存在时取数那一步会报出来。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as dt
from dataclasses import dataclass
from typing import Optional

from common.grmp.values import as_int

SNAPSHOTS_SCRIPT = "wdr.snapshots"
# 一次取最近多少个快照:够找昨天同一时段(每小时一个快照时约 25 个),也够覆盖常见的 --begin/--end 区间
SCAN_LIMIT = 200
# 一次最多逐个列出几个窗口(每小时一个快照时是一整天)
MAX_WINDOWS = 24
# --begin 与 --end 的编号最多相差多少(防止手误给出一个巨大的区间)
MAX_SPAN_IDS = 100000
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


@dataclass(frozen=True)
class Snap:
    id: int
    at: Optional[dt.datetime]      # 快照开始时刻(数据库本地时间);取不到时 None


@dataclass(frozen=True)
class Plan:
    pairs: tuple            # ((begin_id, end_id), ...),时间从早到晚
    note: str = ""          # 截断说明;没截断时为空串
    ranged: bool = False    # 是否来自 --begin/--end 区间


def parse_ts(text) -> Optional[dt.datetime]:
    raw = str(text or "").strip()
    for fmt in _TS_FORMATS:
        try:
            return dt.datetime.strptime(raw[:19] if "%S" in fmt else raw[:16], fmt)
        except ValueError:
            continue
    return None


def list_snapshots(runner, limit: int) -> tuple:
    """最近 limit 个快照,按编号升序。"""
    rows = runner.run(SNAPSHOTS_SCRIPT, {"limit": int(limit)})
    snaps = {as_int(r["snapshot_id"]): parse_ts(r.get("start_ts")) for r in rows}
    return tuple(Snap(i, snaps[i]) for i in sorted(snaps))


def recent_plan(snaps: tuple, count: int) -> Plan:
    """最近 count 个快照,相邻两两成对。不足 2 个就抛 —— 算不出窗口。"""
    ids = [s.id for s in snaps][-int(count):]
    if len(ids) < 2:
        raise ValueError(
            "至少需要 2 个快照才能算出一个窗口，当前只有 %d 个。"
            "确认 WDR 快照已开启（见 gaussdb-wdr）。" % len(ids))
    return Plan(pairs=tuple(zip(ids, ids[1:])))


def _range_ids(snaps: tuple, begin: int, end: int) -> list:
    """区间内作端点的快照号。列表覆盖到的部分以列表为准(中间缺号就跳过);比列表最早一个还早的部分,
    快照号是连续递增的序号,按连续编号补上。起止两个号以用户给的为准。"""
    known = {s.id for s in snaps}
    oldest = min(known) if known else end + 1
    inner = (i for i in range(begin + 1, end) if i < oldest or i in known)
    return sorted({begin, end, *inner})


def range_plan(snaps: tuple, begin: int, end: int, max_windows: int = MAX_WINDOWS) -> Plan:
    """--begin/--end 区间内相邻快照两两成对;超过 max_windows 个只留最后那几个。"""
    if begin >= end:
        raise ValueError("--begin 要小于 --end（给的是 %d 和 %d）。" % (begin, end))
    if end - begin > MAX_SPAN_IDS:
        raise ValueError("--begin %d 与 --end %d 相差超过 %d 个快照，请缩小区间。" % (begin, end, MAX_SPAN_IDS))
    ids = _range_ids(snaps, begin, end)
    pairs = tuple(zip(ids, ids[1:]))
    if len(pairs) <= max_windows:
        return Plan(pairs=pairs, ranged=True)
    kept = pairs[-max_windows:]
    cut = kept[0][0]
    note = ("快照 %d → %d 之间有 %d 个窗口，超过一次最多逐个列出的 %d 个：只列出最后 %d 个（快照 %d → %d）；"
            "更早的快照 %d → %d 没有列出，要看就用 `--begin %d --end %d` 再跑一次。"
            % (begin, end, len(pairs), max_windows, max_windows, cut, end, begin, cut, begin, cut))
    return Plan(pairs=kept, note=note, ranged=True)
