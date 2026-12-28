"""兜底正文里的「已查实」「还没查完」「下一步」(v1.7.7):到点兜底时按台账挑读数、按缺口给下一步。

已查实的先后(同一档按台账顺序):
  0. 推断起点(state.onset,单独一条在最前);
  1. 所定级问题项引用的实测(state.graded 的编号,v1.7.8);触发原文点名的对象(「库.表」这类)出现在摘要里的实测;
  2. 线索:白名单补查读数;首诊算出的增量最大的语句(窗口对基线,只取第一条);巡检在变化 / 时间 / 范围槽位上取到的读数
     (平台参数模板修改、任务、操作记录,库内与平台拐点,拐点后涨得最多的语句与执行历史);平台存储使用率与写满估算;
  3. 说到上面这些线索里的语句(语句号)的其余读数(WDR 里同一语句的临时文件溢出这类);
  4. 关键健康数字(总览、连接、最长事务、主备延迟、空间的概况,health_round.key_items);
  5. 巡检其余现象读数(平台告警记录、等待构成)与带风险线索的库内读数(健康发现、阻塞、空闲事务、执行计划……);
  6. 其余实测,以及平台返回 0 条的查询(「时间窗内参数模板没有修改记录」这类,能排除方向但不是线索);
  7. 平台盘点项:备份、可恢复时间段、实例 / 组件 / 主机清单、主备平衡、平台巡检记录、全平台告警计数;
  8. 带内部维度名的体检原文(LWLOCK_EVENT、DB_TIME 这类,给用户的正文里不出现;「发现 <检查码>」的检查码
     由回答出口去掉,不算)。
挑法(v1.7.8):第 1 档全收;其余按档依次放,合计到 FACT_BUDGET 字或 MAX_FACTS 条为止;第 7、8 档只在前面不足
MIN_FACTS 条时补。每条按句截(单条上限 FACT_CHARS 字),不在句中、括号里截断。
每条的写法(fact_text):体检摘要去掉「此刻（检查于 …），」前缀、英文小节名换中文(dim_names)、「（阈值 …；<视图名与采集说明>）」
只留阈值;台账里有平台存储使用率时去掉「仅采集占用量，剩余空间不可知」这类说明(已经知道了)。
只读本地台账与 state,不连库、不调接口。"""
from __future__ import annotations

import re
from typing import Any, List, Mapping, Sequence

from . import attention, call_gaps
from .slots import INSPECT_CATEGORY

MAX_FACTS = 16
MIN_FACTS = 4                      # 前几档不足这么多条时,才用盘点项和带内部维度名的原文补
FACT_BUDGET = 2400                 # 已查实各条合计字数上限(推断起点与第 1 档不算)
FACT_CHARS = 400
ONSET_CHARS = 600
LEAD_SLOTS = frozenset({"change", "time", "scope"})
INVENTORY_SOURCES = ("api:api.gaussdb.backup.", "api:api.gaussdb.instance.", "api:api.tpops.host.",
                     "api:api.tpops.alarm.counts", "api:api.gaussdb.inspection.")
INVENTORY_SLOT = "object"
WHITELIST_SOURCE = "record:gaussdb-whitelist"
LEAD_SOURCES = ("triage.sql_delta",)
# 平台存储使用率与按它算出的写满估算:日检报空间、复制槽积压时最要紧的两个数,平台存储虽属盘点接口也提到线索一档
KEY_SOURCES = ("api:api.gaussdb.instance.volume_usage", "api:inspect.disk_fill_eta")
STORAGE_SOURCE = KEY_SOURCES[0]
HEALTH_SOURCE = "record:gaussdb-health"
# 「发现 <检查码>」点名:与回答出口(answer-codes.js)同样去掉,兜底正文落盘与交付的是同一份
_CODE = r"(?<![0-9A-Za-z_])[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+(?![0-9A-Za-z_])"
_VERB = r"(?:发现|命中|提示|触发)"
FINDING_ALONE = re.compile(r"[ \t]*[（(][ \t]*%s[ \t]*%s[ \t]*[）)]" % (_VERB, _CODE))
FINDING_LEAD = re.compile(r"([（(])[ \t]*%s[ \t]*%s[ \t]*[，,；;][ \t]*" % (_VERB, _CODE))
FINDING_CLAUSE = re.compile(r"[ \t]*[，,][ \t]*%s[ \t]*%s(?=[ \t]*(?:[，,；;。）)]|$))" % (_VERB, _CODE))
STATEMENT_ID = re.compile(r"语句\s*(\d{6,})")
RISK_WORDS = ("发现 ", "阻塞", "idle in transaction", "空闲事务", "执行计划", "内存压力", "复制槽")
INTERNAL_DIMENSION = re.compile(r"(?<![A-Za-z0-9_.])(?:STOP_[A-Z_]+|WDR_[A-Z_]+|(?:LWLOCK|LOCK|IO)_EVENT|"
                                r"(?:DB|CPU|DATA_IO|NET_SEND)_TIME)(?![A-Za-z0-9_])")
