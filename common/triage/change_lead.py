"""首诊里的近期变更(v1.7.8):变更概况涉及的对象进摘要;问「数据不再新增、维护或升级后、没发版却变了」时先取变更。

起因(通用):首诊的变更概况(triage.changes)只记条数,对象名只在台账里;摘要不列,模型看不到昨晚改过哪几张表、
哪几个函数。问的是写入停了、维护或升级之后出的事、没发版却变了这类问题时,定位要靠各对象的创建 / 修改时刻,
而补取变更的提示原先排在必查之后、只写「要排除参数被改过」,模型照着必查一节去检索,一直没取变更。现在:
  · 摘要里变更概况那条写出涉及的对象(写入路径上的表、视图、函数在前,索引、序列、约束这类附属对象在后);
  · 这类问法在必查之前给一条照抄即可执行的 record -- gaussdb-changes,写明用途是定位涉及的表和变更时刻;
  · 截止收尾按同一组对象写「近 N 小时改过哪些写入路径上的对象」(closeout.changes_sentence)。
纯函数;不连库。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Sequence, Tuple

CHANGES_SOURCE = "triage.changes"
SKILL = "gaussdb-changes"
ARGV = (SKILL, "--hours", "24")           # 与 nextrec.suggestions 目录类问题给的那条同一写法(摘要里已有时不重复)
PURPOSE = "定位涉及的表和变更时刻"
LEAD = ("问的是写入停了、维护或升级之后、没发版却变了这类变化：先照抄执行下面这条取近 24 小时的变更记录，"
        + PURPOSE + "（首诊的变更概况只有条数，没有各对象的创建、修改时刻）：")
OBJECTS = "；涉及对象 %s"
MORE = "等 %d 个"
MAX_OBJECTS = 6
# 这类问法:写入停了(流水、明细不涨 / 不再新增)、维护或升级之后、没发版却变了
_WRITE_STOP = re.compile(r"(?:流水|明细|日志|记录|数据|订单)[^。！？\n]{0,40}?(?:不涨|不再(?:新增|增加|增长|更新|写入|产生)|"
                         r"没(?:有)?(?:再)?(?:新增|增加|增长|写入|进来|涨)|停了|断了)")
_AFTER_CHANGE = re.compile(r"(?:维护|升级|打补丁|迁移|迁过来|割接|切换|扩容|重建|改造)(?:之后|以后|后|完)|"
                           r"做过[^。，！？\n]{0,10}?(?:维护|升级|变更|迁移)")
_NO_RELEASE = re.compile(r"没(?:有)?(?:发过?版|上过?线|改过|动过)|未(?:发版|上线|变更)")
# 附属对象(按名字认,变更目录里只有名字):索引、主键 / 唯一约束、序列
_AUX = re.compile(r"(?:_pkey|_key|_idx|_index|_seq|_fkey)$|\.(?:ix|idx|pk|uk|fk)_", re.I)


def asks(query: str) -> bool:
    """问的是写入停了、维护或升级之后、没发版却变了这类变化。"""
    text = query or ""
    return bool(_WRITE_STOP.search(text) or _AFTER_CHANGE.search(text) or _NO_RELEASE.search(text))


def write_stop(query: str) -> bool:
    """问的是写入停了(流水、明细不再新增)。"""
    return bool(_WRITE_STOP.search(query or ""))


def changes_item(items: Iterable[Any]) -> Any:
    """首诊变更概况那条(已证实的实测);没有为 None。"""
    return next((it for it in items or () if getattr(it, "source", "") == CHANGES_SOURCE
                 and getattr(it, "confirmed", True)), None)


def ordered_objects(item: Any) -> Tuple[str, ...]:
    """变更概况涉及的对象:写入路径上的(表、视图、函数)在前,附属对象在后,各自保持原顺序。"""
    names = [str(o) for o in getattr(item, "objects", ()) or () if str(o)]
    return tuple([n for n in names if not _AUX.search(n)] + [n for n in names if _AUX.search(n)])


def write_path(item: Any) -> Tuple[str, ...]:
    """变更概况涉及的写入路径上的对象(去掉索引、约束、序列这类附属对象)。"""
    return tuple(n for n in ordered_objects(item) if not _AUX.search(n))


def object_text(names: Sequence[str], limit: int = MAX_OBJECTS) -> str:
    shown = "、".join(names[:limit])
    return shown + (MORE % len(names) if len(names) > limit else "")


def summary_lines(evidence: Iterable[Any], query: str = "", candidates: bool = False) -> List[str]:
    """摘要里变更概况那一行(带涉及的对象);没有对象时为空。首诊已有核实候选、问的又不是变化类问题时也为空
    (摘要围着候选写,变更对象多半与它无关,只占字节)。"""
    if candidates and not asks(query):
        return []
    item = changes_item(evidence)
    names = ordered_objects(item) if item is not None else ()
    if not names:
        return []
    return ["- [%s] %s%s" % (item.id, item.summary, OBJECTS % object_text(names))]


def lead_lines(query: str, command: str, shown: str, available: Sequence[str]) -> List[str]:
    """这类问法在必查之前给的两行(用途 + 照抄执行的 record 命令);别的问法、record 用不了该技能(不在 available 里)、
    或 shown(首诊回包)里已有同一条命令时为空。command:ARGV 拼成的 record 命令行(nextrec.command)。"""
    if not asks(query) or SKILL not in available or not command or command in shown:
        return []
    return [LEAD, command]
