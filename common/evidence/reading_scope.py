"""读数的口径:对象、窗口、统计范围(v1.7.7 P4d)。

1.7.6 见过的两类错:
  · 对象和窗口不同却直接比大小:E4 的 44.3 是 report-svc 在 10:09 这一分钟的活跃会话均值,E5 的 11.9 是语句 2718406935 在
    09:42–10:45(63 分钟)的平均活跃会话,回答写成「44.3 明显高于 11.9」,还据此列出「其余并发来源」缺口;
  · 统计范围写错:WDR Database Stat 的临时文件溢出是全库合计(snap_summary_stat_database.temp_bytes),发现归到了溢出最多的
    语句 3058812746 上,回答把全库合计写成「语句级落盘」;
    60 分钟与 120 分钟的累计数直接并列。
这里只给写作素材补口径,不改判断:
  · scope_label:WDR 各维度的统计范围(库级 / 语句级 / 实例级),Database Stat 发现带语句编号时注明数值仍是全库合计;
  · section:引用的读数里,同一类量(活跃会话、临时文件溢出、耗时、CPU、连接数)窗口长短不同、或对象不同的,
    列成「口径不同，不能直接比较」,要求分开写、各带对象和窗口。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, List, Optional, Sequence, Tuple

WDR = "gaussdb-wdr collect"
DIM_SCOPES = (("Database Stat", "库级（WDR Database Stat，按库统计）"), ("Top SQL", "语句级（WDR Top SQL）"),
              ("Load Profile", "实例级（WDR Load Profile）"))
QUANTITIES = (("活跃会话", re.compile(r"活跃会话")), ("临时文件溢出", re.compile(r"临时(?:文件)?溢出|落盘|spill", re.I)),
              ("耗时", re.compile(r"单次平均|平均耗时|耗时")), ("CPU", re.compile(r"CPU", re.I)),
              ("连接数", re.compile(r"连接数|连接 \d+/\d+")))
MINUTE = re.compile(r"(\d{1,2}:\d{2}) 这一分钟")
SPAN = re.compile(r"(?:(\d{4}-\d{2}-\d{2}|\d{2}-\d{2}) )?(\d{1,2}:\d{2})\s*[–~-]\s*(?:(\d{4}-\d{2}-\d{2}|\d{2}-\d{2}) )?(\d{1,2}:\d{2})")
DURATION = re.compile(r"(\d+) 分钟")
STATEMENT = re.compile(r"语句\s*(\d{6,})")
MAX_PAIRS = 3
TITLE = "### 口径不同的读数（不能直接比较）"


def scope_label(item: Any) -> str:
    """WDR 维度的统计范围;不是 WDR 记录时空串。"""
    if WDR not in str(item.source):
        return ""
    summary = str(item.summary)
    for dim, label in DIM_SCOPES:
        if dim in summary or dim == item.category:
            key = re.search(re.escape(dim) + r"：(\d{6,}) 的", summary)
            if key and dim == "Database Stat":     # 发现归到了溢出最多的语句上,数值仍是全库合计
                return label[:-1] + "，数值是全库合计；%s 是归到的溢出最多的语句，它自己的量看 Top SQL）" % key[1]
            return label
    return ""


def _quantity(item: Any) -> str:
    text = "%s %s" % (item.metric, item.summary)
    return next((name for name, pattern in QUANTITIES if pattern.search(text)), "")


def _minutes(begin: str, end: str) -> Optional[int]:
    try:
        a, b = (datetime.strptime(t, "%H:%M") for t in (begin, end))
    except ValueError:
        return None
    span = int((b - a).total_seconds() // 60)
    return span if span > 0 else None


def window_of(item: Any) -> Tuple[str, Optional[int]]:
    """(窗口说法, 分钟数):「10:09 这一分钟」(1)、「09:42–10:45」(63)、快照窗口按写明的分钟数;认不出为 ("", None)。"""
    summary = str(item.summary)
    minute = MINUTE.search(summary)
    if minute:
        return "%s 这一分钟" % minute[1], 1
    span = SPAN.search(summary)
    if span:
        stated = DURATION.search(summary[span.end():span.end() + 24])
        length = int(stated[1]) if stated else _minutes(span[2], span[4])
        return "%s–%s" % (span[2], span[4]) + ("（%d 分钟）" % length if length else ""), length
    return "", None


def _subject(item: Any) -> str:
    stmt = STATEMENT.search(str(item.summary))
    if stmt:
        return "语句 " + stmt[1]
    scope = scope_label(item)
    if scope:
        return scope.split("（", 1)[0]
    return str(item.objects[0]) if item.objects else ""


def _describe(item: Any, window: str) -> str:
    return "%s（%s）" % (item.id, "，".join(p for p in (_subject(item), window) if p))


def pairs(items: Sequence[Any]) -> List[Tuple[Any, Any, str]]:
    """同一类量、窗口长短不同的两条读数。"""
    rows = [(it, _quantity(it), window_of(it)) for it in items]
    rows = [(it, q, w) for it, q, w in rows if q and w[1]]
    out = []
    for i, (a, qa, wa) in enumerate(rows):
        for b, qb, wb in rows[i + 1:]:
            if qa == qb and wa[1] != wb[1]:
                out.append((a, b, qa))
    return out[:MAX_PAIRS]


def section(ledger: Any, cited: Iterable[str]) -> List[str]:
    """写作素材里的口径对照段;没有要提醒的为空。"""
    wanted = set(cited)
    by_id = ledger.by_id()
    items = [by_id[i] for i in dict.fromkeys(cited) if i in by_id and i in wanted]
    found = pairs([it for it in items if it.kind == "measured" and it.confirmed])
    if not found:
        return []
    lines = ["", TITLE]
    for a, b, quantity in found:
        lines.append("- %s和%s都是%s，但统计窗口长短不同：正文分开写、各自带上对象和窗口，不写成「高于 / 低于 / 其中 / 占」"
                     "这类直接比较，也不拿两者的差当缺口。" % (_describe(a, window_of(a)[0]), _describe(b, window_of(b)[0]),
                                                      quantity))
    return lines
