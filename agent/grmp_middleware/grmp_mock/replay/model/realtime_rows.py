"""实时类(realtime 家族)投影器共用的取值写法:to_char 到秒的时间、EXTRACT(EPOCH …)::bigint 的秒数、host() 的地址。

投影器只给 Python 原生值,格式化层按列类型渲染;这里只处理「SQL 自己已经算好写法」的那几种列:
  - to_char(…, 'YYYY-MM-DD HH24:MI:SS'):截到秒(不四舍五入)的本地时间;
  - EXTRACT(EPOCH FROM (clock_timestamp() - 列))::bigint:秒数四舍五入到整数(半数取偶,与 rint 相同);
  - round(date_part('epoch', …)::numeric, 1):保留一位小数;
  - host(client_addr):地址文字,本地连接(没有地址)由各脚本按自己的 COALESCE 处理。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Optional

_WS = re.compile(r"\s+")


def sec(st, t: Optional[float]) -> Optional[_dt.datetime]:
    """to_char 到秒:场景时刻 → 截掉微秒的本地时间;None 照旧 None。"""
    return None if t is None else st.local(t).replace(microsecond=0)


def age_int(st, t: Optional[float], default: Optional[int] = 0) -> Optional[int]:
    """EXTRACT(EPOCH FROM (clock_timestamp() - 列))::bigint;列为空时给 default(脚本里 COALESCE 成 0 的给 0)。"""
    return default if t is None else int(round(st.t - t))


def age_1(st, t: Optional[float]) -> Optional[float]:
    return None if t is None else round(st.t - t, 1)


def collapse(text: str, n: int) -> str:
    """left(regexp_replace(query, '\\s+', ' ', 'g'), n)。"""
    return _WS.sub(" ", text or "")[:n]


def host(addr: str, local: str = "") -> str:
    return addr or local
