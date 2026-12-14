"""--begin / --end 跨多个窗口时的整段合计 —— 纯函数,不连库。

逐个窗口列出之后,另附一张整段合计:相邻窗口的增量首尾相接,各项相加就是首尾两个快照直接相减的值,
不用再取一次数。只作总量参考 —— 整段平均会摊薄尖峰,判断用上面逐个窗口的结果。
任何一个窗口跨过实例重启时,整段不能相加(重启前后的计数不连续),如实写明。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import render

_NOTE = "整段平均会摊薄某一个窗口里的尖峰：只作总量参考，判断以上面逐个窗口的结果为准；各项同样平铺、不能相加或相减。"


def totals(windows) -> tuple:
    """返回 (DB_TIME 合计 us, [(stat_name, 合计 us), ...])。有窗口跨重启时返回 (None, [])。"""
    if not windows or any(w.breakdown.restarted for w in windows):
        return None, []
    db = sum(w.breakdown.db_time_us for w in windows)
    order, sums = [], {}
    for w in windows:
        for name, delta, _ in w.breakdown.items:
            if name not in sums:
                order.append(name)
            sums[name] = sums.get(name, 0) + delta
    return db, [(name, sums[name]) for name in order]


def render_block(windows, begin: int, end: int) -> str:
    """只在区间里有不止一个窗口时给;否则返回空串。"""
    if len(windows) < 2:
        return ""
    head = "## 整段合计（快照 %d → %d，%d 个窗口相加）\n" % (begin, end, len(windows))
    db, items = totals(windows)
    if db is None:
        return head + "\n区间里有窗口跨过实例重启，重启前后的累计值不连续，整段不能相加；只看上面逐个窗口的结果。\n"
    if db <= 0:
        return head + "\n整段 DB_TIME=0，没有可分解的 DB time。\n"
    rows = [[name, str(delta), "%.1f%%" % (delta * 100.0 / db)] for name, delta in items]
    return "\n".join([head, "DB_TIME = %d us\n" % db, "> %s\n" % _NOTE,
                      render.table(["Item（平铺，互不隶属）", "Delta (us)", "Share of DB_TIME"], rows)])
