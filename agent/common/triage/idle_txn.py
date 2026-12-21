"""首诊里有没有事务中空闲的会话(v1.7.2 rc9):有就把空闲事务超时、会话超时记进台账(pack._build_evidence)。

认两类来源,任何一处有就算:带 state 列的会话行(锁链根会话、此刻会话采样、长事务分项),以及连接构成里按状态
拆开的计数(breakdown 里事务中空闲的条数大于 0)。都没有时不记,免得没出现的现象占写作素材的预算。
「idle in transaction (aborted)」也算事务中空闲。

**按语句归并里主次分明的那一类(v1.7.3)。** 体检的「Idle-in-Transaction by Statement」把全部事务中空闲的会话按语句
归并;同一次取数里某一类会话数占大头(LEAD_SHARE 以上、至少 LEAD_MIN 个)、近 10 分钟还在新开、新开的也数它最多时,
它就是这些会话的来源:首诊候选(candidates.py)按它出根因候选,证据门(grounding)认它的「会话数 + 近 10 分钟新开」
两条一起作因果闭环,退回提示(proof_combo)给出照填就能确证的组合。带 --dims 记了逐行读数时用逐行读数
(对象是那一类语句);只记了概况时从概况原文里认(概况的写法见 gaussdb-health iitgroup.py,单测核对两边一致)。
只读台账条目,纯函数。
"""
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

IDLE_STATE = "idle in transaction"

GROUP_DIM = "Idle-in-Transaction by Statement"     # gaussdb-health 的维度名(model.DIM_IIT_SQL)
COUNT_METRIC, RECENT_METRIC, IDLE_METRIC = "会话数", "近10分钟新开", "最长空闲(s)"
HEAD_METRIC, ROLLUP_METRIC = "概况", "说明"       # skillrecord/base.py:维度概况、表尾合计行
LEAD_SHARE = 0.6        # 这一类的会话数占同一次归并到的会话数的这么多以上
LEAD_MIN = 10           # 且至少这么多个(这一维只在长事务明细列不全时才有,即事务中空闲的会话多于明细条数)
LEAD_TITLE = "事务中空闲的会话大多停在同一类语句之后，这一类近 10 分钟还在新开"
LEAD_BASIS = "按语句归并的事务中空闲会话里，这一类占大头，近 10 分钟新开的也是它最多。"
# 处置(首诊候选 candidates.py):止血是应用侧确认业务结果后提交或回滚;根治是收紧执行这一类语句的代码路径的事务边界
SETTLE_TEXT = "请应用负责人核对停在这一类语句之后的事务中空闲会话对应的业务请求，确认业务结果后由应用侧提交或回滚这些事务。"
SETTLE_VERIFY = "隔几分钟再看一次按语句归并的事务中空闲会话，核对这一类的会话数回落、近 10 分钟不再新开。"
SETTLE_RISK = "回滚会撤销未提交的修改，须由业务负责人确认事务结果。"
BOUNDARY_TEXT = ("请应用负责人核对执行这一类语句的代码路径的事务边界：业务完成时提交、异常退出时回滚，"
                 "连接归还连接池前确认事务已经结束。")
BOUNDARY_VERIFY = "在测试环境覆盖正常和异常退出，确认请求结束时事务也已结束，再复查按语句归并的事务中空闲会话。"
BOUNDARY_RISK = "调整事务边界须保持业务操作的原子性，经测试和发布审批后实施。"
_FETCHED = re.compile(r"事务中空闲会话(?:共 \d+ 个，取到 (\d+) 个|归并时取到 (\d+) 个|共 (\d+) 个)")
_HEAD_GROUPS = re.compile(r"按语句归并 \d+ 类：(.*)$", re.S)
# 概况里每类一句:「`语句` 这类会话有 N 个（…）」;早先的「语句 × N（…）」也认
_HEAD_GROUP = re.compile(r"^`?(?P<stmt>.+?)`?(?: 这类会话有 (?P<count>\d+) 个| × (?P<old>\d+))"
                         r"(?:（(?P<trend>[^（）]*)）)?")
_HEAD_RECENT = re.compile(r"近 10 分钟还新开 (\d+) 个")
_ROLLUP_COUNT = re.compile(r"^其余 \d+ 类语句合计：%s (\d+)" % COUNT_METRIC)


def idle_state(state: Any) -> bool:
    return str(state or "").strip().lower().startswith(IDLE_STATE)


