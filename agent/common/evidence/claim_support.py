"""证据门核对对象与机制时的两处补充判断(v1.6.2),供 grounding 使用。

  · **带前缀的语句号**:根因或处置里写「sql_id N」「sql_id=N」「unique_sql_id N」「语句号 N」,所引实测只用另一种
    前缀记了它(「语句 N」「SQL N」),或只在对象 / 正文里记了这个数字时,原先认不出、判成不支持的对象。
    做法同 pid 只在对象里记数字的特例:数字在所引记录里单独出现就算点到(时间、小数、百分比里的数字不算)。
  · **锁对数据里的锁模式**:机制写「持 ShareUpdateExclusiveLock、与 ShareLock 互斥」,锁链摘要没写锁模式、
    锁模式只在同一条记录的锁对数据(直接等待边与间接边)里时,原先以「实测证据没有支持该机制」退回。
"""
from __future__ import annotations

import re
from collections.abc import Mapping

SQL_ID_NAME = re.compile(r"(?:unique_sql_id|sql_id|语句号)\s*[=:：]?\s*(\d+)", re.I)


def sql_id_named(number: str, facts: str) -> bool:
    """语句号的几种前缀写法(sql_id / unique_sql_id / 语句号 / 语句 / SQL)互通;只记了数字也算点到。"""
    prefixed = r"(?:sql(?:_id)?|语句号?)\s*[=:：]?\s*" + number + r"(?!\d)"
    bare = r"(?<![0-9a-z_.:\-])" + number + r"(?![0-9a-z_.:\-%])"
    return bool(re.search(prefixed, facts, re.I) or re.search(bare, facts, re.I | re.ASCII))


def pair_modes(rows):
    """各记录锁对数据里双方的锁模式,逐对给出「持有模式 请求模式」。"""
    for it in rows:
        samples = (s for s in getattr(it, "waiter_statements", ()) or () if isinstance(s, Mapping))
        pairs = (*(getattr(it, "waiter_pairs", ()) or ()), *(p for s in samples for p in s.get("locks", ()) or ()))
        for pair in pairs:
            if isinstance(pair, Mapping):
                yield " ".join(str(pair.get(key) or "") for key in ("holder_mode", "waiter_mode"))
