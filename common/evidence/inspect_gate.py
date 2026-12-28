"""巡检档证据门(设计 §3.7 第 4–8 条):只在台账带巡检标记时由 gate.validate 追加检查,诊断台账不经过这里。

  inspect.confusion_pair   结论涉及的混淆对要逐一表态(数据解读、机制说明或排除假设里两边都要说到)
  inspect.single_source    已确证根因要有库内、库外两类独立来源;只有一类时只能写潜在根因(疑似)
  inspect.action_form      模型自写的处置写成「动作 + 对象 + 命令」
  inspect.banned_wording   处置与结论里不用含糊措辞,也不对读者提问(零反问)
  inspect.off_window       引用的库外实测时间要在本次时间窗内
混淆对与单一来源只查已确证(及健康问题)结论:潜在根因本来就是「疑似」,按潜在根因收口时不再因此退回。
v1.7.8:轻量级锁(LWLock)等待说的是等待构成,结论里提到它不再算「锁与 CPU」;只由带表态模板的健康发现
(submit_block.PAIR_NOTES)触发、模型没表态的混淆对不退回,由写作投影把表态补进 data_interpretation(auto_pair_notes);
P0/P1 巡检异常的处置已被清空、gate3.empty_text 会报时,不再重复报 inspect.action_form。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

ROOTED = ("confirmed", "potential")
PAIR_STATUSES = ("confirmed", "issues_found")

# (名称, 是否涉及, 一边, 另一边):结论文字命中「涉及」就要表态,表态文字须两边都说到
# 短英文词按整词认(v1.7.0):transaction 里的 io、room 里的 oom、flag 里的 lag、ghost 里的 host 不算
_IO, _OOM = r"(?<![A-Za-z])IO(?:PS)?(?![A-Za-z])", r"(?<![A-Za-z])OOM(?![A-Za-z])"
_HOST = r"(?<![A-Za-z])host(?![A-Za-z])"
# 只认真正说复制延迟的写法(发送 / 网络传输 / 写盘 / 回放落后、复制延迟、主备延迟、备库落后……);「阻塞回收的事务/复制槽数」
# 「复制槽 cdc_slot」「写入延迟」这类不算 —— 原来「复制」「延迟」二字就触发,回收阻塞的发现被误要求表态(v1.7.0)
_REPL_LAG = (r"复制(?:延迟|落后|滞后)|主备(?:同步)?(?:延迟|落后)|备(?:库|机)[^，。；;]{0,12}?(?:落后|延迟|回放慢|追不上|跟不上)|"
             r"同步(?:延迟|落后)|(?:日志)?(?:发送|网络传输|传输|写盘|刷盘|回放)(?:落后|延迟|慢|堆积)|"
             r"(?<![A-Za-z])(?:replication|replay|apply|write|flush|send)[\s_]*lag(?![A-Za-z])|"
             r"(?<![A-Za-z])lag[\s_]*(?:bytes|seconds)(?![A-Za-z])")
CONFUSION_PAIRS: Tuple[Tuple[str, str, str, str], ...] = (
    ("泄漏与缓存", r"内存|泄漏|缓存|" + _OOM + r"|memory", r"泄漏|leak", r"缓存|cache|shared_buffers"),
    ("锁与 CPU", r"锁|lock|CPU", r"锁|lock", r"CPU"),
    ("IO 与计划", _IO + r"|读写|磁盘|执行计划|全表扫描", _IO + r"|读写|磁盘", r"计划|plan|扫描|索引"),
    ("复制延迟的网络与回放", _REPL_LAG, r"网络|传输|network", r"回放|replay|apply"),
    ("主机 CPU 与库内 CPU", r"CPU", r"主机|节点|" + _HOST, r"库内|数据库|会话|SQL"),
    ("业务 IO 与备份 IO", _IO + r"|读写|磁盘", r"业务|应用|SQL", r"备份|backup"),
)
BANNED_WORDING = ("适当调整", "酌情", "视情况而定", "持续关注", "密切关注", "进一步观察", "进一步排查", "建议优化",
                  "优化一下", "检查一下", "排查一下", "联系厂商", "联系DBA", "等待恢复", "重启数据库")
ASKING_WORDING = ("请提供", "请确认后告诉我", "请告诉我", "请补充", "需要我", "要不要我", "是否需要我")
# 「命令」= 带参数的具体做法(红线:不写系统 SQL,处置写成要做的事并带上参数):反引号里的业务对象操作、
# 会话号 / 语句号这类数字参数、schema.表 名、参数赋值,有其一即可
_CONCRETE = re.compile(r"`[^`]+`|\d{2,}|[A-Za-z_]\w*\.[A-Za-z_]\w*|\b\w+\s*=\s*\S+")
# 判断「涉及哪个混淆对」前先去掉轻量级锁的说法(LWLOCK_EVENT、LWLock、轻量级锁):原来 lock 不分大小写,只要有 LWLOCK
# 发现就要求对「锁与 CPU」表态
_LWLOCK = re.compile(r"LW\s*_?LOCK[A-Za-z0-9_]*|轻量级?锁", re.I)
HIGH = ("P0", "P1", "P2")
ACTION_FORM_HINT = ("处置要写成「动作 + 对象 + 命令」：target 写清对象，text 写清具体做法和参数（会话 pid、表名、参数值、"
                    "所引发现里的槽名 / 备库名等；业务对象的操作可放在反引号里），不写系统 SQL")

INSPECT_REASON = "巡检档强制同行复核：定稿前做一次反证自检"
INSPECT_QUESTIONS = (
    "【混淆对】结论涉及的混淆对（泄漏与缓存、锁与 CPU、IO 与计划、复制延迟的网络与回放、主机 CPU 与库内 CPU、"
    "业务 IO 与备份 IO）是否逐一用实测表态？",
    "【独立来源】每个确证的根因是否有库内与库外两类独立证据？只有一类时是否已改写成潜在根因（疑似）？",
    "【证据时间】引用的库外数据（告警、监控曲线、平台巡检、任务与操作日志）时间是否都在本次时间窗内？",
)


def _texts_of_conclusion(j: Any) -> str:
    parts: List[str] = []
    for rc in j.confirmed_root_causes():
        parts += [rc.title, rc.db_mechanism, rc.mechanism, rc.primary_object]
    parts += [h.title for h in j.health_issues]
    return " ".join(p for p in parts if p)


def _statement_texts(j: Any) -> List[str]:
    out = [j.data_interpretation, j.mechanism_notes]
    out += ["%s %s" % (x.hypothesis, x.reason) for x in j.investigation_trace.excluded]
    for rc in j.confirmed_root_causes():
        out += [rc.db_mechanism, rc.mechanism]
    return [t for t in out if t]


def _involves(pattern: str, text: str) -> bool:
    return bool(re.search(pattern, _LWLOCK.sub(" ", text or ""), re.I))


def _unstated_pairs(j: Any) -> List[Tuple[str, str]]:
    """(名称, 涉及的写法):结论涉及、表态里没有两边都说到的混淆对。"""
    if j.status not in PAIR_STATUSES:
        return []
    conclusion, statements = _texts_of_conclusion(j), _statement_texts(j)
    return [(name, involved) for name, involved, side_a, side_b in CONFUSION_PAIRS
            if _involves(involved, conclusion)
            and not any(re.search(side_a, s, re.I) and re.search(side_b, s, re.I) for s in statements)]


_FINDING = re.compile(r"发现 ([A-Z][A-Z0-9_]+)")


def _templated_note(name: str, involved: str, issue: Any, by_id: Mapping[str, Any]) -> str:
    """巡检异常的标题只因照抄了所引发现的指标名 / 读数才涉及这个混淆对、该发现有这个混淆对的表态模板时,
    返回按模板写出的表态;标题里另有涉及它的说法(模型自己的判断)、或没有模板时返回空。"""
    from ..inspect.submit_block import PAIR_NOTES
    for eid in issue.evidence_ids:
        item = by_id.get(eid)
        hit = _FINDING.search(str(getattr(item, "summary", "") or "")) if item else None
        template = PAIR_NOTES.get(hit.group(1), "") if hit else ""
        if not template.startswith(name + "："):
            continue
        rest = issue.title
        for said in (str(item.metric or "").strip(), str(item.value or "").strip()):
            rest = rest.replace(said, " ") if said else rest
        if not _involves(involved, rest):
            return template.format(id=item.id, obj="、".join(o for o in item.objects if o) or "实例")
    return ""


def auto_pair_notes(ledger: Any, j: Any) -> Dict[str, str]:
    """{混淆对: 表态}:结论里涉及它的只有照抄了带表态模板的健康发现的巡检异常标题、模型没表态的混淆对,
    表态由发现本身的含义写出(submit_block.PAIR_NOTES)。非巡检台账、不是 issues_found、另有出处时为空。"""
    if ledger is None or not getattr(ledger, "is_inspect", False) or j.status != "issues_found":
        return {}
    by_id = ledger.by_id()
    out: Dict[str, str] = {}
    for name, involved in _unstated_pairs(j):
        notes = [_templated_note(name, involved, h, by_id) for h in j.health_issues if _involves(involved, h.title)]
        if notes and all(notes):
            out[name] = "；".join(dict.fromkeys(notes))
    return out


def confusion_errors(j: Any, ledger: Any = None) -> List[Tuple[str, str, str]]:
    auto = auto_pair_notes(ledger, j)
    return [("data_interpretation", "inspect.confusion_pair",
             "结论涉及「%s」这对容易混淆的原因：在 data_interpretation 里表态是哪一边、依据哪条实测编号，"
             "另一边为什么排除" % name) for name, _involved in _unstated_pairs(j) if name not in auto]


def _evidence_of_root(rc: Any) -> Tuple[str, ...]:
    cc = rc.confirm_check
    return tuple(dict.fromkeys((*rc.evidence_ids, *cc.exists_ids, *cc.time_match_ids, *cc.magnitude_ids,
                                *cc.chain_closed_ids)))


def single_source_errors(ledger: Any, j: Any) -> List[Tuple[str, str, str]]:
    if j.status != "confirmed":
        return []
    from ..inspect.factlog import kinds_of
    by_id = ledger.by_id()
    out = []
    for i, rc in enumerate(j.confirmed_root_causes()):
        kinds = kinds_of(by_id[e] for e in _evidence_of_root(rc) if e in by_id)
        if len(kinds) < 2:
            out.append(("root_causes[%d].evidence_ids" % i, "inspect.single_source",
                        "根因「%s」只有一类来源的证据：补引一条另一类（库内 SQL / 管控接口）的实测编号，"
                        "凑不齐就改交 status=potential，写成疑似" % rc.title[:40]))
    return out


def _model_actions(j: Any) -> Iterable[Tuple[int, Any]]:
    return ((i, a) for i, a in enumerate(j.actions) if not a.candidate_id and a.priority in HIGH)


def _concrete(text: str, ids: Sequence[str], ledger: Any) -> bool:
    """带参数的具体做法;点名了所引实测里的对象(槽名、备库名……)或照抄健康检查给的处置原话也算(v1.7.0)。"""
    if _CONCRETE.search(text or ""):
        return True
    if ledger is None:
        return False
    from . import health_disposal
    by_id = ledger.by_id()
    return health_disposal.names_evidence(text, [by_id[e] for e in ids if e in by_id])


def action_errors(j: Any, ledger: Any = None) -> List[Tuple[str, str, str]]:
    out = []
    for i, act in _model_actions(j):
        if not (act.target or "").strip() or not _concrete(act.text, act.evidence_ids, ledger):
            out.append(("actions[%d].text" % i, "inspect.action_form", ACTION_FORM_HINT))
    cited = {eid for act in j.actions for eid in act.evidence_ids}
    for i, issue in enumerate(j.health_issues):
        if not issue.action.strip() and not cited.intersection(issue.evidence_ids):
            continue        # 处置已被清空:gate3.empty_text 报这一处(submission._missing_actions 同一条件),不重复报
        if issue.severity in ("P0", "P1") and not _concrete(issue.action, issue.evidence_ids, ledger):
            out.append(("health_issues[%d].action" % i, "inspect.action_form", ACTION_FORM_HINT))
    return out


def _prose_fields(j: Any) -> List[Tuple[str, str]]:
    out = [("data_interpretation", j.data_interpretation), ("mechanism_notes", j.mechanism_notes),
           ("followup_prompt", j.followup_prompt)]
    out += [("actions[%d].text" % i, a.text) for i, a in enumerate(j.actions) if not a.candidate_id]
    out += [("health_issues[%d].action" % i, h.action) for i, h in enumerate(j.health_issues)]
    out += [("root_causes[%d].title" % i, rc.title) for i, rc in enumerate(j.confirmed_root_causes())]
    return [(f, t) for f, t in out if t]


def wording_errors(j: Any) -> List[Tuple[str, str, str]]:
    out = []
    for field, text in _prose_fields(j):
        hit = next((w for w in BANNED_WORDING + ASKING_WORDING if w in text), "")
        if hit:
            kind = "不对读者提问，要人核实的写进「待人工确认」" if hit in ASKING_WORDING else "改成具体动作、对象与命令"
            out.append((field, "inspect.banned_wording", "巡检禁用措辞「%s」：%s" % (hit, kind)))
    return out


def cited_ids(j: Any) -> Tuple[str, ...]:
    ids: List[str] = []
    for rc in j.confirmed_root_causes():
        ids += _evidence_of_root(rc)
    for a in j.actions:
        ids += list(a.evidence_ids)
    for h in j.health_issues:
        ids += list(h.evidence_ids)
    return tuple(dict.fromkeys(ids))


def window_errors(ledger: Any, j: Any) -> List[Tuple[str, str, str]]:
    from ..inspect.sufficiency import outside_window
    window = ledger.inspect.get("window") or {}
    by_id = ledger.by_id()
    rows = [by_id[e] for e in cited_ids(j) if e in by_id]
    bad = outside_window(rows, window.get("begin", ""), window.get("end", ""))
    if not bad:
        return []
    return [("evidence_ids", "inspect.off_window",
             "这些库外实测的时间不在本次时间窗（%s ~ %s）内，不能当本次证据：%s" % (
                 window.get("begin", ""), window.get("end", "") or "此刻", "、".join(bad)))]


def errors(ledger: Any, judgment: Any) -> List[Tuple[str, str, str]]:
    """巡检档的追加检查;返回 (field, rule, message) 三元组,由 gate.validate 包成 GateViolation。"""
    if not getattr(ledger, "is_inspect", False):
        return []
    from .wl_proposals import pending_ids
    if judgment.status == "healthy" and pending_ids(ledger):
        return [("status", "inspect.pending_request",
                 "白名单申请尚未取得本次读数，不能判健康。保留本轮实测，缺项写入待核实部分。")]
    return (confusion_errors(judgment, ledger) + single_source_errors(ledger, judgment) + action_errors(judgment, ledger)
            + wording_errors(judgment) + window_errors(ledger, judgment))


def checklist_extra(ledger: Any) -> Tuple[str, Sequence[str]]:
    """同行复核清单的巡检档追加:(没有高风险处置时的触发原因, 追加问题)。非巡检台账返回空。"""
    if not getattr(ledger, "is_inspect", False):
        return "", ()
    return INSPECT_REASON, INSPECT_QUESTIONS
