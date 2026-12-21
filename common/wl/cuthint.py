"""技能明细只列前 N 条、而汇总数更大时的统一说明(v1.7.1 rc6)。

技能输出里一张明细表只列了前 N 条(取数时带了行数上限),同一份输出的汇总数却更大(例如连接状态里事务中空闲 91 个,
长事务明细只列了最老的 10 个),结论又要靠全量的计数或分布时,要告诉模型「明细不全」以及取全量的路径。
措辞只在这里一处:

    明细只列前 N 条（共 M 条）；需要全量分布时可用白名单宽口径条目取全量后本地汇总

后半句只在本环境允许白名单执行(GSDB_WL_MODE 为 run / full,巡检镜像按 GSDB_WL_INSPECT)时给;不能执行时只说截断,
不指一条走不通的路。数据侧约定:技能 JSON 的维度(或表格)带 `cut: {"shown": N, "total": M, "what": "<说的是哪类明细>"}`,
渲染处(体检报告的维度渲染、diagnose.py record 的维度转换)统一调 note();不在各技能里各写一句。

同一份输出里另有一维已给出全量分布(如体检的事务中空闲按语句归并取全了)时,cut 再带 `"see": "<那一维的名字>"`,
后半句换成「全量分布见「<那一维>」」,不再指去白名单取全量 —— 两处说法不能互相矛盾。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from . import settings

HEAD = "明细只列前 %d 条（共 %d 条）"
TAIL = "；需要全量分布时可用白名单宽口径条目取全量后本地汇总"
SEE = "；全量分布见「%s」"


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def wl_can_run(env: Optional[Mapping[str, str]] = None) -> bool:
    """本环境能不能用白名单执行取全量(开关读法与技能同一份 settings)。"""
    return settings.load(env).allowed("run")


def note(shown: Any, total: Any, what: str = "", env: Optional[Mapping[str, str]] = None, see: str = "") -> str:
    """shown < total 时返回一句说明;不截断、数不对(非整数、负数)时返回空串。
    see = 同一份输出里已给出全量分布的那一维:后半句指向它,不再指白名单。"""
    n, m = _count(shown), _count(total)
    if n is None or m is None or m <= n:
        return ""
    text = ("%s：" % what if what else "") + HEAD % (n, m)
    if see:
        return text + SEE % see
    return text + (TAIL if wl_can_run(env) else "")


def note_of(cut: Any, env: Optional[Mapping[str, str]] = None) -> str:
    """维度 / 表格 JSON 里的 cut 字段 → 说明;没有或不成立时空串。"""
    if not isinstance(cut, Mapping):
        return ""
    see = str(cut.get("see") or "").strip()
    return note(cut.get("shown"), cut.get("total"), str(cut.get("what") or ""), env, see)
