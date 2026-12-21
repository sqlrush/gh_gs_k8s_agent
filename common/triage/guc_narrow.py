"""GUC 参数差异缩到相邻两次快照(v1.7.3 rc10)。

起因(通用):gaussdb-changes 没指定快照时比的是回溯窗口两端(默认 24 小时),给了快照也常是一大段。参数只知道「在这
一大段里改的」,区间宽到盖住变更前后的读数时段时,谁先谁后就定不了。WDR 每次快照都存一份全量参数,所以对中间的快照
二分:看「起点 → 中间那次」的差异里这个参数是不是已经是新值,一步步缩到相邻两次快照(精度是一个快照间隔)。

- 只用现成的只读脚本 change.config_diff,不加新 SQL;几个参数落在同一个中间点时只查一次。
- 缩到相邻的 (k, k+1) 后,k 不是起点时再比一次 k → k+1,差异里要有这个参数:某次快照没存参数时差异是空的,二分会
  把它当成「还是旧值」,这一步把这种情况挡下来(没对上就注明没取到,保留原区间)。
- 查询总数不超过 MAX_QUERIES,过了 MAX_SECONDS 不再发新查询(在途的那条按单项超时);没取到或到上限就停:保留原区间
  并注明没缩成。到上限时已经缩到的那一段(变成新值就发生在这一段里)记成「可再比」,照这一段再取一次接着缩。
- 局限:两次快照之间只看得到两头的值,区间里改走又改回(a → b → c → b)看不出来,缩到的是其中一次变成新值的时刻。
- 不改入参:返回新的行,每行多一个 snapshots(与输出里的 config_diff_snapshots 同形,另带缩小前的区间或没缩成的原因)。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from ..grmp.safe_call import safe_run
from ..skillrecord import changes as change_record      # 记账摘要里的说法(缩小前的区间、没缩成的原因)以那边为准

SCRIPT = "change.config_diff"
MAX_QUERIES = 12
MAX_SECONDS = 15.0
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
NOTE_LIMIT = "查询次数或时长到上限"
NOTE_FAILED = "中间快照的参数差异没取到"
DONE = "done"
PAIR = change_record.SNAP_PAIR

Values = Dict[str, FrozenSet[str]]          # 参数名 → 终点那次快照里的值(多节点时可能不止一个)
Answer = Union[Values, str]                 # 取到的差异,或没取到的原因
Budget = Tuple[int, float]                  # (还能查几次, 截止时刻)


@dataclass(frozen=True)
class _Search:
    """一个参数的二分状态:ids[lo] 那次还不是新值,ids[hi] 那次已是新值;state 为空是还在缩,DONE 是缩成了,其余是原因。"""
    lo: int
    hi: int
    state: str = ""

    @property
    def open(self) -> bool:
        return not self.state and self.hi - self.lo > 1

    @property
    def mid(self) -> int:
        return (self.lo + self.hi) // 2


def snapshot_ids(points: Sequence[Any], begin: Optional[int], end: Optional[int]) -> Tuple[int, ...]:
    """[begin, end] 里有的快照号(升序);两端不在快照列表里时为空(不猜)。"""
    if begin is None or end is None:
        return ()
    ids = sorted({int(p.ref) for p in points if getattr(p, "ref", None) is not None and begin <= int(p.ref) <= end})
    return tuple(ids) if ids and ids[0] == int(begin) and ids[-1] == int(end) else ()


def _key(row: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    name = str(row.get("param_name") or "").strip()
    return (name, str(row.get("new_val") or "").strip()) if name else None


def _values(rows: Sequence[Mapping[str, Any]]) -> Values:
    out: Dict[str, set] = {}
    for row in rows:
        key = _key(row)
        if key:
            out.setdefault(key[0], set()).add(key[1])
    return {name: frozenset(vals) for name, vals in out.items()}


def _asker(runner: Any, clock: Callable[[], float]) -> Callable[[int, int, Budget], Tuple[Answer, Budget]]:
    def ask(begin: int, end: int, budget: Budget) -> Tuple[Answer, Budget]:
        left, deadline = budget
        if left <= 0 or clock() >= deadline:
            return NOTE_LIMIT, budget
        res = safe_run(runner, SCRIPT, {"begin_snap": int(begin), "end_snap": int(end)})
        return (_values(res.rows) if res.ok else NOTE_FAILED), (left - 1, deadline)
    return ask


def _step(search: _Search, key: Tuple[str, str], got: Answer) -> _Search:
    if isinstance(got, str):
        return replace(search, state=got)
    already = key[1] in got.get(key[0], frozenset())
    return replace(search, hi=search.mid) if already else replace(search, lo=search.mid)


def _bisect(ask, ids: Sequence[int], searches: Dict, budget: Budget) -> Tuple[Dict, Budget]:
    while any(s.open for s in searches.values()):
        for mid in sorted({s.mid for s in searches.values() if s.open}):
            got, budget = ask(ids[0], ids[mid], budget)
            searches = {k: _step(s, k, got) if s.open and s.mid == mid else s for k, s in searches.items()}
    return searches, budget


def _check(search: _Search, key: Tuple[str, str], got: Answer) -> _Search:
    """k → k+1 的差异里要有这个参数;没取到写原因,取到了却没有写「没取到」(k 那次快照多半没存参数)。"""
    if isinstance(got, str):
        return replace(search, state=got)
    return search if key[0] in got else replace(search, state=NOTE_FAILED)


def _confirm(ask, ids: Sequence[int], searches: Dict, budget: Budget) -> Tuple[Dict, Budget]:
    for lo, hi in sorted({(s.lo, s.hi) for s in searches.values() if not s.state and s.lo > 0}):
        got, budget = ask(ids[lo], ids[hi], budget)
        searches = {k: _check(s, k, got) if not s.state and (s.lo, s.hi) == (lo, hi) else s
                    for k, s in searches.items()}
    return {k: s if s.state else replace(s, state=DONE) for k, s in searches.items()}, budget


def _times(points: Sequence[Any]) -> Dict[int, str]:
    return {int(p.ref): p.at.strftime(TIME_FORMAT) for p in points if getattr(p, "ref", None) is not None}


def _span(ids: Sequence[int], lo: int, hi: int, at: Mapping[int, str]) -> Dict[str, Any]:
    return {"begin_snap": ids[lo], "end_snap": ids[hi], "begin_at": at.get(ids[lo], ""), "end_at": at.get(ids[hi], "")}


def _with_span(row: Mapping[str, Any], search: Optional[_Search], ids: Sequence[int], at: Mapping[int, str]):
    if search is None:
        return dict(row)
    last = len(ids) - 1
    if search.state == DONE:
        found = {**_span(ids, search.lo, search.hi, at), "narrowed_from": PAIR % (ids[0], ids[last])}
        return {**row, "snapshots": found}
    left = search.state == NOTE_LIMIT and (search.lo, search.hi) != (0, last)
    kept = {**_span(ids, 0, last, at), "not_narrowed": search.state,
            **({"left": PAIR % (ids[search.lo], ids[search.hi])} if left else {})}
    return {**row, "snapshots": kept}


def narrow(runner: Any, points: Sequence[Any], begin: Optional[int], end: Optional[int],
           diffs: Sequence[Mapping[str, Any]], *, max_queries: int = MAX_QUERIES, max_seconds: float = MAX_SECONDS,
           clock: Callable[[], float] = time.monotonic) -> Tuple[Dict[str, Any], ...]:
    """参数差异的每一行缩到相邻两次快照。区间本来就相邻、快照对不上或没有差异时原样返回(每行一份新 dict)。"""
    ids = snapshot_ids(points, begin, end)
    if len(ids) < 3 or not diffs:
        return tuple(dict(r) for r in diffs)
    keys = {k for k in (_key(r) for r in diffs) if k}
    ask = _asker(runner, clock)
    budget: Budget = (int(max_queries), clock() + float(max_seconds))
    searches, budget = _bisect(ask, ids, {k: _Search(0, len(ids) - 1) for k in keys}, budget)
    searches, _ = _confirm(ask, ids, searches, budget)
    at = _times(points)
    return tuple(_with_span(r, searches.get(_key(r)), ids, at) for r in diffs)


def lines(rows: Sequence[Mapping[str, Any]]) -> List[str]:
    """文字报告里每个缩过的参数一行。"""
    out = []
    for row in rows:
        snaps = row.get("snapshots") if isinstance(row, Mapping) else None
        if not isinstance(snaps, Mapping) or not (snaps.get("narrowed_from") or snaps.get("not_narrowed")):
            continue
        when = "（%s → %s）" % (snaps.get("begin_at"), snaps.get("end_at")) if snaps.get("begin_at") else " "
        where = PAIR % (snaps["begin_snap"], snaps["end_snap"]) + when
        out.append("- 参数 %s 在 %s之间改的%s。" % (row.get("param_name"), where, change_record.narrow_note(snaps)))
    return out
