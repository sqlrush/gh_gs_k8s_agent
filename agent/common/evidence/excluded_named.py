"""正文禁提的放行规则(v1.7.3 rc8):两类实测不列进「正文禁提」(renderer._excluded_brief / _partition_timeline 调用)。

1. 判断里点了名的对象:根因的标题、对象、机制、还差什么、数据解读,以及提交者转述的关键事实(facts)里点了名、
   台账里又有实测条目的对象。素材一边转述它、一边禁提它,回答只能二选一。
2. 时间线上同一件事已经写进判断或所引读数的事件:对象与时刻(到分钟)都出现在同一条所引读数里(例如计划依据里的
   统计收集时刻与变更追溯记下的那次自动分析),或对象与时刻都被判断点了名。禁提其中一份,回答就不敢写立论用到的时刻。
   时间线禁提的是「这一次事件」而不是对象:只点了对象、没点这个时刻的(根因表上别的时刻的 DDL 等)照旧禁提。

只放行判断或所引读数里出现过的对象;其余对象照旧列进禁提。纯函数,只用标准库。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

_MINUTE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
MIN_NAME_CHARS = 3          # 太短的对象名(「库」「表」这类)容易在文字里碰巧出现,不按点名放行


def judgment_text(judgment: Any) -> str:
    """根因各字段与提交者转述的关键事实连成一段;判断对象缺字段时(测试替身等)按空处理。"""
    roots = judgment.confirmed_root_causes() if hasattr(judgment, "confirmed_root_causes") else ()
    parts = []
    for rc in roots:
        parts += [getattr(rc, key, "") for key in ("title", "primary_object", "db_mechanism", "mechanism", "missing")]
        parts += list(getattr(rc, "evidence_points", ()) or ())
    parts += [str(f) for f in getattr(judgment, "facts", ()) or ()]
    return "\n".join(str(p) for p in parts if p)


def named(obj: Any, text: str) -> bool:
    """对象名在判断文字里作为完整的名字出现(前后不接字母数字、下划线或点)。"""
    name = str(obj or "").strip()
    if len(name) < MIN_NAME_CHARS or not text:
        return False
    return bool(re.search(r"(?<![\w.])" + re.escape(name) + r"(?![\w])", text, re.I))


def _minute(text: Any) -> str:
    found = _MINUTE.search(str(text or ""))
    return found.group(0).replace("T", " ") if found else ""


def _same(a: str, b: str) -> bool:
    """同一对象:名字相同,或一边是「模式.表」、另一边只写表名且表名相同。"""
    a, b = a.strip().lower(), b.strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    return ("." in a) != ("." in b) and a.rsplit(".", 1)[-1] == b.rsplit(".", 1)[-1]


def _event_objects(event: Mapping[str, Any]) -> Sequence[str]:
    return [str(o) for o in event.get("objects") or () if str(o).strip()]


def echoed(event: Mapping[str, Any], cited_items: Iterable[Any]) -> bool:
    """事件的对象与时刻(到分钟)都已出现在同一条所引读数里。"""
    minute, objects = _minute(event.get("ts")), _event_objects(event)
    if not minute or not objects:
        return False
    for it in cited_items:
        own = [str(o) for o in getattr(it, "objects", ()) or ()]
        if not any(_same(e, o) for e in objects for o in own):
            continue
        text = " ".join(str(getattr(it, key, "") or "") for key in ("summary", "value", "ts")).replace("T", " ")
        if minute in text:
            return True
    return False


def released_event(event: Mapping[str, Any], cited_items: Sequence[Any], text: str) -> bool:
    """时间线事件不进禁提:同一对象同一时刻已在所引读数里,或判断同时点了它的对象和时刻(到分钟)。"""
    minute = _minute(event.get("ts"))
    said = bool(minute) and minute in text.replace("T", " ") and any(named(o, text) for o in _event_objects(event))
    return said or echoed(event, cited_items)