def _count(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _counted(fact: Mapping[str, Any]) -> bool:
    pairs = fact.get("breakdown") or ()
    return any(isinstance(p, (list, tuple)) and len(p) >= 2 and idle_state(p[0]) and _count(p[1]) > 0 for p in pairs)


def seen(rows: Iterable[Mapping[str, Any]] = (), facts: Iterable[Mapping[str, Any]] = ()) -> bool:
    """rows:带 state 列的会话行;facts:已整理好的证据字段(连接构成带按状态的 breakdown)。"""
    return any(idle_state(r.get("state")) for r in rows) or any(_counted(f) for f in facts)


# ---------------------------------------------------------------- 按语句归并里主次分明的那一类

@dataclass(frozen=True)
class Lead:
    """同一次取数里占大头、还在新开的那一类。count / recent 是它的会话数与近 10 分钟新开两条读数;
    只记了概况时两者都是概况那一条(target 取自概况原文)。head 是同一次取数的概况(各类都在里面),可为 None。"""
    target: str
    sessions: int
    total: int
    recent_n: int
    count: Any
    recent: Any
    head: Any = None

    @property
    def ids(self) -> Tuple[str, ...]:
        return tuple(dict.fromkeys((self.count.id, self.recent.id)))

    @property
    def share_pct(self) -> float:
        return round(self.sessions * 100.0 / self.total, 1) if self.total else 0.0


def _int(value: Any) -> Optional[int]:
    text = str(value if value is not None else "").strip()
    return int(text) if re.fullmatch(r"\d+", text) else None


def _usable(item: Any) -> bool:
    """这一维的实测读数;表尾合计行记成说明(只作背景、不算已确认),合计个数照样要算进总数。"""
    rollup = getattr(item, "metric", "") == ROLLUP_METRIC
    return (getattr(item, "kind", "measured") == "measured" and (rollup or getattr(item, "confirmed", True))
            and bool(getattr(item, "id", "")) and getattr(item, "category", "") == GROUP_DIM)


def _dominant(sessions: int, total: int, recent_n: int, others_recent: Sequence[int]) -> bool:
    return (sessions >= LEAD_MIN and total > 0 and sessions >= LEAD_SHARE * total and recent_n >= 1
            and all(recent_n >= n for n in others_recent))


def fetched_of(head: Any) -> Optional[int]:
    """概况里归并时取到的会话数(「共 N 个」「共 M 个，取到 N 个」「归并时取到 N 个」);认不出为 None。"""
    found = _FETCHED.search(str(getattr(head, "value", "") or getattr(head, "summary", "") or ""))
    return next((int(g) for g in found.groups() if g), None) if found else None


def head_groups(head: Any) -> List[Tuple[str, int, int]]:
    """概况里列出的各类 (语句, 会话数, 近 10 分钟新开);没有新开或没写开始时刻的记 0。认不出为空列表。"""
    found = _HEAD_GROUPS.search(str(getattr(head, "value", "") or ""))
    out: List[Tuple[str, int, int]] = []
    for part in (found.group(1).split("；") if found else ()):
        m = _HEAD_GROUP.match(part.strip())
        if not m:
            continue
        recent = _HEAD_RECENT.search(m.group("trend") or "")
        count = m.group("count") or m.group("old")
        out.append((m.group("stmt").strip(), int(count), int(recent.group(1)) if recent else 0))
    return out


def _from_head(head: Any) -> Optional[Lead]:
    groups, fetched = head_groups(head), fetched_of(head)
    if not groups or not fetched:
        return None
    stmt, sessions, recent_n = groups[0]
    if not _dominant(sessions, fetched, recent_n, [n for _s, _c, n in groups[1:]]):
        return None
    return Lead(stmt, sessions, fetched, recent_n, head, head, head)


def _from_rows(rows: Sequence[Any], head: Any) -> Optional[Lead]:
    counts = [(it, _int(it.value)) for it in rows if it.metric == COUNT_METRIC and it.objects]
    if not counts or any(n is None for _it, n in counts):
        return None
    rollups = [it for it in rows if it.metric == ROLLUP_METRIC]
    rolled = [_ROLLUP_COUNT.match(str(it.value or "")) for it in rollups]
    if not all(rolled):
        return None
    recents = {str(it.objects[0]): _int(it.value) for it in rows if it.metric == RECENT_METRIC and it.objects}
    total = max(sum(n for _it, n in counts) + sum(int(m.group(1)) for m in rolled), fetched_of(head) or 0)
    top, sessions = max(counts, key=lambda pair: pair[1])
    target = str(top.objects[0])
    recent = next((it for it in rows if it.metric == RECENT_METRIC and it.objects and str(it.objects[0]) == target), None)
    recent_n = recents.get(target) or 0
    others = [n or 0 for name, n in recents.items() if name != target]
    if recent is None or not _dominant(sessions, total, recent_n, others):
        return None
    return Lead(target, sessions, total, recent_n, top, recent, head)


def _runs(items: Iterable[Any]) -> Dict[Tuple[str, str, str], List[Any]]:
    runs: Dict[Tuple[str, str, str], List[Any]] = {}
    for it in items:
        if _usable(it):
            runs.setdefault((str(it.source), str(it.category), str(it.ts)), []).append(it)
    return runs


def leads(items: Iterable[Any]) -> Tuple[Lead, ...]:
    """台账里各次取数的主次分明的那一类,较晚的取数在前。带逐行读数的用逐行读数,只有概况的从概况认。"""
    found: List[Lead] = []
    for rows in _runs(items).values():
        head = next((it for it in rows if it.metric == HEAD_METRIC), None)
        has_rows = any(it.metric == COUNT_METRIC for it in rows)
        lead = _from_rows(rows, head) if has_rows else (_from_head(head) if head is not None else None)
        if lead:
            found.append(lead)
    return tuple(reversed(found))


def lead_of(item: Any, items: Iterable[Any]) -> Optional[Lead]:
    """item 是某次取数里主次分明那一类的会话数读数(或只有概况时的概况)时返回它,否则 None。"""
    if not _usable(item):
        return None
    return next((lead for lead in leads(items) if lead.count.id == item.id), None)


def closes(item: Any, chain: Sequence[Any], items: Sequence[Any]) -> bool:
    """这条是某个主次分明那一类的会话数或近 10 分钟新开,两条都在 chain 里(只有概况时是同一条)。"""
    cited = {getattr(it, "id", "") for it in chain}
    return any(getattr(item, "id", "") in lead.ids and set(lead.ids) <= cited for lead in leads(items))