DB_TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?")
# 体检摘要的写法(gaussdb-health 的 record 摘要):「此刻（检查于 <时刻>），<英文小节名>：<对象> 的 <指标> = <值>（阈值 …；<视图名与采集说明>）」
CHECKED_AT = re.compile(r"^此刻[（(]检查于[^）)]*[）)][，,]\s*")
CODE_LEAD = re.compile(r"(?<=[：:])\s*%s\s+" % _CODE)        # 概况里打头的检查码(「XACT_IDLE pid …」)
THRESHOLD_OPEN = re.compile(r"[（(]阈值")
SPACE_DE = re.compile(r"(?<=\S) 的 (?=\S)")
STORAGE_UNKNOWN = re.compile(r"[（(](?:仅|只)采集占用量[，,]\s*剩余空间不可知[）)]")
# 推断起点里写给模型的提示(写作要求里另有一句,事实里不出现)
ONSET_HINT = re.compile(r"[;；]\s*先出现变化的那一侧更可能是起因[,，]\s*两个时刻都写上")
# 按句截:句末、分句的断点;括号、引号里的不算
SENTENCE_END = "。；;！？!?"
CLAUSE_END = "，、,"
PAIRS = (("（", "）"), ("(", ")"), ("「", "」"), ("“", "”"), ("【", "】"))
CLIPPED = "…"
QUALIFIED_NAME = re.compile(r"(?<![\w.])([A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*)(?![\w.])")

ONSET_FACT = "推断起点：%s"
NO_FACTS = "本次没有取到可用的实测数据"
NEXT_ONSET = "由 DBA 从推断起点（%s）前后查起，对照上面已查实的读数确证原因；确证之前不做变更。"
NEXT_FACTS = "由 DBA 对照上面已查实的读数，在同一实例复核这些现象的来源；确证之前不做变更。"
NEXT_REASONING = "按上面「还没查完」里推理上还差的证据逐项补取读数，这些不是接口或权限问题。"
NEXT_RERUN = "这次巡检在时限内没有跑完；需要完整结论时，在同一实例重新发起一次巡检。"


def plain(summary: Any) -> str:
    """台账摘要 → 正文里的一条:合并空白,去掉「发现 <检查码>」点名。"""
    text = " ".join(str(summary or "").split())
    return FINDING_CLAUSE.sub("", FINDING_LEAD.sub(r"\1", FINDING_ALONE.sub("", text)))


def _close_of(text: str, start: int) -> int:
    """text[start] 是左括号:返回与它配对的右括号下标(中英文括号混用照配);没配上为 -1。"""
    depth = 0
    for i in range(start, len(text)):
        if text[i] in "（(":
            depth += 1
        elif text[i] in "）)":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _threshold_only(text: str) -> str:
    """「（阈值 >500.0G；pg_tablespace_size —— 只采集占用量…）」→「（阈值 >500.0G）」:视图名与采集说明是写给看体检原文的人的。"""
    out, pos = [], 0
    for m in THRESHOLD_OPEN.finditer(text):
        if m.start() < pos:
            continue
        close = _close_of(text, m.start())
        if close < 0:
            break
        inner = text[m.start() + 1:close]
        cut = min((inner.find(sep) for sep in "；;" if sep in inner), default=-1)
        out.append(text[pos:m.start()] + "（" + (inner[:cut] if cut >= 0 else inner).strip() + "）")
        pos = close + 1
    return "".join(out) + text[pos:]


