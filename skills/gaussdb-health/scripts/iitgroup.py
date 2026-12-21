"""事务中空闲的会话按语句归并(v1.7.2):长事务明细只列了一部分时,看清是哪几类语句挂着事务、各多少个。

**为什么要有。** 长事务维度按事务开始时刻取最老的 top 个会话;事务中空闲的会话很多(连接维度数出几十上百个)时,
明细只看得到最老的那几个,结论要的却是「哪类语句挂着事务、各多少」—— 只看前几条会以偏概全(把最老的一拨当成全部)。

**怎么取。** 只在长事务维度带了 cut(事务中空闲明细不全,见 listcut.py)时再取一次 health.long_xact,行数上限放到
FETCH_LIMIT(同一条登记脚本,只换参数,不新增 SQL);只看状态为事务中空闲的行,按语句归并:
语句里的字符串与数字常量换成 ?、空白压成一个,同一形状算一类(常量不进报告,也不按取值拆散)。
维度给前 SHOWN 类(会话数、最长空闲秒数、涉及的用户、最早 / 最近一条事务多久前开始、近 10 分钟新开几个),
其余并成一行「其余 N 类语句」。

**开始时刻(v1.7.2)。** 一拨早已不再新开的老会话和一拨还在不断新开的会话混在一起时,只看个数与最长空闲会把最老的
那拨当成来源。所以每类再给事务开始时刻(由 xact_age_s 推:最早一条、最近一条多久前开始)和近 10 分钟新开几个,
标题里每类写一句「最早一条事务 X 前开始，最长空闲 S 秒，近 10 分钟还新开 N 个」(没有新开时写最近一条也是多久前)。
每类的几项读数都写在这一类自己的括号里(v1.7.3):最老的那条会话、最长空闲属于哪一类一眼可见,不会被算到别的类上。
这些都出自同一次取数,只说明那一刻之前开了几个 —— 不写「在增长」,那要两次计数之差才说得出;旧正文取不到
开始时刻时三列写「取不到」,标题不带时间说法。
取不到(脚本报错)时不出这一维,长事务维度照旧 —— 归并只是补充,不能让体检失败。纯函数之外只有那一次取数。

**个数与截断(标题、表内计数、截断说明说同一件事)。** 表内各类的会话数加起来就是归并时取到的个数(fetched),
总数(total)是连接维度按状态数出来的,两次不是同一时刻取的:
  · 取满了 FETCH_LIMIT 行、取到的仍少于总数:真截断,标题写「共 M 个，取到 N 个」,带 cut;
  · 没取满:取到的就是归并那一刻的全部,与总数的差额(多或少)是两次取数之间会话状态变了 —— 标题如实写两个数,
    不带 cut、不指去别处取全量(与 listcut「明细没取满不判截断」同一口径);
  · 一样多:标题写「共 N 个」。

**截断说明与归并一致。** 归并没有截断(本维不带 cut)时,长事务维度的 cut 加上 see = 本维的名字,
说明改成「全量分布见这一维」,不再指去别处取全量(措辞在 common/wl/cuthint.py);真截断时两维各带 cut,说法照旧。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
import re
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from common import access
from common.env_profile.apps import human_secs
from model import DIM_IIT_SQL, DIM_XACT, DimResult
from util import trunc

FETCH_LIMIT = 1000
SHOWN = 5
TEXT_CHARS = 80
IIT = "idle in transaction"
RECENT_S = 600                 # 「近 10 分钟新开」:事务开始距取数不到这么多秒
HEADERS = ["语句", "会话数", "最长空闲(s)", "用户", "最早一条事务开始于", "最近一条事务开始于", "近10分钟新开"]
NO_TIME = "取不到"
# 标题里每类一句(v1.7.3):语句与会话数写在同一分句、中间不用逗号,写作照抄时计数仍挨着它的语句
GROUP_PHRASE = "`%s` 这类会话有 %d 个%s"
RECENT_SOME = "近 10 分钟还新开 %d 个"
RECENT_NONE = "最近一条也是 %s前开始，近 10 分钟没有新开"
RECENT_BASIS = "（新开个数按这一次取数里各会话的事务开始时刻数，只说明取数那一刻之前 10 分钟里开了几个，不是两次计数之差）"
WHAT = "事务中空闲会话（按语句归并）"
ALL = "共 %d 个"
CAPPED = "共 %d 个，取到 %d 个"
DRIFTED = "归并时取到 %d 个（连接状态里数出的是 %d 个：两次不是同一时刻取的，其间会话状态有变化）"
_STRING = re.compile(r"'(?:[^']|'')*'")
_NUMBER = re.compile(r"(?<![A-Za-z0-9_$])-?\d+(?:\.\d+)?(?![A-Za-z0-9_])")
_SPACE = re.compile(r"\s+")
_WHERE = re.compile(r"\sWHERE\s", re.I)
_LOCK_TAIL = re.compile(r"\sFOR\s+(?:NO\s+KEY\s+)?(?:KEY\s+)?(?:UPDATE|SHARE)\b.*$", re.I)


def brief(text: str, n: int = TEXT_CHARS) -> str:
    """标题里的语句截到 n 字(与表里的语句同长)。超长时先截 WHERE 后面的条件:表名、SET 后面的列名在条件前面,
    句末的 FOR UPDATE / FOR SHARE 也留着;条件之前就放不下时从尾部截。"""
    text = str(text or "")
    where = _WHERE.search(text) if len(text) > n else None
    if where is None:
        return trunc(text, n)
    lock = _LOCK_TAIL.search(text, where.end())
    tail = text[lock.start():] if lock else ""
    head, cond = text[:where.end()], text[where.end():len(text) - len(tail)]
    room = n - len(head) - len(tail)
    return head + cond[:room].rstrip() + "…" + tail if room > 0 else trunc(text, n)


def shape(query: str) -> str:
    """语句形状:常量换成 ?、空白压成一个;空语句记成「（无语句文本）」。"""
    text = _SPACE.sub(" ", _NUMBER.sub("?", _STRING.sub("?", str(query or "")))).strip()
    return text or "（无语句文本）"


def _secs(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _age(value) -> Optional[float]:
    """事务已开始的秒数;取不到(旧正文没有这一列、空值)为 None,不当成 0。"""
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def groups(rows: Sequence[Mapping]) -> List[Dict]:
    """事务中空闲的行 → 按语句形状归并 [{shape, count, max_idle, users, ages}],会话数多的在前(同数按最长空闲)。
    ages:各会话的事务已开始秒数(取不到的不计),最早 / 最近开始与近 10 分钟新开几个都从它算。"""
    out: Dict[str, Dict] = {}
    for row in rows:
        if row.get("state") != IIT:
            continue
        key = shape(row.get("query"))
        g = out.setdefault(key, {"shape": key, "count": 0, "max_idle": 0.0, "users": [], "ages": []})
        g["count"] += 1
        g["max_idle"] = max(g["max_idle"], _secs(row.get("state_age_s")))
        age = _age(row.get("xact_age_s"))
        g["ages"] += [age] if age is not None else []
        user = str(row.get("usename") or "").strip()
        if user and user not in g["users"]:
            g["users"].append(user)
    return sorted(out.values(), key=lambda g: (-g["count"], -g["max_idle"], g["shape"]))


def start_facts(ages: Sequence[float]) -> Tuple[str, str, str]:
    """(最早一条事务开始于, 最近一条事务开始于, 近 10 分钟新开几个);一个都取不到时三项都写「取不到」。"""
    if not ages:
        return NO_TIME, NO_TIME, NO_TIME
    return (human_secs(int(max(ages))) + "前", human_secs(int(min(ages))) + "前",
            str(sum(1 for a in ages if a <= RECENT_S)))


IDLE_TEXT = "最长空闲 %.0f 秒"


def trend(g: Mapping) -> str:
    """标题里一类语句自己的读数:最早一条多久前开始、最长空闲几秒、近 10 分钟还新开几个(没有新开时写最近一条也是
    多久前)。只按这一次取数里的开始时刻说,不说「在增长」—— 那要两次计数才说得出;取不到开始时刻时只写最长空闲。"""
    ages = g.get("ages") or []
    idle = IDLE_TEXT % float(g.get("max_idle") or 0)
    if not ages:
        return "（%s）" % idle
    recent = sum(1 for a in ages if a <= RECENT_S)
    tail = RECENT_SOME % recent if recent else RECENT_NONE % human_secs(int(min(ages)))
    return "（最早一条事务 %s前开始，%s，%s）" % (human_secs(int(max(ages))), idle, tail)


def _row(g: Mapping) -> List[str]:
    return [trunc(g["shape"], TEXT_CHARS), str(g["count"]), "%.0f" % g["max_idle"], "、".join(g["users"][:3]),
            *start_facts(g.get("ages") or [])]


def scope(fetched: int, total: int, capped: bool) -> Tuple[str, Dict]:
    """标题里的个数说法与 cut(见文件头「个数与截断」)。capped:这次取数取满了行数上限。"""
    if total <= 0 or fetched == total:
        return ALL % fetched, {}
    if capped and fetched < total:
        return CAPPED % (total, fetched), {"shown": fetched, "total": total, "what": WHAT}
    return DRIFTED % (fetched, total), {}


def build(rows: Sequence[Mapping], total: int, limit: int = FETCH_LIMIT) -> Optional[DimResult]:
    """取到的行(取数上限 limit 行)+ 连接维度数出的事务中空闲总数 → 一维;没有事务中空闲的行时 None。"""
    gs = groups(rows)
    if not gs:
        return None
    fetched = sum(g["count"] for g in gs)
    shown, rest = gs[:SHOWN], gs[SHOWN:]
    table = [_row(g) for g in shown]
    if rest:
        table.append(["其余 %d 类语句" % len(rest), str(sum(g["count"] for g in rest)),
                      "%.0f" % max(g["max_idle"] for g in rest), "",
                      *start_facts([a for g in rest for a in g.get("ages") or []])])
    lead = "；".join(GROUP_PHRASE % (brief(g["shape"]), g["count"], trend(g)) for g in shown[:3])
    basis = RECENT_BASIS if any(g.get("ages") for g in shown[:3]) else ""
    said, cut = scope(fetched, total, len(rows) >= limit > 0)
    return DimResult(dimension=DIM_IIT_SQL, available=True, headers=list(HEADERS), rows=table,
                     headline="事务中空闲会话%s，按语句归并 %d 类：%s%s" % (said, len(gs), lead, basis), cut=cut)


def pointed(xact: DimResult, grouped: DimResult) -> DimResult:
    """归并没有截断(本维不带 cut)时,长事务维度的截断说明改指向归并这一维(新对象,不改入参);真截断时原样。"""
    if grouped.cut:
        return xact
    return dataclasses.replace(xact, cut={**xact.cut, "see": grouped.dimension})


def with_grouping(runner, dims: Sequence) -> list:
    """长事务维度带 cut(事务中空闲明细不全)时取一次大上限的明细、按语句归并,新维度插在长事务维度后面;否则原样。"""
    xact = next((d for d in dims if d.dimension == DIM_XACT and d.available and d.cut), None)
    if xact is None:
        return list(dims)
    try:
        rows = runner.run("health.long_xact", {"limit": FETCH_LIMIT})
    except access.QueryError:
        return list(dims)
    grouped = build(rows or [], int(xact.cut.get("total") or 0), FETCH_LIMIT)
    if grouped is None:
        return list(dims)
    out: list = []
    for d in dims:
        out += [pointed(d, grouped), grouped] if d is xact else [d]
    return out
