"""内存类结论的「排除内存泄漏」依据(写作素材用,混淆对「泄漏与缓存」的表态一类)。

**为什么要有。** 内存打满时,读者第一个要问的是「是不是内存泄漏」。巡检常见的情形是一条仍在执行的大查询(哈希连接、
排序)把动态内存占去大半:内存落在这个活跃会话的执行器上,语句结束就随之释放,是这条语句在用,不是泄漏。可结论交成
潜在根因时证据门不要求对「泄漏与缓存」表态,素材里也没有一处说这件事,正文就漏了「不是内存泄漏」和它的依据。
这里从台账里挑出能说明「内存是仍在执行的语句占着」的实测,写作素材单列一段,正文照写:

  · 结论涉及内存:所引实测或根因 / 健康问题的文字里说到内存;
  · 依据条目:首诊对仍在执行的长语句的内存与运行态计划(triage.running_mem / triage.running_plan),内存分析技能
    记的实测(record:gaussdb-memanalyze …)里说明「仍在执行 / 正在执行 / active 会话占着内存」「执行器内存、有查询
    正在用」,或直接给出「尖峰后已回落、不是泄漏」这类判断的;
  · 排序:哪个内存上下文占了多少排最前(是执行器内存还是缓存、是不是泄漏一眼可见),其次是仍在执行的语句占了多少、
    内存分析里活跃会话 / 算子的占用,运行态计划最后;同一类里所引的在前,最多 MAX_ITEMS 条;
  · 动态内存使用率(v1.7.8):首诊与内存分析 L1 各记一次时按记录先后排在最后(最多 MAX_USAGE 条,取最早与最晚),
    写作素材据此要求正文写「从 X 升到 Y」。内存分析的快照没有取数时刻,先后只能按记录顺序说。使用率本身说明不了
    内存是谁占着,只有使用率、没有上面那类实测时不出这一段。
只挑台账里的实测,不替模型下结论;没有这类实测(比如内存一直在涨、找不到占着它的活跃语句)就不出这一段。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Sequence

MAX_ITEMS = 5
MAX_USAGE = 2
SOURCES = ("triage.running_mem", "triage.running_plan")
MEMANALYZE = "record:gaussdb-memanalyze"
_MEMORY = re.compile(r"内存|memory|OOM|泄漏", re.I)
_HELD = re.compile(r"仍未结束|仍在执行|正在执行|正在用|执行器内存|运行态计划|state=active|\bactive\b", re.I)
_CONTEXT = re.compile(r"上下文|context", re.I)
_NOT_LEAK = re.compile(r"不是泄漏|而非泄漏|非泄漏|尖峰后已回落")
_USAGE = re.compile(r"动态内存使用率|dynamic_memory_pct")


def _measured(item: Any) -> bool:
    return getattr(item, "kind", "") == "measured" and bool(getattr(item, "confirmed", False))


def _source_ok(item: Any) -> bool:
    source = str(getattr(item, "source", "") or "")
    return source in SOURCES or source.startswith(MEMANALYZE)


def _conclusion_text(judgment: Any) -> str:
    parts: List[str] = []
    for rc in getattr(judgment, "root_causes", ()) or ():
        parts += [str(getattr(rc, k, "") or "") for k in ("title", "primary_object", "db_mechanism", "missing")]
    for hi in getattr(judgment, "health_issues", ()) or ():
        parts += [str(getattr(hi, k, "") or "") for k in ("title", "impact")]
    return " ".join(parts)


def concerns_memory(cited: Sequence[Any], judgment: Any) -> bool:
    """结论涉及内存:所引实测的摘要、或根因 / 健康问题的文字里说到内存。"""
    return bool(_MEMORY.search(_conclusion_text(judgment))) or any(
        _MEMORY.search(str(getattr(it, "summary", "") or "")) for it in cited)


def is_usage(item: Any) -> bool:
    """动态内存使用率的读数:首诊(triage.running_mem 的 dynamic_memory_pct)或内存分析 L1 的「动态内存使用率」。
    只看指标名:长语句那条的摘要里也会提到使用率(「动态内存使用率 93.3% 中有 45.7 个百分点由该会话造成」),它是依据本身。"""
    if not (_measured(item) and _source_ok(item)):
        return False
    return bool(_USAGE.search(str(getattr(item, "metric", "") or "")))


def _is_basis(item: Any) -> bool:
    text = str(getattr(item, "summary", "") or "")
    if not (_measured(item) and _source_ok(item)):
        return False
    held = bool(_HELD.search(text)) and bool(_MEMORY.search(text))
    plan = str(getattr(item, "source", "")) == "triage.running_plan"      # 那条语句此刻的执行计划(哈希 / 排序)
    return bool(_NOT_LEAK.search(text)) or held or plan


def _rank(item: Any) -> int:
    source, text = str(getattr(item, "source", "") or ""), str(getattr(item, "summary", "") or "")
    where = "%s %s" % (getattr(item, "category", ""), getattr(item, "metric", ""))
    if source.startswith(MEMANALYZE) and _CONTEXT.search(where):
        return 0                                       # 哪个内存上下文占了多少
    if source == "triage.running_mem" and "仍未结束" in text:
        return 1                                       # 仍在执行的语句所在会话占了多少
    if source.startswith(MEMANALYZE):
        return 2                                       # 内存分析里活跃会话 / 算子的占用、尖峰回落的判断
    return 3 if source == "triage.running_mem" else 4  # 动态内存使用率;运行态计划最后


def basis(items: Iterable[Any], cited_ids: Sequence[str], judgment: Any) -> List[Any]:
    """「排除内存泄漏」的依据条目(所引的在前,最多 MAX_ITEMS 条);结论不涉及内存或没有这类实测为空。"""
    rows = list(items)
    cited = set(cited_ids)
    if not concerns_memory([it for it in rows if it.id in cited], judgment):
        return []
    usage = [it for it in rows if is_usage(it)]
    found = [it for it in rows if _is_basis(it) and not is_usage(it)]
    if not found:
        return []
    found.sort(key=lambda it: (_rank(it), it.id not in cited))
    ends = usage if len(usage) <= MAX_USAGE else [usage[0], usage[-1]]      # 台账顺序即记录先后
    return found[:MAX_ITEMS] + ends


__all__ = ["MAX_ITEMS", "MAX_USAGE", "basis", "concerns_memory", "is_usage"]
