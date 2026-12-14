"""窗口内新出现的语句按起点为零计入 Top SQL 排行(2026-12-09,试跑发现)。

wdr.top_sql 按「两端都有」求差:起点快照里没有、窗口内才出现的语句(end_only)只能列成「缺少完整窗口耗时」,
不参与排行 —— 窗口中途上线的一批语句整体掉出 Top SQL,表下只剩一句话加 5 个示例;换成一条新上线的大语句也一样漏掉。
gaussdb-topsql 按同一规则修过(delta.py 的 Sample.complete 与 _zero_start),这里照搬:

  · 起点取数**没截断**(返回行数不到取数宽度)时,起点里查不到 = 那一刻还没有这条语句、累计为零 →
    终点累计值就是窗口内的量,整条计入排行,查询列标「〔窗口内新出现〕」;
  · 起点取数截断了(语句太多,可能有没取到的)→ 查不到说明不了什么,仍按缺起点列出、不参与排行。

起点、终点的累计值都取 topsql.snap_statement(某个快照时刻按 sql_id 聚合的累计值,白名单里已有,
topsql 时间段榜用的同一条;只取调用次数 > 0 的语句,所以没截断时查不到就是累计为零)。它不带落盘与物理读,
这两列对新出现的语句写「未采到」。终点取数截断时,累计耗时排在取数宽度之外的新语句仍按缺起点处理。
wdr.top_sql 真返回了 end_only 的语句时才多取这两次;其余情况不多发查询。

**新语句很多时补示例。** 窗口内新出现的语句成批(NEW_EXAMPLES_MIN 条及以上)时,单条多半排不进 Top 表,
只看 WDR 的人拿不到一个 sql_id 去取全文;表后那句说明后面补「示例(按窗口耗时取前 NEW_EXAMPLES 条)」,
再按去掉常量后的写法归组,同一写法够多(SHAPE_GROUP_MIN)的写成「同一写法 N 条」—— 把常量直接拼进语句、
每换一个取值就成一条新语句,正是这种成批出现的常见来源。只用已经取到的行,不多发查询。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Mapping, NamedTuple, Optional, Tuple

from util import summarize_err
from wdr_topsql import _WINDOW_GAPS

from common import access  # 由入口脚本把仓库根放上 sys.path

SNAP_SCRIPT = "topsql.snap_statement"
# 起点、终点都按这个宽度取。与 topsql 时间段榜给起点的宽度相同(instr_unique_sql_count 默认 10000 的一半)。
PROBE_WIDTH = 5000
NEW_MARK = "〔窗口内新出现〕"
_END_ONLY = _WINDOW_GAPS["end_only"]
NOTES_IDS_MAX = 50              # JSON 里最多列这么多条新出现语句的 sql_id
NEW_EXAMPLES_MIN = 20           # 新出现的语句达到这么多条时,在说明后补示例 sql_id
NEW_EXAMPLES = 3                # 示例条数(按窗口耗时取前几条)
SHAPE_GROUP_MIN = 5             # 去掉常量后同一写法至少这么多条才点出来
SHAPE_GROUPS_MAX = 2            # 最多点出几种写法
SHAPE_CHARS = 120               # 写法比去掉常量后的前这么多个字符(查询文本可能被截断,截断处各条长短不一)
# 两个取数来源截断长度不同(累计值脚本只留前 80 个字符,Top SQL 脚本留得长):较短的写法不少于这么多字符、
# 又正好是较长写法的开头时,算同一写法 —— 否则同一批拼常量的语句按来源被拆成两组。
SHAPE_PREFIX_MIN = 60
ACCOUNTS_MAX = 3                # 每组最多写几个执行账号
_LITERAL = re.compile(r"'(?:[^']|'')*'?|(?<![\w$])[-+]?\d+(?:\.\d+)?(?![\w$])|\$\d+")
_LIST = re.compile(r"\?(?:\s*,\s*\?)+")      # IN (?, ?, ?) 与 IN (?) 算同一写法
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Fresh:
    """items:按起点为零算出的窗口量 (sid, query, calls, elapsed_us, cpu_us, None, None);
    rest:仍缺完整窗口耗时的语句;note:表后那一句(没有新语句时空串);begin_complete:起点取数没截断。"""
    items: Tuple[tuple, ...] = ()
    rest: Mapping[str, dict] = field(default_factory=dict)
    note: str = ""
    begin_complete: Optional[bool] = None
    users: Mapping[str, tuple] = field(default_factory=dict)    # sid → 终点累计值里的执行账号(去重)

    @property
    def ids(self) -> frozenset:
        return frozenset(it[0] for it in self.items)


class ShapeGroup(NamedTuple):
    count: int
    sql_id: str                 # 组内窗口耗时最高的那条
    accounts: tuple             # 组内语句的执行账号(去重,按耗时先后)


def _us(raw) -> Optional[int]:
    """「秒,两位小数」的字符串 → 微秒;空值或不是数字时 None(不当 0)。"""
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return int(value * 1000000) if value.is_finite() and value >= 0 else None


def _count(raw) -> Optional[int]:
    try:
        value = int(Decimal(str(raw)))
    except (InvalidOperation, ValueError):
        return None
    return value if value >= 0 else None


def _probe(runner, snap: int) -> Tuple[Mapping[str, dict], bool]:
    """(sid → 该快照时刻的累计行, 没截断)。"""
    rows = list(runner.run(SNAP_SCRIPT, {"snap": snap, "limit": PROBE_WIDTH}) or [])
    by_sid = {str(r.get("unique_sql_id") or ""): r for r in rows}
    by_sid.pop("", None)
    return MappingProxyType(by_sid), 0 < len(rows) < PROBE_WIDTH


def _item(sid: str, row: dict, gap: Optional[dict]) -> Optional[tuple]:
    elapsed = _us(row.get("total_sec"))
    if elapsed is None or elapsed <= 0:
        return None
    query = (gap or {}).get("query") or str(row.get("query") or "")
    return (sid, query, _count(row.get("calls")), elapsed, _us(row.get("cpu_sec")), None, None)


def _candidates(end_rows: Mapping[str, dict], begin_rows: Mapping[str, dict], measured: set, gaps: dict) -> list:
    """终点有、起点没有、wdr.top_sql 也没算出差额的语句。只认 end_only 或 wdr.top_sql 没返回的(它的缺口按 sid 序限行)。"""
    out = []
    for sid, row in end_rows.items():
        if sid in begin_rows or sid in measured:
            continue
        gap = gaps.get(sid)
        if gap is not None and gap.get("reason") != _END_ONLY:
            continue
        out.append((sid, row, gap))
    return out


def _new_note(items: tuple, end_complete: bool, users: Optional[Mapping[str, tuple]] = None) -> str:
    tail = "" if end_complete else "终点取数截断，累计耗时排在前 %d 名之外的新语句没算进来。" % PROBE_WIDTH
    return ("其中 %d 条起点快照里没有、窗口内才出现，按起点为零计入排行（查询列标%s；它们的落盘、物理读未采到）。%s%s"
            % (len(items), NEW_MARK, examples_text(items, users), tail))


def _users(row) -> tuple:
    """终点累计值里每个节点的执行账号(participant_counters 第 2 项),去重保序;取不到时空元组。"""
    raw = row.get("participant_counters")
    try:
        parts = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return ()
    names = (str(p[1]) for p in (parts if isinstance(parts, list) else ())
             if isinstance(p, (list, tuple)) and len(p) > 1 and p[1] not in (None, ""))
    return tuple(dict.fromkeys(names))


def shape(text) -> str:
    """去掉常量后的写法(字符串、数字、$n 换成 ?,连续的 ? 列表并成一个),小写、压空白,取前 SHAPE_CHARS 个字符。"""
    body = _LIST.sub("?", _LITERAL.sub("?", str(text or "")))
    return _SPACE.sub(" ", body).strip().lower()[:SHAPE_CHARS]


def _grouped(items: tuple) -> list:
    """按写法分组的 sid 列表(组内保持 items 的顺序)。写法由短到长处理,开头与已有组相同(≥ SHAPE_PREFIX_MIN)的并进去。
    没有字母的写法(文本缺失、只剩 ?)不归组。"""
    by_shape = defaultdict(list)        # 局部累加,不外泄
    for it in items:
        key = shape(it[1])
        if any(ch.isalpha() for ch in key):
            by_shape[key].append(it[0])
    heads, lengths = {}, []
    for key in sorted(by_shape, key=len):
        head = next((key[:n] for n in lengths if key[:n] in heads), key)
        if head == key:
            heads[key] = []
            if len(key) >= SHAPE_PREFIX_MIN and len(key) not in lengths:
                lengths.append(len(key))
        heads[head].extend(by_shape[key])
    order = {it[0]: i for i, it in enumerate(items)}
    return [sorted(ids, key=order.__getitem__) for ids in heads.values()]


def shape_groups(items: tuple, users: Optional[Mapping[str, tuple]] = None) -> Tuple[ShapeGroup, ...]:
    """同一写法够 SHAPE_GROUP_MIN 条的组,按条数降序,最多 SHAPE_GROUPS_MAX 组。items 已按窗口耗时降序。"""
    users = users or {}
    big = sorted((ids for ids in _grouped(items) if len(ids) >= SHAPE_GROUP_MIN), key=lambda ids: -len(ids))
    return tuple(ShapeGroup(len(ids), ids[0], tuple(dict.fromkeys(u for sid in ids for u in users.get(sid, ()))))
                 for ids in big[:SHAPE_GROUPS_MAX])


def _group_text(g: ShapeGroup) -> str:
    accounts = ""
    if g.accounts:
        shown = "、".join(g.accounts[:ACCOUNTS_MAX])
        more = len(g.accounts) - ACCOUNTS_MAX
        accounts = "，账号 %s%s" % (shown, " 等 %d 个" % len(g.accounts) if more > 0 else "")
    return "同一写法 %d 条（如 sql_id %s%s）" % (g.count, g.sql_id, accounts)


def examples_text(items: tuple, users: Optional[Mapping[str, tuple]] = None) -> str:
    """新语句够 NEW_EXAMPLES_MIN 条时:示例 sql_id(按窗口耗时取前几条),再点出同一写法成批的;不够时空串。"""
    if len(items) < NEW_EXAMPLES_MIN:
        return ""
    picked = [it[0] for it in items[:NEW_EXAMPLES]]
    text = "示例（按窗口耗时取前 %d 条）：%s。" % (len(picked), "、".join(picked))
    groups = shape_groups(items, users)
    if groups:
        text += ("去掉常量后，%s，多半是把常量直接拼进了语句、每换一个取值就成一条新语句。"
                 % "；".join(_group_text(g) for g in groups))
    return text


def zero_start(runner, b: int, e: int, measured_ids, gaps: dict) -> Fresh:
    """把 end_only 的语句按起点为零算成窗口量。起点截断、取数失败时原样保留缺口并说明原因。"""
    if not any(g.get("reason") == _END_ONLY for g in gaps.values()):
        return Fresh(rest=gaps)
    try:
        begin_rows, begin_complete = _probe(runner, b)
        if not begin_complete:
            return Fresh(rest=gaps, begin_complete=False,
                         note="起点快照的语句取数没取全（%d 条及以上或没取到），窗口内新出现的语句无法按起点为零计算，"
                              "仍按缺起点列出。" % PROBE_WIDTH)
        end_rows, end_complete = _probe(runner, e)
    except access.QueryError as exc:
        return Fresh(rest=gaps, note="取起点、终点的语句累计值失败（%s），窗口内新出现的语句仍按缺起点列出。"
                                     % summarize_err(exc).rstrip("。"))
    found = (_item(sid, row, gap) for sid, row, gap in _candidates(end_rows, begin_rows, set(measured_ids), gaps))
    items = tuple(sorted((it for it in found if it is not None), key=lambda it: -it[3]))
    ids = {it[0] for it in items}
    rest = {sid: g for sid, g in gaps.items() if sid not in ids}
    users = MappingProxyType({sid: _users(end_rows[sid]) for sid in ids})
    return Fresh(items, rest, _new_note(items, end_complete, users) if items else "", True, users)


def merge(measured: list, fresh: Fresh) -> list:
    """实测差额与新出现的语句合在一起,按窗口耗时降序(同耗时时实测的在前,保持 wdr.top_sql 原序)。"""
    return sorted([*measured, *fresh.items], key=lambda it: -it[3])


def mark(sid: str, fresh: Fresh) -> str:
    return NEW_MARK if sid in fresh.ids else ""


def notes(fresh: Fresh) -> dict:
    """进 JSON 的明细;没取起点(没有 end_only)时空字典。"""
    if fresh.begin_complete is None and not fresh.note:
        return {}
    ids = [it[0] for it in fresh.items]
    detail = {"count": len(ids), "sql_ids": ids[:NOTES_IDS_MAX], "begin_complete": fresh.begin_complete}
    groups = shape_groups(fresh.items, fresh.users) if len(ids) >= NEW_EXAMPLES_MIN else ()
    if groups:
        detail = dict(detail, same_shape=[{"count": g.count, "sql_id": g.sql_id, "accounts": list(g.accounts)}
                                          for g in groups])
    return {"new_in_window": detail}