def fact_text(summary: Any, storage_known: bool = False) -> str:
    """台账摘要 → 已查实的一条:plain 之后去掉体检的检查时刻前缀、采集说明括注,英文小节名换中文;
    storage_known(台账里有平台存储使用率)时去掉「仅采集占用量，剩余空间不可知」。数字一个不动。"""
    from ..evidence import dim_names
    text = CODE_LEAD.sub("", CHECKED_AT.sub("", plain(summary)))
    text = ONSET_HINT.sub("", _threshold_only(text))
    if storage_known:
        text = STORAGE_UNKNOWN.sub("", text)
    if text != plain(summary):
        text = SPACE_DE.sub("的", text)
    return dim_names.plain(text).strip()


def _balanced(text: str) -> bool:
    return all(text.count(a) == text.count(b) for a, b in PAIRS)


def clip(text: str, limit: int) -> str:
    """按句截到 limit 字以内:先找最后一个句末断点,没有再找分句断点或括号开头(补「…」);括号、引号里的断点不用。
    一个断点都没有时硬截并补「…」(退回原来的做法,只在单句超长又没有标点时出现)。"""
    if len(text) <= limit:
        return text
    for marks, tail in ((SENTENCE_END, ""), (CLAUSE_END + "（(", CLIPPED)):
        for i in range(min(limit, len(text)) - len(tail) - 1, 0, -1):
            if text[i] in marks and _balanced(text[:i]) and text[:i].strip():
                head = text[:i].rstrip().rstrip(CLAUSE_END + "：:")
                return head + (tail or ("" if head.endswith(tuple("。！？!?")) else "。"))
    return text[:limit - 1] + CLIPPED


def _lead_rank(item: Any) -> int:
    """2 线索 / 5 现象与风险 / 6 其余 / 7 盘点 / 8 内部维度名;1(定级引用、触发对象)、3(与线索同一语句)、
    4(关键健康数字)由 _ranked 再调档。"""
    summary = str(item.summary or "")
    if INTERNAL_DIMENSION.search(plain(summary)):
        return 8
    source = str(getattr(item, "source", "") or "")
    if source.startswith(KEY_SOURCES):
        return 2
    if item.category == INSPECT_CATEGORY:
        if source.startswith(INVENTORY_SOURCES) or item.metric == INVENTORY_SLOT:
            return 7
        if isinstance(item.value, Mapping) and item.value.get("count") == 0:
            return 6
        return 2 if item.metric in LEAD_SLOTS else 5
    if (source.startswith(WHITELIST_SOURCE) and item.metric) or source.startswith(LEAD_SOURCES):
        return 2
    return 5 if any(word in summary for word in RISK_WORDS) else 6


def _graded_ids(state: Mapping[str, Any]) -> set:
    return {str(e) for row in state.get("graded") or () if isinstance(row, Mapping)
            for e in row.get("evidence_ids") or ()}


def _trigger_objects(state: Mapping[str, Any]) -> set:
    trig = state.get("trigger") if isinstance(state.get("trigger"), Mapping) else {}
    return set(QUALIFIED_NAME.findall(str(trig.get("text") or "")))


def _ranks(rows: Sequence[Any], onset: str, state: Mapping[str, Any]) -> dict:
    from . import health_round
    ranks = {id(it): _lead_rank(it) for it in rows}
    deltas = [it for it in rows if str(getattr(it, "source", "") or "").startswith(LEAD_SOURCES)]
    for it in deltas[1:]:            # 首诊按增量从大到小记:第二条起不是线索
        ranks[id(it)] = 6
    leads = set(STATEMENT_ID.findall(onset))
    for it in rows:
        if ranks[id(it)] == 2:
            leads.update(STATEMENT_ID.findall(str(it.summary)))
    key = {id(it) for it in health_round.key_items_of(rows)}
    graded, objects = _graded_ids(state), _trigger_objects(state)
    for it in rows:
        if it.id in graded or any(name in str(it.summary) for name in objects):
            ranks[id(it)] = 1
        elif 2 < ranks[id(it)] < 8 and any(sid in str(it.summary) for sid in leads):
            ranks[id(it)] = 3
        elif ranks[id(it)] > 4 and id(it) in key:
            ranks[id(it)] = 4
    return ranks


