"""第 4 轮充分性检查(由程序判,设计 §3.3):七个槽是否填满、证据时间是否在窗口内、根因是否有两类以上独立来源。

不足时只针对缺口补采:库外数据(变化、范围两槽)由程序直接补调管控接口并记账 —— 缺这两个槽时补,根因只有
库内一类来源时也补(second_slots:能给出第二类独立来源的库外数据);库内数据给出照抄即可执行的 record 命令。最多两轮,受时限约束;轮次用完或过了取证截止线就提示收尾 —— 没补到的写成假设或「待人工确认」。
assess() 是纯函数(便于单测),check 的读写与补调在 inspect.py 里串起来。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import shlex
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import factlog
from .facts import (SLOT_CAUSE, SLOT_CHANGE, SLOT_EXCLUSION, SLOT_LABELS, SLOT_OBJECT, SLOT_PHENOMENON, SLOT_SCOPE,
                    SLOT_TIME, SOURCE_API, SOURCE_SQL)
from .slots import INSPECT_CATEGORY, MEASURED, SlotBoard, label_line

MAX_CHECK_ROUNDS = 2
CORE_SLOTS = (SLOT_OBJECT, SLOT_TIME, SLOT_PHENOMENON)
PROBLEM_SLOTS = (SLOT_SCOPE, SLOT_CHANGE, SLOT_CAUSE)
WINDOW_MARGIN = _dt.timedelta(minutes=5)       # 窗口两端各放宽 5 分钟(采样粒度与时钟换算误差)
# 变化槽的库外事实(参数修改、平台任务、操作日志、备份)说的是「之前做过什么」:早于时间窗是常态(改备份窗口、
# 改参数常在几天前),往前放宽到 7 天(登记的时间窗上限);仍不许晚于时间窗
CHANGE_LOOKBACK = _dt.timedelta(days=7)
MIN_KINDS = 2
WRAP_UP_LINE = ("- 补采轮次已用完或已过取证截止线：不再取证，按现有证据提交；没补到的写成潜在根因或"
                "「待人工确认」，置信度相应降低。")
LAST_ROUND_LINE = "- 这是最后一轮补采：只针对缺口补下面这些，补完不再跑 check，直接提交；没补到的写成潜在根因或「待人工确认」："
KIND_TEXT = {"sql": "库内 SQL", "api": "管控接口"}
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
# 缺槽时给模型的库内补采命令(record 白名单里的只读技能)
SLOT_SKILLS = {
    SLOT_OBJECT: ("gaussdb-health",),
    SLOT_TIME: ("gaussdb-waitevent",),
    SLOT_PHENOMENON: ("gaussdb-health",),
    SLOT_SCOPE: ("gaussdb-lockwait", "gaussdb-slowsql"),
    SLOT_CHANGE: ("gaussdb-changes",),
    SLOT_CAUSE: ("gaussdb-waitevent",),
    SLOT_EXCLUSION: ("gaussdb-memanalyze snapshot", "gaussdb-waitevent"),
}


@dataclasses.dataclass(frozen=True)
class Report:
    board: SlotBoard
    missing: Tuple[str, ...] = ()
    outside: Tuple[str, ...] = ()
    single_source: Tuple[str, ...] = ()
    api_ids: Tuple[str, ...] = ()
    second_slots: Tuple[str, ...] = ()      # 补库外来源要调哪几个槽的平台数据(只有库内一类来源的根因)
    rounds_used: int = 0
    wrap_up: bool = False
    has_candidates: bool = False
    health_missing: bool = False            # 日检还没有体检实测(「健康」的结论要有体检读数为证)

    @property
    def sufficient(self) -> bool:
        return not (self.missing or self.outside or self.single_source or self.health_missing)


def parse_time(text: Any) -> Optional[_dt.datetime]:
    raw = str(text or "").strip()[:19]
    try:
        return _dt.datetime.strptime(raw, TIME_FORMAT)
    except ValueError:
        return None


def _earliest(item: Any, lo: _dt.datetime) -> _dt.datetime:
    """这条库外实测最早可以早到什么时候:变化槽的往前放宽 CHANGE_LOOKBACK,其余只放宽 WINDOW_MARGIN。"""
    change = getattr(item, "category", "") == INSPECT_CATEGORY and getattr(item, "metric", "") == SLOT_CHANGE
    return lo - (CHANGE_LOOKBACK if change else WINDOW_MARGIN)


def outside_window(items: Iterable[Any], begin: str, end: str) -> Tuple[str, ...]:
    """不在时间窗内的库外实测(§3.7 第 5 条:管控接口的时间不在窗口内的不能用)。窗口没有起点时不查。
    补充:变化槽的库外事实可以早于时间窗(最多 CHANGE_LOOKBACK),说的是故障之前平台上做过什么。"""
    lo, hi = parse_time(begin), parse_time(end)
    if lo is None:
        return ()
    out = []
    for it in items:
        at = parse_time(getattr(it, "ts", ""))
        if at is None or factlog.source_kind(it) != SOURCE_API:
            continue
        if at < _earliest(it, lo) or (hi is not None and at > hi + WINDOW_MARGIN):
            out.append("%s（%s）" % (it.id, it.ts))
    return tuple(out)


def single_source(candidates: Sequence[Mapping[str, Any]], by_id: Mapping[str, Any]) -> Tuple[str, ...]:
    out = []
    for cand in candidates:
        rows = [by_id[e] for e in cand.get("evidence_ids") or () if e in by_id]
        kinds = factlog.kinds_of(rows)
        if len(kinds) < MIN_KINDS:
            only = "、".join(KIND_TEXT.get(k, k) for k in kinds) or "没有实测"
            out.append("候选「%s」（%s）只有%s一类来源" % (cand.get("title", ""), cand.get("candidate_id", ""), only))
    return tuple(out)


def _sql_related(cand: Mapping[str, Any], rows: Sequence[Any]) -> bool:
    """根因与语句有关:主对象是某条 SQL,或证据里有语句类实测。"""
    head = str(cand.get("primary_object") or "").strip().upper()
    return head.startswith("SQL") or any(getattr(r, "category", "") == "sql" for r in rows)


def second_slots(candidates: Sequence[Mapping[str, Any]], by_id: Mapping[str, Any]) -> Tuple[str, ...]:
    """只有库内 SQL 一类来源的根因:库外哪几个槽的数据能补上第二类独立来源。变化槽(参数修改历史、任务、
    操作日志)一律要;根因与语句有关时再要范围槽(平台 TopSql、慢 SQL)。只有管控接口一类的,缺的是库内来源,
    库外补调补不出来,不在这里(由库内 record 命令补)。"""
    out: List[str] = []
    for cand in candidates:
        rows = [by_id[e] for e in cand.get("evidence_ids") or () if e in by_id]
        if factlog.kinds_of(rows) != (SOURCE_SQL,):
            continue
        out.append(SLOT_CHANGE)
        if _sql_related(cand, rows):
            out.append(SLOT_SCOPE)
    return tuple(s for s in (SLOT_CHANGE, SLOT_SCOPE) if s in out)


def with_candidates(board: SlotBoard, candidates: Sequence[Mapping[str, Any]]) -> SlotBoard:
    """有带实测编号的候选原因时,因果证据槽算有实测(候选就是按实测建立的因果链)。"""
    for cand in candidates:
        if cand.get("evidence_ids"):
            board = board.mark(SLOT_CAUSE, MEASURED, "候选「%s」" % cand.get("title", ""))
    return board


def assess(ledger: Any, board: SlotBoard, *, candidates: Sequence[Mapping[str, Any]] = (), rounds_used: int = 0,
           remaining_s: float = 0.0, need_health: bool = False) -> Report:
    """需要填满的槽:对象、时间、现象一律要;有候选原因(怀疑有问题)时再要范围、变化与因果证据。
    排除槽由提交时的混淆对逐一表态来填(证据门检查),这里不要求。need_health:日检,台账里要有体检实测。"""
    from . import health_round
    window = (ledger.inspect.get("window") or {}) if ledger.inspect else {}
    board = with_candidates(board, candidates)
    need = CORE_SLOTS + (PROBLEM_SLOTS if candidates else ())
    missing = tuple(s for s in need if s in board.missing())
    api_ids = tuple(it.id for it in ledger.items if factlog.source_kind(it) == SOURCE_API and it.confirmed)
    by_id = ledger.by_id()
    return Report(board=board, missing=missing,
                  outside=outside_window(ledger.items, window.get("begin", ""), window.get("end", "")),
                  single_source=single_source(candidates, by_id), api_ids=api_ids,
                  second_slots=second_slots(candidates, by_id),
                  rounds_used=rounds_used, wrap_up=rounds_used >= MAX_CHECK_ROUNDS or remaining_s <= 0,
                  has_candidates=bool(candidates), health_missing=need_health and not health_round.covered(ledger))


def record_commands(missing: Sequence[str], *, script_path: str, ledger_path: str, handle: str,
                    begin: str = "") -> List[str]:
    py = "python3 %s record --ledger %s --session %s" % (
        shlex.quote(script_path), shlex.quote(ledger_path), shlex.quote(handle))
    out = []
    for slot in missing:
        for skill in SLOT_SKILLS.get(slot, ()):
            why = shlex.quote("补%s槽" % SLOT_LABELS[slot])
            out.append("`%s --why %s -- %s`" % (py, why, skill))
        if slot == SLOT_SCOPE and begin:
            out.append("`%s --why %s -- gaussdb-topsql --from %s`" % (py, shlex.quote("补范围槽"),
                                                                    shlex.quote(begin)))
    return list(dict.fromkeys(out))


HEALTH_MISSING_LINE = ("- 日检还没有健康检查的实测（程序这次也没补成）：「健康」的结论要有体检读数为证，"
                       "补不上就不能交 healthy，按「查不全」提交并在「查不了的部分」写明")
HEALTH_DONE_LINE = "- 程序已补跑整体体检（库内）：%s"


def render(report: Report, commands: Sequence[str], supplemented: Sequence[str] = (), *,
           last_round: bool = False, health_done: str = "") -> str:
    """last_round:本次 check 用掉了最后一轮(轮次已满但还没过截止线),本轮的补采命令照给,补完直接提交。"""
    verdict = "充分" if report.sufficient else "不足"
    lines = ["## 充分性检查（第 %d/%d 轮）" % (min(report.rounds_used, MAX_CHECK_ROUNDS), MAX_CHECK_ROUNDS),
             "- 结论：%s" % verdict, "- 信息槽：%s" % label_line(report.board)]
    if report.missing:
        lines.append("- 缺的槽：%s" % "、".join(SLOT_LABELS[s] for s in report.missing))
    lines += ["- 程序已补采（库外）：%s" % s for s in supplemented]
    lines += [HEALTH_DONE_LINE % health_done] if health_done else []
    lines += [HEALTH_MISSING_LINE] if report.health_missing else []
    if report.outside:
        lines.append("- 时间不在窗口内的库外实测（不能当本次证据用）：%s" % "、".join(report.outside))
    for text in report.single_source:
        lines.append("- %s：写成确证需要再有一类独立来源%s；凑不齐只能写「疑似」" % (
            text, "（台账里的管控接口实测：%s）" % "、".join(report.api_ids[:8]) if report.api_ids else ""))
    lines += ["", "### 下一步"]
    if report.sufficient:
        lines.append("- 证据已够，照抄执行下面的提交块提交判断（已按台账预填好）。")
    elif report.wrap_up and not last_round:
        lines.append(WRAP_UP_LINE)
    else:
        lines.append(LAST_ROUND_LINE if last_round else "- 只针对缺口补采，补完再跑一次 check：")
        lines += ["  " + c for c in commands] or ["  （缺口没有对应的库内补采命令，按现有证据提交）"]
    return "\n".join(lines) + "\n"
