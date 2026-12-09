"""事后：没有算子级数据时，找出内存最高的 SQL，并推断是哪类算子占的内存（不依赖改数据库参数）。

2026-12-01 v1.5.5 缘由:现场生产参数固定(resource_track_level=query),WLM 算子级没有数据;冲高过去后,
按会话拆的内存上下文也看不到了。这里把两种证据放进同一张表(同一条 SQL 合并成一行):

1. **SQL 执行历史里单条内存最高的 SQL**(L4 取自 statement_history.used_memory 时由 oplayer 传入):
   覆盖所有算子,但只说「这条 SQL 用了多少」。
2. **SQL 的排序 / 哈希连接统计(实测)**:dbe_perf.statement 每条归一化 SQL 的 sort_mem_used / sort_spill_size /
   hash_mem_used / hash_spill_size(KB,GaussDB 25.1.32 官方文档 STATEMENT 视图)。openGauss 5.0.3 2026-12-01 实测:200 万行自连接
   记 hash_mem_used 12888 KB、hash_spill_size 41038 KB;落盘的大排序 sort_mem_used 记 0、sort_spill_size 279992 KB;
   **哈希聚合、集合运算、物化不计入**(group by id 的 HashAggregate、EXCEPT 的 HashSetOp 两组都是 0)。
   所以按「内存 + 落盘」排,并如实写清覆盖范围。

然后对排在最前面的几条 SQL 取 statement_history 里最近一次的执行计划(白名单已有的 explain.plan_from_history),
按计划里吃 work_mem 的算子处理的行数 × 行宽粗估数据量,最大的那个就是推断的大内存算子 —— 一律标「推断」并写明依据;
取不到计划就如实说,并指向 gaussdb-explain。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Optional

from common import access  # noqa: E402
import opclass
from model import DIM_OPERATOR, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import f, i64, mb_fine, summarize_err, trunc

SORT_HASH_SCRIPT = "memanalyze.sql_sort_hash"
PLAN_SCRIPT = "explain.plan_from_history"
PLAN_LOOKUPS = 3          # 只给最前面几条取计划:statement_history 按 unique_query_id 查没有索引,每条一次扫描
SHOWN = 10                # 表里最多几条
_MARGIN = 3               # 多取几倍,留给 syssql 筛掉内核 / 诊断工具 / 平台运维账号的 SQL
_KB_PER_MB = 1024.0
_MB = 1024.0 * 1024.0
_DASH = "—"

SOURCE = "dbe_perf.statement 的排序 / 哈希连接统计 + 执行计划推断"
SOURCE_WITH_HISTORY = "SQL 执行历史 + dbe_perf.statement 的排序 / 哈希连接统计 + 执行计划推断"
NOTE_STATS = ("「每次排序 / 哈希连接」取自每条 SQL 自统计重置以来的累计、折成平均每次执行（实测值），只覆盖排序与哈希连接 —— "
              "哈希聚合、集合运算、物化不计入这几列；落盘的排序「内存」可能记 0，所以按内存 + 落盘排。")
NOTE_HISTORY = "「单条内存」取自 SQL 执行历史（statement_history.used_memory），是近一天已执行完的语句各自用了多少内存，覆盖所有算子。"
# 2026-12-01 v1.5.6(评测试跑发现):原来只说「不是实测内存」,模型另跑 gaussdb-explain 拿到一棵计划,把它当成「当时实际执行的
# 计划」,回答里写成「实际执行计划」、整段不提推断。这里把两件事都说直白:内存是粗估;explain 现在给的是估算计划
NOTE_PLAN = ("「推断」是按 SQL 执行历史里这条 SQL 最近一次的执行计划，用算子处理的行数 × 行宽粗估出来的，不是实测内存，"
             "说到这一列或引用该估算数据量时，每一处都要写明是推断（即使计划来自 statement_history，rows × width 仍是推断值）。"
             "另用 gaussdb-explain 看这条 SQL 的计划时，那是现在做的估算计划，不是当时实际执行的计划，"
             "不能拿它把推断说成实测。")
# 标题行里推断那一段的前缀:比表格里的「推断：」多说一句是怎么来的(表格列名已写「推断，依据执行计划」)
_HEADLINE_INFER = "推断（按执行计划粗估，不是实测）："
_PLAN_GAP = "执行计划没取到（%s）：推断不了是哪个算子，要看计划请把 unique_sql_id 交给 gaussdb-explain。"
_NO_PLAN = "—（SQL 执行历史里没有它的执行计划）"


# ---- 执行计划解析(纯函数) -------------------------------------------------------------------------
_NODE_LINE = re.compile(
    r"^\s*(?:->\s*)?(?P<name>[A-Za-z][^()]*?)\s+\(cost=[\d.]+\.\.[\d.]+\s+rows=(?P<rows>\d+)\s+width=(?P<width>\d+)\)"
    r"(?:\s*\(actual time=[\d.]+\.\.[\d.]+\s+rows=(?P<arows>\d+)\s+loops=\d+\))?")


@dataclass(frozen=True)
class PlanOp:
    name: str
    kind: str
    rows: int
    width: int
    actual: bool            # 行数是实际值(计划带 actual)还是估算值

    def data_mb(self) -> Optional[float]:
        """处理的数据量粗估(行数 × 行宽);哈希连接节点本身不算(建哈希表的是它下面的 Hash 节点)。"""
        if self.kind == opclass.HASH_JOIN and "join" in self.name.lower():
            return None
        return self.rows * self.width / _MB


def parse_plan(text: str) -> tuple:
    """执行计划文本 → 吃 work_mem 的算子们(PlanOp)。认不出的行(Datanode Name、Filter、Sort Key…)跳过。"""
    out = []
    for line in str(text or "").splitlines():
        m = _NODE_LINE.match(line)
        if not m:
            continue
        name = " ".join(m.group("name").split())
        kind = opclass.plan_kind(re.sub(r"\s+on\s+.*$", "", name))
        if kind is None:
            continue
        actual = m.group("arows") is not None
        rows = i64(m.group("arows") if actual else m.group("rows"))
        out.append(PlanOp(name, kind, rows, i64(m.group("width")), actual))
    return tuple(out)


def infer(text: str) -> Optional[PlanOp]:
    """推断的大内存算子:数据量最大的那个;都算不出数据量时取第一个吃 work_mem 的算子;没有返回 None。"""
    ops = parse_plan(text)
    sized = [op for op in ops if op.data_mb() is not None]
    if sized:
        return max(sized, key=lambda op: op.data_mb())
    return ops[0] if ops else None


def infer_text(op: Optional[PlanOp]) -> str:
    if op is None:
        return "推断：计划里没有排序 / 哈希 / 物化这类吃 work_mem 的算子"
    size = op.data_mb()
    if size is None:
        return "推断：%s（%s），计划里看不出数据量" % (op.name, op.kind)
    return "推断：%s（%s），%s %d 行 × %d 字节 ≈ %s（这是推断值，非实测内存）" % (
        op.name, op.kind, "实际" if op.actual else "估算", op.rows, op.width, mb_fine(size))


# ---- 排序 / 哈希连接统计 ----------------------------------------------------------------------------
@dataclass(frozen=True)
class SortHash:
    sql_id: str
    calls: int
    sort_mb: float          # 以下四项都是平均每次执行
    sort_spill_mb: float
    hash_mb: float
    hash_spill_mb: float
    query: str

    @staticmethod
    def of(r: dict) -> "SortHash":
        n = max(i64(r.get("n_calls")), 1)

        def per(key: str) -> float:          # KB 累计 → MB / 每次执行
            return f(r.get(key)) / _KB_PER_MB / n

        return SortHash(str(r.get("unique_sql_id") or ""), i64(r.get("n_calls")), per("sort_mem_used"),
                        per("sort_spill_size"), per("hash_mem_used"), per("hash_spill_size"), str(r.get("query") or ""))

    def main(self) -> tuple:
        """(实测的主要类别, 内存 + 落盘 MB)。"""
        sort, hashj = self.sort_mb + self.sort_spill_mb, self.hash_mb + self.hash_spill_mb
        return (opclass.SORT, sort) if sort >= hashj else (opclass.HASH_JOIN, hashj)

    def sort_cell(self) -> str:
        return "%s / %s" % (mb_fine(self.sort_mb), mb_fine(self.sort_spill_mb))

    def hash_cell(self) -> str:
        return "%s / %s" % (mb_fine(self.hash_mb), mb_fine(self.hash_spill_mb))


def _sort_hash_rows(runner, cat, want: int) -> tuple:
    """(筛过的行, 取不到的原因)。"""
    from common import syssql
    vi = cat.get("stmt_summary")
    if not vi.available:
        return [], "SQL 的排序 / 哈希连接统计取不到（%s）" % vi.reason
    try:
        rows = runner.run(SORT_HASH_SCRIPT, {"limit": want * _MARGIN})
    except access.QueryError as exc:
        return [], "SQL 的排序 / 哈希连接统计没取到（%s）" % summarize_err(exc).split("\n")[0].rstrip("。")
    kept = syssql.screen(rows or [], want=want, sql_id=lambda r: r.get("unique_sql_id"),
                         text=lambda r: r.get("query"), user=lambda r: r.get("user_name") or "",
                         shown_chars=300).kept
    return kept, ("" if kept else "SQL 的排序 / 哈希连接统计里没有用过排序或哈希连接内存的业务 SQL")


def _sort_hash_finding(s: SortHash, th: Thresholds, plan_inference: str):
    kind, mb = s.main()
    if mb < th.session_hog_mb:
        return None
    basis = ("unique_sql_id %s 平均每次执行的%s要处理约 %s（内存 + 落盘，实测统计），SQL：%s"
             % (s.sql_id, kind, mb_fine(mb), trunc(s.query, 80)))
    if plan_inference.startswith("推断："):
        basis += "；按执行计划" + plan_inference
    return Finding(DIM_OPERATOR, "MEM_SQL_SORT_HASH", Severity.WARN, "单次执行的%s处理量（内存与落盘）" % kind, mb_fine(mb),
                   ">=%s" % mb_fine(th.session_hog_mb),
                   basis)


# ---- 合并成一张表 -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Item:
    sql_id: str
    used: str                     # SQL 执行历史里的单条内存;不在那份名单里是 "—"
    stats: Optional[SortHash]     # 排序 / 哈希连接统计;不在那份名单里是 None
    query: str


def merge(candidates, stats) -> tuple:
    """SQL 执行历史的名单在前(按单条内存),统计名单里其余的接在后面;同一条 SQL 合并成一行(纯函数)。"""
    by_id = {s.sql_id: s for s in stats}
    head = tuple(Item(sid, used, by_id.get(sid), q) for sid, used, q in candidates)
    seen = {it.sql_id for it in head}
    tail = tuple(Item(s.sql_id, _DASH, s, s.query) for s in stats if s.sql_id not in seen)
    return (head + tail)[:SHOWN]


_NO_PLAN_FALLBACK = "SQL 执行历史里没有这几条 SQL 的执行计划"


def _plan_of(runner, sql_id: str) -> str:
    """最近一次的执行计划文本;没有记录返回空串。查询失败抛 access.QueryError(由调用方停手)。"""
    rows = runner.run(PLAN_SCRIPT, {"sid": i64(sql_id)}) or []
    return str(rows[0].get("query_plan") or "") if rows else ""


_UNPARSED = "—（执行计划的格式认不出，推断不了，请交给 gaussdb-explain）"


def _cell_of(plan: str) -> str:
    """一份计划 → 表格里的一格。认不出任何计划节点(例如表格式的计划)时如实说认不出,不说成「没有这类算子」。"""
    if not plan.strip():
        return _NO_PLAN
    if not any(_NODE_LINE.match(line) for line in plan.splitlines()):
        return _UNPARSED
    return infer_text(infer(plan))


def _inferences(runner, sql_ids) -> tuple:
    """前 PLAN_LOOKUPS 条各取一次计划 → ({sql_id: 推断文字}, 一条都没推断出来时的原因)。

    查询本身失败(权限、白名单)就不再试下一条:原因多半相同,每试一次都是一次 statement_history 扫描。"""
    cells: dict = {}
    for sid in list(sql_ids)[:PLAN_LOOKUPS]:
        try:
            plan = _plan_of(runner, sid)
        except access.QueryError as exc:
            reason = summarize_err(exc).split("\n")[0].rstrip("。")
            return cells, ("" if any(v != _NO_PLAN for v in cells.values()) else reason)
        cells = {**cells, sid: _cell_of(plan)}
    found = any(v != _NO_PLAN for v in cells.values())
    return cells, ("" if found or not cells else _NO_PLAN_FALLBACK)


_NOT_LOOKED = "—（只给前 %d 条取执行计划）" % PLAN_LOOKUPS


def _row(it: Item, cells: dict, with_used: bool) -> list:
    used = [it.used] if with_used else []
    return [it.sql_id] + used + [it.stats.sort_cell() if it.stats else _DASH,
                                 it.stats.hash_cell() if it.stats else _DASH,
                                 cells.get(it.sql_id, _NOT_LOOKED), trunc(it.query, 60)]


def _headline(items: tuple, cells: dict, from_history: bool) -> str:
    top = items[0]
    if from_history and top.used != _DASH:
        head = "SQL 执行历史里单条内存最高：unique_sql_id %s（%s）" % (top.sql_id, top.used)
    else:
        kind, mb = top.stats.main()
        head = "单次执行排序 / 哈希连接内存需求最高：unique_sql_id %s，主要是%s（平均每次约 %s，实测统计）" % (
            top.sql_id, kind, mb_fine(mb))
    plan = cells.get(top.sql_id, _NO_PLAN)
    if not plan.startswith("推断"):
        return head
    # 标题行比表格多说一句「按执行计划粗估，不是实测」:模型转述多半只引标题行(2026-12-01 v1.5.6,评测试跑发现)
    said = _HEADLINE_INFER + plan[len("推断："):] if plan.startswith("推断：") else plan
    return head + "；" + said


def _note(from_history: bool, has_stats: bool, stats_why: str, plan_gap: str) -> str:
    parts = [NOTE_HISTORY if from_history else "", NOTE_STATS if has_stats else stats_why.rstrip("。") + "。",
             NOTE_PLAN, _PLAN_GAP % plan_gap if plan_gap else ""]
    return "".join(p for p in parts if p.strip("。"))


def collect(runner, cat, th: Thresholds, top: int, candidates=()) -> DimResult:
    """L5 的事后来源。candidates = ((unique_sql_id, 单条内存, SQL), …):L4 取自 SQL 执行历史时由 oplayer 传入。"""
    kept, why = _sort_hash_rows(runner, cat, min(int(top), SHOWN))
    stats = tuple(SortHash.of(r) for r in kept)
    items = merge(candidates, stats)
    if not items:
        return degraded(DIM_OPERATOR, why)
    cells, plan_gap = _inferences(runner, [it.sql_id for it in items])
    if not stats and not any(v.startswith("推断") for v in cells.values()):
        return degraded(DIM_OPERATOR, "%s；%s" % (why.rstrip("。"), (_PLAN_GAP % (plan_gap or _NO_PLAN_FALLBACK)).rstrip("。")))
    from_history = bool(candidates)
    hits = (_sort_hash_finding(s, th, cells.get(s.sql_id, "")) for s in stats)
    used_col = ["单条内存（执行历史）"] if from_history else []      # 没有执行历史这一来源时整列都是「—」,不出
    return DimResult(
        dimension=DIM_OPERATOR, available=True, source=SOURCE_WITH_HISTORY if from_history else SOURCE,
        headers=["unique_sql_id"] + used_col + ["每次排序 内存 / 落盘", "每次哈希连接 内存 / 落盘",
                                                "大内存算子（推断，依据执行计划）", "SQL"],
        rows=[_row(it, cells, from_history) for it in items], findings=[h for h in hits if h is not None],
        headline=_headline(items, cells, from_history), note=_note(from_history, bool(stats), why, plan_gap))
