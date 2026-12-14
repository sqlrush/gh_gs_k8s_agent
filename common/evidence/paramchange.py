"""台账里的参数变更记录(v1.7.0):从实测条目里认出「哪个参数、旧值、新值、什么时候改的」,并把取值换算成同一口径。

两类来源(都是本次实测,不是触发方的说法):
  · 库内快照间参数差异:record gaussdb-changes --begin-snap/--end-snap 记下的「GUC 参数变化（快照区间）」条目。
    对象是参数名,value 是新值,摘要里带旧值、单位;新版记录还带两次快照的时刻(变更发生在这一段里),
    旧台账没有时刻,时刻留空(不猜);
  · 平台参数修改历史:管控接口 api.gaussdb.config.change_history 的事实条目,每行有参数名、旧值、新值、修改时刻;
    修改状态是失败的行不算变更。
取值换算:带单位的(64MB、65536 kB、30s)换成字节 / 毫秒,与 grounding 的数字口径(「空间」「时间」)一致;
不带单位的数字按记录里的单位换算;开关、枚举按文本比较。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Mapping, Optional, Set, Tuple

from ..skillrecord.changes import CAT_GUC, SKILL as CHANGES_SKILL
from .ledger import EvidenceItem

PLATFORM_HISTORY_API = "api.gaussdb.config.change_history"
PLATFORM_SOURCE = "api:" + PLATFORM_HISTORY_API
SNAPSHOT_KIND, PLATFORM_KIND = "库内快照间参数差异", "平台参数修改历史"
ABSENT = "<absent>"
_SIZE = {"b": 1, "kb": 1024, "8kb": 8192, "mb": 1024 ** 2, "gb": 1024 ** 3, "tb": 1024 ** 4,
         "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4, "字节": 1}
_TIME = {"ms": 1, "毫秒": 1, "s": 1000, "秒": 1000, "min": 60000, "分钟": 60000, "h": 3600000, "小时": 3600000,
         "d": 86400000, "天": 86400000}
_UNIT = r"8kB|[KMGT]iB|[kKMGT]B|B|ms|min|s|h|d|毫秒|秒|分钟|小时|天|字节"
_VALUE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(" + _UNIT + r")?\s*$", re.I)
_OLD = re.compile(r"旧值\s*=\s*([^，,）)]+)")
_UNIT_IN = re.compile(r"单位\s*=\s*([^，,）)]+)")
_TS = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?"
_SPAN = re.compile(r"(" + _TS + r")\s*[–—~～-]\s*(" + _TS + r")")
_FAILED = re.compile(r"fail|error|失败|未生效|回滚", re.I)


@dataclass(frozen=True)
class ParamChange:
    evidence_id: str
    param: str
    old: str
    new: str
    unit: str = ""
    begin: Optional[datetime] = None      # 变更时刻;快照差异是区间起点(前一次快照)
    end: Optional[datetime] = None        # 区间终点(后一次快照);平台记录与 begin 相同
    kind: str = SNAPSHOT_KIND

    @property
    def timed(self) -> bool:
        return self.begin is not None and self.end is not None

    @property
    def complete(self) -> bool:
        return bool(self.param and self.old and self.new and self.old != ABSENT and self.new != ABSENT)

    @property
    def old_text(self) -> str:
        return _with_unit(self.old, self.unit)

    @property
    def new_text(self) -> str:
        return _with_unit(self.new, self.unit)

    def describe(self) -> str:
        """「work_mem 65536 kB → 4096 kB（改在 … 之间，库内快照间参数差异）」。"""
        return "%s %s → %s（%s，%s）" % (self.param, self.old_text, self.new_text, moment_text(self), self.kind)


def _with_unit(text: str, unit: str) -> str:
    match = _VALUE.match(text or "")
    return "%s %s" % (text, unit) if match and not match[2] and unit else text


def moment_text(change: ParamChange) -> str:
    if not change.timed:
        return "没有变更时刻"
    if change.begin == change.end:
        return "改于 %s" % change.begin.strftime("%Y-%m-%d %H:%M:%S")
    return "改在 %s – %s 之间" % (change.begin.strftime("%Y-%m-%d %H:%M:%S"), change.end.strftime("%Y-%m-%d %H:%M:%S"))


def parse_time(text) -> Optional[datetime]:
    """「YYYY-MM-DD HH:MM[:SS]」→ 时刻;别的写法返回 None(不猜)。"""
    raw = str(text or "").strip()
    for fmt, width in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return datetime.strptime(raw[:width], fmt)
        except ValueError:
            continue
    return None


def _snapshot_change(item: EvidenceItem) -> Optional[ParamChange]:
    if item.category != CAT_GUC or not item.source.startswith("record:" + CHANGES_SKILL) or not item.objects:
        return None
    old, unit, span = _OLD.search(item.summary), _UNIT_IN.search(item.summary), _SPAN.search(item.summary)
    begin, end = (parse_time(span[1]), parse_time(span[2])) if span else (None, None)
    return ParamChange(item.id, str(item.objects[0]).strip(), old[1].strip() if old else "",
                       str(item.value or "").strip(), unit[1].strip() if unit else "", begin, end, SNAPSHOT_KIND)


def _platform_changes(item: EvidenceItem) -> List[ParamChange]:
    if item.source != PLATFORM_SOURCE or not isinstance(item.value, Mapping):
        return []
    out = []
    for row in item.value.get("rows") or ():
        if not isinstance(row, Mapping) or _FAILED.search(str(row.get("update_result") or "")):
            continue
        at = parse_time(row.get("updated_at"))
        name, old, new = (str(row.get(k) or "").strip() for k in ("parameter_name", "old_value", "new_value"))
        out.append(ParamChange(item.id, name, old, new, "", at, at, PLATFORM_KIND))
    return [c for c in out if c.param]


def changes_of(item: EvidenceItem) -> Tuple[ParamChange, ...]:
    """一条台账条目里的参数变更(不是变更记录时为空)。只认本次实测、已证实的条目。"""
    if item.kind != "measured" or not item.confirmed:
        return ()
    one = _snapshot_change(item)
    return (one,) if one else tuple(_platform_changes(item))


def param_changes(items: Iterable[EvidenceItem]) -> Tuple[ParamChange, ...]:
    return tuple(change for item in items for change in changes_of(item))


def is_change_record(item: EvidenceItem) -> bool:
    return bool(changes_of(item))


def value_of(text, unit: str = "") -> Optional[Tuple[str, object]]:
    """取值 → (口径, 数值):「空间」字节、「时间」毫秒、「数」无单位数字、「文本」开关与枚举。认不出返回 None。"""
    raw = str(text or "").strip().strip("'\"`")
    if not raw or raw == ABSENT:
        return None
    match = _VALUE.match(raw)
    if not match:
        return ("文本", raw.casefold())
    try:
        number = Decimal(match[1])
    except InvalidOperation:
        return None
    scale = (match[2] or unit or "").strip().casefold()
    if scale in _SIZE:
        return "空间", number * _SIZE[scale]
    if scale in _TIME:
        return "时间", number * _TIME[scale]
    return "数", number


def same_value(text, change: ParamChange, which: str = "old") -> bool:
    """text 写的值与变更记录里的旧值(或新值)是否同一个(单位换算后)。"""
    recorded = value_of(change.old if which == "old" else change.new, change.unit)
    written = value_of(text, change.unit)
    return recorded is not None and written is not None and recorded == written


def amounts(item: EvidenceItem) -> Set[Tuple[str, Decimal]]:
    """变更记录里旧值、新值换算后的量(供数字核对):65536 kB 与正文里的 64MB 是同一个数。"""
    out: Set[Tuple[str, Decimal]] = set()
    for change in changes_of(item):
        for text in (change.old, change.new):
            value = value_of(text, change.unit)
            if value and value[0] in ("空间", "时间"):
                out.add(value)
    return out


_TAIL = re.compile(r"[`'\"]?(-?\d+(?:\.\d+)?\s*(?:" + _UNIT + r")?)[`'\"]?\s*$", re.I)


def value_tail(text: str, rows: Iterable[EvidenceItem]) -> bool:
    """子句以参数取值结尾(「设置 work_mem = 64MB」「回退到变更前的 64MB」):子句里点名了参数,结尾的取值等于
    所引变更记录里这个参数的旧值或新值。供写作投影认「动作 + 对象」时用 —— 取值本身就是变更记录里的读数。"""
    tail = _TAIL.search(text or "")
    if not tail:
        return False
    for change in param_changes(rows):
        named = re.search(r"(?<![a-z0-9_])" + re.escape(change.param) + r"(?![a-z0-9_])", text, re.I)
        if named and (same_value(tail[1], change) or same_value(tail[1], change, "new")):
            return True
    return False