def _ranked(rows: Sequence[Any], onset: str, state: Mapping[str, Any] = None) -> List[Any]:
    ranks = _ranks(rows, onset, state or {})
    return sorted(rows, key=lambda it: ranks[id(it)])


def _picked(rows: Sequence[Any], onset: str, state: Mapping[str, Any], storage_known: bool) -> List[str]:
    """第 1 档全收;其余按档依次放到 FACT_BUDGET 字 / MAX_FACTS 条;第 7、8 档只在不足 MIN_FACTS 条时补。"""
    ranks = _ranks(rows, onset, state)
    out, used = [], 0
    for it in sorted(rows, key=lambda it: ranks[id(it)]):
        rank, text = ranks[id(it)], clip(fact_text(it.summary, storage_known), FACT_CHARS)
        if not text or text in out:
            continue
        if rank > 1 and (len(out) >= MAX_FACTS or used + len(text) > FACT_BUDGET
                         or (rank >= 7 and len(out) >= MIN_FACTS)):
            continue
        out.append(text)
        used += len(text) if rank > 1 else 0
    return out


def fact_lines(ledger: Any, state: Mapping[str, Any]) -> List[str]:
    """已查实:推断起点 + 按档、按字数挑的已确认实测(sorted 稳定,同档保持台账顺序)。"""
    onset = " ".join(str(state.get("onset") or "").split())
    lines = ["- " + ONSET_FACT % clip(ONSET_HINT.sub("", onset), ONSET_CHARS)] if onset else []
    if ledger is None:
        return lines
    rows = [it for it in ledger.items if it.kind == "measured" and it.confirmed and it.summary]
    storage_known = any(str(getattr(it, "source", "") or "").startswith(STORAGE_SOURCE) for it in rows)
    return lines + ["- " + text for text in _picked(rows, onset, state, storage_known)]


def gap_names(state: Mapping[str, Any]) -> List[str]:
    return [attention.label(str(u)) for u in state.get("unchecked") or () if str(u).strip()]


def gap_lines(state: Mapping[str, Any]) -> List[str]:
    return ["- " + name for name in gap_names(state)]


def gap_steps(state: Mapping[str, Any]) -> List[str]:
    """缺口的下一步,按收尾核对的调用记录分(call_gaps,与「待人工确认」同一写法):调用报错、被拒、超时的才请权限
    管理员核对;本次没执行的写可用什么补查;推理上还差的证据(潜在根因的 missing 这类)只说逐项补取,不说成权限问题。
    没核对过的老状态按名字认(call_gaps.legacy)。"""
    reasoning = [str(u) for u in state.get(call_gaps.REASONING_KEY) or () if str(u).strip()]
    records = call_gaps.records(state)
    gaps = records.gaps if records is not None else call_gaps.legacy(
        u for u in state.get("unchecked") or () if str(u) not in reasoning)
    lines = [line + "。" for line in call_gaps.items(gaps)]
    return lines + ([NEXT_REASONING] if reasoning else [])


def next_lines(state: Mapping[str, Any], has_facts: bool) -> List[str]:
    """没形成结论时的下一步:从推断起点(没有就从已查实的读数)查起、补齐缺口、需要时重新巡检。"""
    onset = DB_TIME.search(str(state.get("onset") or ""))
    lines = [NEXT_ONSET % onset.group(0)] if onset else ([NEXT_FACTS] if has_facts else [])
    return ["- " + line for line in (*lines, *gap_steps(state), NEXT_RERUN)]


def section(title: str, lines: Sequence[str]) -> str:
    return "**%s**\n\n%s" % (title, "\n".join(lines)) if lines else ""
