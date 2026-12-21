"""参数变更作根因(v1.7.0):「一次有记录的参数变更 → 受害语句 / 对象」的跨对象因果。

根因只能点名一个对象。参数变更引起的问题,primary_object 写受害对象(语句号 / 表),参数变更记录(对象是参数名)
放进根因的证据里。变更记录与受害对象不是同一对象,原来的「条件引用了另一个对象的记录」会拒它;这里开一个窄口子,
比单对象更严 —— 下面几类证据要同时具备,缺哪类就照旧拒,并点名缺什么:

  1. 变更记录:根因引用了参数变更记录(库内快照间参数差异或平台参数修改历史,见 paramchange.py),有旧值、新值、
     变更时刻;标题或机制里点名了这个参数;
  2. 机理:这个参数登记了作用机理(MECHANISMS),受害对象的实测里有这一机理的读数(如 work_mem → 临时文件溢出);
  3. 时间对得上:变更时刻认两种来源 —— 库内快照差异给的是区间(变更发生在两次快照之间),平台参数修改历史给精确时刻。
     根因引用的实测里,受害对象要有变更之后变慢或出现该机理的读数(读数时段在区间终点 / 修改时刻之后),
     也要有变更之前同一机理的读数(受害对象或实例级,读数时段在区间起点 / 修改时刻之前结束);两边都读得出
     这一机理的量时,变更后要大于变更前。
     统计 / 跟踪 / 采集类参数(v1.7.3 rc9,按参数名里的类别词认,不点具体参数)另要受害对象同一项单次执行读数
     (平均耗时这类)在变更前、变更后各一段,且变更后更高(_rise_gaps):采集开销摊在每次执行上,总量说明不了。
成立时,变更记录和变更前的读数可以不属于根因对象。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import FrozenSet, Iterable, List, Optional, Sequence, Tuple

from . import paramchange, per_run
from .ledger import EvidenceItem, EvidenceLedger
from .paramchange import ParamChange

_SPILL = r"临时文件|临时溢出|溢出|落盘|下盘|外排|spill|temp_(?:bytes|files|blks)|external\s+(?:sort|merge)|disk:"
_LOCK = r"锁等待|等锁|锁超时|死锁|lock\s*wait|lock\s*timeout|deadlock"
_TIMEOUT = r"超时|取消|cancel|timeout"
_CONNECTION = r"连接数|连接(?:耗尽|打满|被拒|拒绝|失败|上限)|too many|connection"
_VACUUM = r"死元组|膨胀|dead_tup|bloat|vacuum|清理"
_CACHE = r"命中率|物理读|blks_read|hit\s*ratio|缓存"
_PLAN = r"执行计划|计划|plan|全表扫描|顺序扫描|seq\s*scan|index\s*scan|索引扫描|nest\s*loop|hash\s*join"
_COMMIT = r"提交|commit|wal|xlog|日志同步|刷盘"
_CHECKPOINT = r"checkpoint|检查点|刷脏|脏页|bgwriter"
# 统计 / 跟踪 / 采集类参数(v1.7.3 rc9):按参数名里以下划线分开的类别词认(track、stat(s)、statistics、instr、trace、
# collect…、sampl…、monitor…、audit…、timing、timer),不点具体参数;default_statistics_target 是规划器的统计目标,归执行计划。
# 采集范围扩大后,每条语句(含函数体内语句)都多一份采集,开销摊在每次执行上:实测写法认单次执行类指标
_COLLECT_PARAMS = (r"(?!default_statistics_target$)(?:\w+_)?(?:track|stats?|statistics|instr|trace|tracing|collect\w*|"
                   r"sampl\w*|monitor\w*|audit\w*|timing|timer)(?:_\w+)?")
_PER_RUN_COST = r"平均耗时|平均\s*(?:CPU|执行)|单次|每次|(?<![a-z])(?:avg|mean)_|per_(?:call|exec)"
COLLECT = (_COLLECT_PARAMS, _PER_RUN_COST, "每条语句（含函数体内语句）多出统计 / 跟踪采集开销、单次执行变慢")
# (参数名正则, 作用机理在实测里的写法, 写给人看的机理)
MECHANISMS: Tuple[Tuple[str, str, str], ...] = (
    (r"work_mem|maintenance_work_mem|temp_buffers", _SPILL, "排序 / 哈希放不下、写临时文件"),
    (r"(?:update_|ddl_)?lockwait_timeout|deadlock_timeout", _LOCK, "锁等待 / 锁超时"),
    (r"statement_timeout|idle_in_transaction_session_timeout|session_timeout", _TIMEOUT, "语句 / 会话超时被取消"),
    (r"max_connections|thread_pool_attr", _CONNECTION, "连接数上限"),
    (r"autovacuum\w*", _VACUUM, "清理跟不上、死元组堆积"),
    (r"shared_buffers|effective_cache_size", _CACHE, "缓存命中下降、物理读增多"),
    COLLECT,
    (r"random_page_cost|seq_page_cost|cpu_\w+_cost|enable_\w+|default_statistics_target|\w+_collapse_limit|"
     r"query_dop|plan_cache_mode|cursor_tuple_fraction|geqo\w*", _PLAN, "执行计划改变"),
    (r"synchronous_commit|commit_delay|wal_buffers|wal_writer_delay|synchronous_standby_names", _COMMIT, "提交 / 日志同步变慢"),
    (r"checkpoint_\w+|bgwriter_\w+", _CHECKPOINT, "检查点 / 刷脏"),
)
_INSTANCE = frozenset({"", "实例"})
_TS = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?"
_SPAN = re.compile(r"(" + _TS + r")\s*[–—~～-]\s*(" + _TS + r")")
_AMOUNT = re.compile(r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(8kB|[KMGT]iB|[kKMGT]B|B|ms|min|s|h|毫秒|秒|分钟|小时|字节)(?![A-Za-z])")
# 受害对象「变慢 / 变差」的读数:耗时类指标(调用次数、行数这类量本身说明不了劣化)
_DEGRADED = r"耗时|avg_|_ms\b|_sec\b|elapse|latency|延迟|响应时间|执行时间|db_time"


@dataclass(frozen=True)
class Link:
    """一个根因的参数变更因果核对结果。changes 为空表示根因没引用参数变更记录(不走这条路)。"""
    changes: Tuple[ParamChange, ...] = ()
    missing: Tuple[str, ...] = ()
    allowed: FrozenSet[str] = frozenset()     # 成立时可以不属于根因对象的条目:变更记录、变更前后的实例级同机理读数
    mechanism: str = ""
    change: Optional[ParamChange] = None      # 核对所依据的那一条变更

    @property
    def cited(self) -> bool:
        return bool(self.changes)

    @property
    def ok(self) -> bool:
        return bool(self.changes) and not self.missing

    def reason(self) -> str:
        return "参数变更作根因的证据不全：" + "；".join(self.missing)


def mechanism_of(param: str) -> Optional[Tuple[str, str]]:
    """参数 → (实测里的机理写法, 人话);没登记的参数返回 None。"""
    name = str(param or "").strip().casefold()
    return next(((seen, label) for names, seen, label in MECHANISMS if re.fullmatch(names, name)), None)


def _floor(moment: Optional[datetime]) -> Optional[datetime]:
    return moment.replace(second=0, microsecond=0) if moment else None


def window(item: EvidenceItem) -> Tuple[Optional[datetime], Optional[datetime]]:
    """读数时段(到分钟):摘要里第一个「起 – 止」;没有就用 ts 当一个时刻。都没有返回 (None, None)。"""
    span = _SPAN.search(item.summary or "")
    if span:
        return _floor(paramchange.parse_time(span[1])), _floor(paramchange.parse_time(span[2]))
    point = _floor(paramchange.parse_time(item.ts))
    return point, point


def _after(item: EvidenceItem, change: ParamChange) -> bool:
    """读数时段在变更之后:快照差异看区间终点(变更发生在两个快照之间,终点之后才一定已经改了),平台记录看修改时刻。"""
    begin, end = window(item)
    return bool(begin and end) and begin >= _floor(change.end) and end > _floor(change.end)


def _before(item: EvidenceItem, change: ParamChange) -> bool:
    _, end = window(item)
    return bool(end) and end <= _floor(change.begin)


# (v1.7.3 rc10)读数时段跨在变更区间上(快照间隔长时常见):前一句进素材「还差」,括注只给提交者
# (public_gaps 按 record gaussdb / --flag 去掉);gaussdb-changes 会尽量自动收窄到相邻快照
STRADDLE = ("%s 的读数时段和参数变更区间（%s 至 %s）重叠，分不出在变更前还是变更后（%s；重新 record gaussdb-changes "
            "--begin-snap / --end-snap 缩到紧邻变更的两次快照，或把读数时段切到区间两侧：一段在变更开始前结束、一段在变更结束后开始）")


def _straddles(item: EvidenceItem, change: ParamChange) -> bool:
    """读数时段与变更区间相交:既不在变更之前、也不在变更之后。"""
    begin, end = window(item)
    return bool(begin and end and change.begin and change.end) and begin < _floor(change.end) and end > _floor(change.begin)


def _clock(moment: Optional[datetime]) -> str:
    return moment.strftime("%Y-%m-%d %H:%M") if moment else ""


def _text(item: EvidenceItem) -> str:
    return " ".join((item.category, item.metric, item.summary, str(item.value if item.value is not None else "")))


def amount(item: EvidenceItem, pattern: str) -> Optional[Tuple[str, Decimal]]:
    """机理读数的量:指标名就是机理时取 value,否则取摘要里机理字样后面紧跟的第一个带单位的数。"""
    candidates = [str(item.value)] if re.search(pattern, item.metric or "", re.I) else []
    for match in re.finditer(pattern, item.summary or "", re.I):
        candidates.append((item.summary or "")[match.end():match.end() + 24])
    for text in candidates:
        found = _AMOUNT.search(text)
        value = paramchange.value_of(found[1].replace(",", "") + found[2]) if found else None
        if value and value[0] in ("空间", "时间"):
            return value
    return None


def _instance_level(item: EvidenceItem) -> bool:
    return set(str(o).strip() for o in item.objects) <= _INSTANCE


def _names_param(root, param: str) -> bool:
    text = " ".join((root.title, root.db_mechanism, root.mechanism, root.app_view, root.impact, *root.evidence_points))
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(param) + r"(?![a-z0-9_])", text, re.I))


def _change_gaps(root, change: ParamChange) -> List[str]:
    gaps = []
    if not change.complete:
        gaps.append("变更记录 %s 缺旧值或新值" % change.evidence_id)
    if not change.timed:
        gaps.append("变更记录 %s 没有变更时刻（库内快照差异要带快照号与两次快照的时刻：重新 record gaussdb-changes "
                    "--begin-snap <前一次快照> --end-snap <后一次快照>；或引用平台参数修改历史）" % change.evidence_id)
    if not _names_param(root, change.param):
        gaps.append("根因引用了参数 %s 的变更记录 %s，标题和机制里却没写这个参数" % (change.param, change.evidence_id))
    if str(root.primary_object or "").strip().casefold() == change.param.casefold():
        gaps.append("primary_object 写受害对象（语句号 / 表），参数名写进标题与机制，变更记录编号放进 evidence_ids")
    if mechanism_of(change.param) is None:     # 前一句可进素材「还差」,后一句只给提交者(public_gaps 去掉,v1.7.3 rc9)
        gaps.append("参数 %s 的这次变更怎样影响到 %s，还没有能核对的读数" % (change.param, root.primary_object or "受害对象"))
        gaps.append("参数 %s 没有登记可核对的作用机理，不能当跨对象根因" % change.param)
    return gaps


def _timing_gaps(change: ParamChange, victims: Sequence[EvidenceItem], others: Sequence[EvidenceItem],
                 pattern: str, label: str, primary: str) -> Tuple[List[str], List[str]]:
    """(缺口, 变更前读数编号)。victims 是受害对象的读数,others 是其余引用(含实例级)。"""
    after = [it for it in victims if _after(it, change) and re.search(pattern + "|" + _DEGRADED, _text(it), re.I)]
    seen = [it for it in victims if re.search(pattern, _text(it), re.I) and not _before(it, change)]
    before = [it for it in (*victims, *others) if _before(it, change) and re.search(pattern, _text(it), re.I)
              and (it in victims or _instance_level(it))]
    straddle = sorted({it.id for it in victims if re.search(pattern, _text(it), re.I) and _straddles(it, change)},
                      key=lambda eid: (len(eid), eid))         # 编号按 E2、E10 的顺序,输出稳定
    gaps = []
    if straddle and not (after and before):     # 先后定不了是因为读数时段跨在变更区间上:单独写出,不再报缺前缺后(rc10)
        gaps.append(STRADDLE % (primary or "受害对象", _clock(change.begin), _clock(change.end), "、".join(straddle)))
    if not after and not straddle:
        gaps.append("缺 %s 在变更之后变慢或出现该机理的实测（读数时段要在变更时刻之后；快照差异是在后一次快照之后）"
                    % (primary or "受害对象"))
    if not seen:
        gaps.append("缺机理证据：%s 的实测里没有「%s」的读数" % (primary or "受害对象", label))
    if not before and not straddle:
        gaps.append("缺变更之前同一机理的实测（%s 或实例级、在变更开始之前的读数，放进 time_match_ids）" % (primary or "受害对象"))
    gaps.extend(_degraded_gap(after or seen, before, pattern))
    return gaps, [it.id for it in before]


def _rise_gaps(change: ParamChange, victims: Sequence[EvidenceItem], primary: str) -> List[str]:
    """采集类参数:受害对象同一项单次执行读数(同一指标、同一对象),变更前一段、变更后一段,变更后更高;没有这样一对就是缺口。"""
    runs = [it for it in victims if per_run.is_per_run(it) and per_run.number(it) is not None]
    for late in (it for it in runs if _after(it, change)):
        for early in (it for it in runs if _before(it, change)):
            if (early.metric, tuple(early.objects)) == (late.metric, tuple(late.objects)) \
                    and per_run.number(late) > per_run.number(early):
                return []
    return ["缺 %s 在变更前后同一项单次执行读数的对比（变更前那段在变更开始前结束、变更后那段在变更之后，且变更后更高）"
            % (primary or "受害对象")]


def _degraded_gap(after: Sequence[EvidenceItem], before: Sequence[EvidenceItem], pattern: str) -> List[str]:
    later = [(it, amount(it, pattern)) for it in after]
    earlier = [(it, amount(it, pattern)) for it in before]
    pairs = [(a, b) for a in later for b in earlier if a[1] and b[1] and a[1][0] == b[1][0]]
    if pairs and not any(a[1][1] > b[1][1] for a, b in pairs):
        (a, _), (b, _) = pairs[0]
        return ["变更后的读数 %s 没有高于变更前的 %s，对不上「变更后劣化」" % (a.id, b.id)]
    return []


def link(root, ledger: EvidenceLedger) -> Link:
    """根因的参数变更因果核对。没引用参数变更记录时返回空的 Link(cited 为 False)。"""
    from .grounding import _associated, entries, root_ids

    rows = entries(root_ids(root), ledger)
    records = [it for it in rows if paramchange.is_change_record(it)]
    changes = tuple(c for it in records for c in paramchange.changes_of(it) if _names_param(root, c.param)
                    or len(paramchange.changes_of(it)) == 1)
    if not changes:
        return Link()
    others = [it for it in rows if it not in records]
    victims = [it for it in others if not _instance_level(it) and _associated(root, it, others)]
    best: Optional[Link] = None
    for change in changes:
        gaps = _change_gaps(root, change)
        found = mechanism_of(change.param)
        context: List[str] = []       # 实例级的同一机理读数(变更前后的对照),成立时不算「另一个对象」
        if found:
            context = [it.id for it in others if _instance_level(it) and re.search(found[0], _text(it), re.I)]
        if found and change.timed:
            timing, before = _timing_gaps(change, victims, others, found[0], found[1], root.primary_object)
            gaps.extend(timing)
            context.extend(before)
            if found == COLLECT[1:]:         # 采集类参数:单次执行读数在变更后上升,缺这一对不放行
                gaps.extend(_rise_gaps(change, victims, root.primary_object))
        candidate = Link(changes, tuple(dict.fromkeys(gaps)),
                         frozenset({it.id for it in records} | set(context)), found[1] if found else "", change)
        if candidate.ok:
            return candidate
        best = best or candidate
    return best or Link()


def linked_changes(roots: Iterable, ledger: EvidenceLedger) -> List[Tuple[object, Link]]:
    """已成立的参数变更因果:[(根因, Link)]。"""
    out = []
    for root in roots:
        found = link(root, ledger)
        if found.ok:
            out.append((root, found))
    return out
