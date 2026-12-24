"""写作素材 · 与根因同一对象或同一现象、讲清机制的关键读数(v1.7.3 rc5)。

根因只引确证用的那几条读数。讲机制的读数常常没被引用:计划节点估算与实际行数的偏差、通用计划遇上倾斜列的估算、
计划条件里调用的自定义函数,以及自治事务、定时作业、存储过程、复制槽这类现象的读数。素材里没有它们,正文就不写,
回答里缺了能说明「为什么会这样」的那几个数字。

这里从没被引用、已确认的实测里挑出三种,单列一节,编号交给调用方算作已引用(不进「正文禁提」):
  · 机制类读数(MECHANISM_METRICS),且与根因同一对象(根因主对象或根因所引读数的对象,表名不看模式名);对象只是
    「实例」的,与根因所引读数同一次取数(来源、类别、时刻相同)也算;
  · 现象读数(triage/phenomena 里有下一步的那几类),且根因的标题、机制或所引读数讲的也是这个现象;
  · 分布里的其余各类:与根因所引读数同一次取数(来源、维度、时刻相同)、同一指标、对象不同的行,且这一维是技能明细
    截断说明指到的全量分布(「全量分布见「<维>」」,问题列表本身按类归并的那一维)。比如按语句归并的事务中空闲会话,
    根因引了最多的那一类,另一类的会话数是对照(「另有 N 个停在 …」),原先被列进禁提。别的维度、白名单逐行取数里
    同一指标的其他对象(别的库、别的根会话)不算,照旧禁提。
只用于讲清机制;与所述根因不符的要正面说明为什么不是它。最多列 KEY_SHOWN 条,按台账顺序。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Sequence, Set, Tuple

from ..skillrecord.base import CUT_METRIC, HEADLINE_METRIC, NOTE_METRICS
from ..skillrecord.explain import MISESTIMATE_METRIC
from ..skillrecord.udfcond import CALLS_CAP_METRIC, CALLS_METRIC, VOLATILITY_METRIC
from ..triage import phenomena
from . import playbook, readings
from .grounding import root_ids
from .ledger import EvidenceItem, EvidenceLedger
from .skillrec import pointed_dims

KEY_SHOWN = 4
GENERIC_SKEW_METRIC = "generic_plan_skew"      # gaussdb-sqltune genericskew.KIND,record 记成计划风险提示的指标名
CONDITION_UDF_METRIC = "condition_udf"         # gaussdb-sqltune evidence.scan_plan 的发现
# gaussdb-vacuum xidspan.py 发现的指标名(经 findings_env.convert_vacuum 原样记账;技能脚本不在本包里,单测核对原文)
XID_SPAN_METRICS = ("最老 xmin 落后下一个事务号", "catalog_xmin 与当前事务号的差值", "xmin 与当前事务号的差值")
# (v1.7.3)计划条件里自定义函数的易变性、每次执行调用次数,事务号跨度:讲机制要引的读数,没引时原先进了禁提
MECHANISM_METRICS = frozenset({MISESTIMATE_METRIC, GENERIC_SKEW_METRIC, CONDITION_UDF_METRIC,
                               VOLATILITY_METRIC, CALLS_METRIC, CALLS_CAP_METRIC, *XID_SPAN_METRICS})
_GENERIC = frozenset({"实例", "instance"})
_SQL_PREFIX = re.compile(r"^(?:sql_id\s*[=:]\s*|sql\s+)", re.I)
HEAD = ("### 讲清机制的关键读数（与根因同一对象、同一现象，或与根因读数同一次取数的其余各类：讲「为什么会这样」和对照时"
        "引用这些原值；与所述根因不符的，正面说明为什么不是它）")
_NOT_ROWS = frozenset({CUT_METRIC, HEADLINE_METRIC, *NOTE_METRICS})


def _norm(name: str) -> str:
    """对象名的比较口径:小写、去掉 sql_id= 前缀、表名不看模式名。"""
    token = _SQL_PREFIX.sub("", str(name or "").strip().lower())
    return token.rsplit(".", 1)[-1] if "." in token and " " not in token else token


def _names(objects: Iterable[str]) -> Set[str]:
    return {n for n in (_norm(o) for o in objects) if n and n not in _GENERIC}


def root_objects(ledger: EvidenceLedger, judgment) -> Set[str]:
    """根因主对象与根因所引读数的对象(比较口径)。"""
    roots = judgment.confirmed_root_causes() if judgment is not None else ()
    names = _names(rc.primary_object for rc in roots)
    for it in root_items(ledger, judgment):
        names |= _names(it.objects)
    return names


def _usable(item: EvidenceItem, cited: Set[str]) -> bool:
    return item.id not in cited and item.kind == "measured" and item.confirmed


def root_items(ledger: EvidenceLedger, judgment) -> List[EvidenceItem]:
    by_id = ledger.by_id()
    roots = judgment.confirmed_root_causes() if judgment is not None else ()
    ids = dict.fromkeys(eid for rc in roots for eid in sorted(root_ids(rc)))
    return [by_id[eid] for eid in ids if eid in by_id]


def distributions(ledger: EvidenceLedger) -> Set[str]:
    """台账里技能明细截断说明指到的维度(全量分布)。"""
    return set(pointed_dims([{"metric": it.metric, "summary": it.summary} for it in ledger.items]))


def _index_key(item: EvidenceItem) -> Tuple[str, ...]:
    if not item.ts or not readings.is_wl(item) or item.metric != "行" or not item.confirmed:
        return ()
    parts = [s.partition("=") for s in str(item.value).split("，")]
    fields = {k: v for k, _, v in parts}
    if len(fields) != len(parts) or not ("index_usable" in fields or "indisusable" in fields):
        return ()
    schema = fields.get("schema_name") or fields.get("nspname")
    if not schema or fields.get("nspname", schema) != schema:
        return ()
    names = (schema, fields.get("table_name", ""), fields.get("index_name", ""))
    if not all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_$]{0,62}", n) for n in names):
        return ()
    return (item.source, item.ts, item.category, *names)


def index_peer(item: EvidenceItem, anchors: Sequence[EvidenceItem]) -> bool:
    """正常索引也能作为对照，只选同一条目、时刻、模式和表下的另一索引。"""
    key = _index_key(item)
    return bool(key and any(k and key[:-1] == k[:-1] and key[-1] != k[-1]
                            for k in map(_index_key, anchors)))


def _sibling(item: EvidenceItem, anchors: Sequence[EvidenceItem], dists: Set[str]) -> bool:
    """全量分布维度里,同一次取数(来源、维度、时刻相同)、同一指标、对象不同的另一行:其余各类。概况与说明不算行。"""
    if item.metric in _NOT_ROWS or not item.objects or not item.ts or item.category not in dists:
        return False
    return any(a.source == item.source and a.category == item.category and a.ts == item.ts and a.metric == item.metric
               and a.objects and a.objects[0] != item.objects[0] for a in anchors)


def _mechanism(item: EvidenceItem, objects: Set[str], anchors: Sequence[EvidenceItem]) -> bool:
    """机制类读数:与根因同一对象;对象只是「实例」的(节点级的事务号跨度这类),与根因所引读数同一次取数
    (来源、类别、时刻相同)也算。"""
    if item.metric not in MECHANISM_METRICS:
        return False
    names = _names(item.objects)
    if names:
        return bool(names & objects)
    return bool(item.ts) and any(a.source == item.source and a.category == item.category and a.ts == item.ts
                                 for a in anchors)


def key_items(ledger: EvidenceLedger, judgment, cited: Set[str]) -> List[EvidenceItem]:
    """没被引用的实测里,与根因同一对象的机制类读数、与根因同一现象的现象读数(按台账顺序)。"""
    objects = root_objects(ledger, judgment)
    anchors = root_items(ledger, judgment)
    dists = distributions(ledger)
    root_terms = set(phenomena.evidence_terms([EvidenceItem("root", "", playbook._root_text(ledger, judgment))]))
    if not objects and not root_terms and not anchors:
        return []
    stepped = {p.term for p in phenomena.PHENOMENA if p.next_step}
    out = []
    for it in ledger.items:
        if not _usable(it, cited):
            continue
        tracking = (it.source.split(" ")[0] in ("record:gaussdb-changes", "record:gaussdb-config")
                    and it.objects == ("instr_unique_sql_track_type",)
                    and re.search("函数|逐行|过滤", playbook._root_text(ledger, judgment)))
        if tracking:
            out.insert(0, it)
        elif (_mechanism(it, objects, anchors)
                or set(phenomena.evidence_terms([it])) & root_terms & stepped
                or index_peer(it, anchors) or _sibling(it, anchors, dists)):
            out.append(it)
    return out


def key_lines(ledger: EvidenceLedger, judgment, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 编号):单列前 KEY_SHOWN 条,编号交给调用方算作已引用。没有就都为空。"""
    items = key_items(ledger, judgment, cited)
    if not items:
        return [], set()
    shown = items[:KEY_SHOWN]
    return ["", HEAD, *("- [%s] %s" % (it.id, it.summary) for it in shown)], {it.id for it in shown}
