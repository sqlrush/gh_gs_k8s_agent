"""证据门写作素材生成器与 D3 硬降级输出器(对齐 RULINGS 第十/十一/十二节)。

定位变更(第十一/十二节):
  - 证据门只做判断校验并返回「写作素材(writing brief)」,最终回答由模型以资深 DBA 口吻自然写出;
  - 保留轻量小标题做骨架(如「根因」「止血（P0）」「根治（P1）」/「结论」「建议」「下一步」),
    每一块里面用连贯的自然段落写,严禁「怎么做：」「为什么是它：」「做完看：」「风险：」这类逐项填表标签;
  - 写作素材会把台账里被引用的实测数字与上下文一并展开,确保模型「把数据讲透」而不只输出 E1/E2 编号;
  - 潜在根因(v1.6.1):GRMP 与技能白名单的证据不足以确证时,允许 1–3 个按可能性排序的潜在根因,
    每个都有本次实测依据并写明还差什么才能确证,可以挂 P0/P1;
  - D3 降级:第 3 次证据门仍不通过或到截止线(分析类 150s / 搜索类 45s)仍未证实时,先试按潜在根因收口
    (submission.potential_fallback),仍不成立才走 render_degraded_inconclusive(),按「还不能确定根因」收敛,
    不罗列无实测支撑的猜测、不编造 P0/P1。
"""
from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import replace
from typing import Dict, List, Mapping, Optional, Sequence, Set, Union

from ..action_risk import assess_terminate_session
from ..reports import metric_text
from ..env_profile.store import public_environment
from ..triage.budget import ANALYSIS_RENDER_DEADLINE_S, inspect_render_deadline_s, render_deadline_for
from ..triage.candidates import candidate_causes, historical_question, question_class
from ..triage.dispatch import explicit_select
from ..triage.knowledge import manual_brief, manual_fallbacks, manual_split
from ..triage import potential as tpotential
from ..triage.waiter_digest import STDOUT_BUDGET_BYTES
from ..kb import catalog as kbcatalog
from ..kb import citestyle
from . import action_writing, asked, audit_text, bool_columns, asked_readings, brief_prose, change_refresh, defect_claim, defect_writing, degraded, dim_names, excluded_named, idle_timeouts, inspect_writing, kb_policy, key_readings, param_rollback, playbook, public_gaps, readings, relayed_facts, report_sections, wl_proposals
from . import persistent_state, precedent_note
from . import writing_receipt as writing_receipt_mod
from . import action_defaults, action_policy, closing_facts, cumulative_scope, db_clock_text, gap_audit, login_context, missing_text, reading_scope
from .corrections import _verbatim, change_coverage
from .submission import Submission, prepare_submission
from .gate import GateViolation, _condition_parts, _declared_conditions, _extract_kernel_version_str, _today_str
from .grounding import _wait_times, duration_basis, entries, proof_errors, recorded_summary, resolve_action_root, root_ids
from .ledger import EvidenceItem, EvidenceLedger
from .lock_scope import lock_sample_material, session_lock_total, supports_table_lock_claim
from .schema import ActionItem, RootCause, StructuredJudgment

# 分析类问题的渲染截止线(上限 180s,留 30s 写作);搜索类按 render_deadline_s() 取 45s
DEFAULT_RENDER_DEADLINE_S = ANALYSIS_RENDER_DEADLINE_S
_PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "INFO": 3}
_OWNER_LABEL = {"app": "应用侧", "ops": "运维侧", "dba": "DBA 侧", "both": "应用+运维"}
_BriefParts = tuple[list[str], list[str], list[str]]


def elapsed_since_start(ledger: EvidenceLedger, now: Optional[float] = None) -> float:
    if ledger.started_at <= 0:
        return 0.0
    cur = time.time() if now is None else float(now)
    return max(0.0, cur - ledger.started_at)


def render_deadline_s(ledger: EvidenceLedger) -> float:
    """本次问题的渲染截止线:分析类 150s(上限 180s;首轮多线索自动延长的复合题 260s / 300s),搜索类 45s(上限 60s)。
    巡检台账(v1.7.0)按触发方给的时限取 85%(默认 300s → 255s),从会话创建时刻算。"""
    if ledger.is_inspect:
        return inspect_render_deadline_s(ledger.inspect.get("deadline_s"))
    return render_deadline_for(question_class(ledger.query_text), compound=bool(ledger.compound_leads))


def is_past_render_deadline(
    ledger: EvidenceLedger,
    *,
    now: Optional[float] = None,
    deadline_s: float = float("inf"),
) -> bool:
    """响应纪律:判断是否已到本次问题的渲染截止线(含复合题延长);调用方可传 deadline_s 再收紧。"""
    return elapsed_since_start(ledger, now=now) >= min(render_deadline_s(ledger), float(deadline_s))


def _window_str(ledger: EvidenceLedger) -> str:
    w = ledger.eval_window or {}
    begin = str(w.get("begin") or "").strip()
    end = str(w.get("end") or "").strip()
    if begin and end:
        return "%s ~ %s" % (begin, end)
    return begin or end or "时段未记录"


def environment_window(ledger):
    window = _window_str(ledger)
    if window == "now ~ now" or (window == "时段未记录" and (ledger.eval_window or {}).get("mode") == "realtime"):
        window = "当前采样"
    return window


def ledger_environment(ledger):
    return public_environment(ledger.env_summary, ledger.instance_key, ledger.query_text)


def _kb_source(ref_id, ledger, catalog):
    entry, hit = kb_policy.resolve_reference(ref_id, ledger, catalog)
    meta = entry.meta if entry else hit
    if meta is None:
        return None, None
    env = _extract_kernel_version_str(ledger.env_summary)
    applies = meta.get("applies") or {}
    versions = meta.get("versions") or (applies.get("versions") if isinstance(applies, Mapping) else None)
    if not kb_policy._applicable(meta, env, _today_str()) or (versions and
            kb_policy.versions.version_matches(versions, env) is not True):
        return None, None
    return entry, hit


def _format_kb_cite(ref_id, ledger, catalog, colored=True) -> str:
    """colored=False(v1.7.8):没采用、待核的先例不上色,只写题名与出处(cite.md「拿不准是否出自知识库的,不上色」)。"""
    entry, hit = _kb_source(ref_id, ledger, catalog)
    if not entry and not hit:
        return ""
    sentence = (entry.title if entry else "") or (hit or {}).get("title") or ref_id
    ref_id = entry.id if entry else (hit or {}).get("id", ref_id)
    styled = citestyle.format_ref(ref_id, sentence, colored=colored)
    if not styled:
        styled = (f"<font color={citestyle.CUSTOMER_COLOR}>{sentence}</font>" if colored else sentence) + f"（知识库 {ref_id}）"
    return styled


def _sample_summary(item):
    if session_lock_total(item) is not None:
        summary = item.summary
        if not supports_table_lock_claim(summary, (item,)):
            # 此采集只按会话聚合。若原说明另称某表锁数，从原字段恢复其作用域。
            card = assess_terminate_session(item.value)
            subject = item.value.get("pid") or item.value["sessionid"]
            summary = "会话 %s 的事务与持锁采样。%s。%s" % (subject, card.rollback_cost, card.lock_level)
        return summary + " 写锁数为该会话合计，本条采样未按表统计。"
    return recorded_summary(item)


def _measured_value(value, unit: str = "") -> str:
    """明细里的「实测值=」(v1.7.8):字典类的值(告警核实、库外负载对齐这类)原来原样写出,键名(gap_pct、metric……)被
    照抄进正文;现在只写它的 value 字段(带它自己的单位),没有 value 就不写,摘要里已有读数。"""
    if isinstance(value, Mapping):
        inner = value.get("value")
        if inner is None or inner == "" or isinstance(inner, (Mapping, list, tuple, set)):
            return ""
        return f"实测值={inner}{value.get('unit') or unit}"
    return f"实测值={value}{unit}"


def _format_evidence_detail(ev_ids: Sequence[str], ev_map: Dict[str, EvidenceItem], *, instance: str = "") -> List[str]:
    """台账明细行。instance 是台账的实例键:带时区的(容器钟)采集时刻据此换成库钟点(v1.7.7 P4c)。"""
    seen = set()
    lines: List[str] = []
    reset, _ids = readings.stats_reset(ev_map.values())      # 累计计数带上起算时刻(v1.7.2 rc7)
    for eid in ev_ids:
        if eid in seen:
            continue
        seen.add(eid)
        it = ev_map.get(eid)
        if it is None:
            continue
        summary = dim_names.plain(metric_text(_sample_summary(it)))      # 英文维度名换成简称(只在素材里,v1.7.2 rc8)
        summary = gap_audit.validity_note(summary, it.id, tuple(ev_map.values()))   # 已取得的失效索引读数不写成未核实(v1.7.7 P4a)
        details = []
        if it.value is not None and it.value != "":
            unit = ""
            if it.source == "triage.running_mem" and isinstance(it.value, (float, int)):
                unit = {"running_sql_mem": " MB", "dynamic_memory_pct": "%"}.get(it.metric, "")
            measured = _measured_value(it.value, unit)
            if measured:
                details.append(measured)
        if it.baseline is not None and it.baseline != "":
            details.append(f"基线={it.baseline}")
        if it.contribution_pct is not None:
            details.append(f"贡献占比={it.contribution_pct}%")
        if it.ts:
            details.append(db_clock_text.detail(it.ts, instance))
        if it.objects:
            details.append("对象=" + "、".join(degraded.plain_object(o) for o in it.objects))   # 列=值写成中文(v1.7.3)
        if reading_scope.scope_label(it):      # WDR 维度的统计范围:库级合计不写成语句级(v1.7.7 P4d)
            details.append("统计范围=" + reading_scope.scope_label(it))
        lines.append(f"  - {it.id}：{summary}" + ("（" + "，".join(details) + "）" if details else "")
                     + readings.counter_note(it, reset)
                     + (bool_columns.bool_note(it.summary) if readings.is_wl(it) else ""))   # t / f 不读反(v1.7.3)
        if ("推断" in summary or "粗估" in summary) and "非实测" not in summary:
            lines[-1] += "（含推断/估算值，正文引用该数值或结论时须写明「推断」或「估算」）"
    return lines


def _action_elements(value):
    """将已校验的建议分成要点，保留 SQL、引文和标识中的标点。"""
    value = value.strip().rstrip("。")
    if any(mark in value for mark in ("'", '"', "`", "「", "“")) or re.search(r"\b(?:SELECT|ALTER|CREATE|SET)\b", value, re.I):
        return value
    return "\n    · ".join(part.strip() for part in re.split(r"[，；。]", value) if part.strip())


def _format_action_brief(act: ActionItem, ledger: EvidenceLedger, *, cause_title: str = "", catalog: Optional[kbcatalog.Catalog] = None,
                         fill: bool = True) -> List[str]:
    if fill:     # 生产变更缺的五要素补通用要求;只读查询、登记申请不动(v1.7.7 P5)
        act = action_policy.complete(act)
    out = ["- " + " ".join(filter(None, (act.priority, act.role)))]
    details: List[str] = []
    details.append("动作要点=" + _action_elements(act.text))
    if cause_title:
        details.append("针对根因=%s" % cause_title)
    if act.kind != "未知":
        details.append("处置类别=%s" % act.kind)
    who = act.executor if act.executor != "未知" else _OWNER_LABEL.get(act.owner, "")
    if who and not act.manual:          # 人工执行的执行方并进「实施方式=由……人工执行」那一句(v1.7.3 rc8)
        details.append("执行人=%s" % who)
    if act.target:
        details.append("目标对象=%s" % act.target)
    if act.approval != "未知":
        details.append("审批=%s" % brief_prose.APPROVAL_TEXT.get(act.approval, act.approval))
    if act.why:
        details.append("选择理由=%s" % _action_elements(act.why))
    if act.verify:
        details.append("复查要点=%s" % _action_elements(act.verify))
    if act.kb_conditions:
        details.append("适用条件=%s" % "；".join(act.kb_conditions))
    if act.risk is not None:
        r = act.risk
        basis = duration_basis(act, ledger)
        r_bits = [b for b in (
            ("风险%s" % r.level) if r.level else "",
            r.lock_level,
            ("预计耗时 %s（依据：%s）" % (r.est_duration, basis)) if basis else "",
            ("回滚：%s" % r.rollback_cost) if r.rollback_cost else "",
            ("备机：%s" % r.replication_impact) if r.replication_impact else "",
        ) if b]
        if r_bits:
            details.append("代价与风险=%s" % "，".join(r_bits))
    if act.risk_reason:
        details.append("风险说明=%s" % _action_elements(act.risk_reason))
    if act.rollback:
        details.append("回退=%s" % act.rollback)
    if act.manual:
        details.append(action_writing.manual_line(who, act.approval in action_writing.NEEDS_APPROVAL))
    statement = action_writing.statement_hint(act)
    if statement:
        details.append(statement)
    if act.evidence_ids:
        details.append("所据记录=" + "、".join(act.evidence_ids))
    if act.kb_ref_id and (cite := _format_kb_cite(act.kb_ref_id, ledger, catalog)):
        details.append("知识库出处=%s" % cite)
    out.extend("  " + detail for detail in details)
    return out


def _has_lock_history_coverage(ledger: EvidenceLedger) -> bool:
    return any(it.source == "triage.lock_history_coverage" for it in ledger.items)


def _has_unflushed_asp_gap(ledger: EvidenceLedger) -> bool:
    return any(
        it.source == "triage.lock_history_coverage" and "尚未落进 gs_asp" in it.summary
        for it in ledger.items
    )


# 写作要求共用一句(v1.6.2):用户自述的现象不当实测;排除项按实测量级写,不写成绝对
# 处置写成「谁 + 做什么 + 代价」(v1.7.2,rc5 R4;rc7 补:参数的现值、方向与代价,断开会话的副作用,防再发的做法;
# v1.7.7:防再发若也是生产变更同样写齐五要素,原先多出来的防复发项常缺)
# (v1.7.2 rc9)人工执行写成整句(曾被并成「经审批、需人工执行地取消」);参数现值本次任何一处读到过就照写(曾把档案、
# 读数里已有的值写成「本次未核对」);会话副作用补「重复入账」;「素材里没有的」改成「没有依据的」(曾被照抄成「素材中没有」)
# 排除的参数只报实测余量、不谈调它(曾写成「不去调实例级上限：调高……」「是否需要调大……」,读的人会看成要调);
# 会话代价那半句挪到 playbook.SESSION_END(凡要结束会话或根因是长事务时都出),这里不再重复
DISPOSAL_RULE = ("- 处置写成「谁 + 做什么 + 代价」：写清动作和执行方（用建议要素里的执行人，没有的按归属写 DBA/运维/"
                 "应用方），需要审批的写成「由……经审批后人工执行」，不写「需人工执行地……」。调参数的写当前值（本次哪里读到过就照写，都"
                 "没有才写「当前值本次未核对」）、往哪个方向调和代价，排除的参数只报实测余量、不谈调它。止血之外配一条防再发做法（超时、"
                 "连接池、变更前检查这类），没依据的只写方向、不给数值；改库、改应用的防再发也写回退和复验。"
                 "「核对 / 确认 / 排查」这类取证不是处置，放进 **下一步**"
                 "。")
# 一问多件事(v1.7.2,rc5 Q2):素材没覆盖到的那件也要正面交代
# 还不能确定、但本问题提交了白名单申请时(v1.7.2 rc8):按申请的判读结果各写一句附条件的处置方向,不只写取证;
# 没有申请时与之前逐字一致(不写处置)。(v1.7.3)授权与维护类可写语句,破坏性动作仍只写方向
# (v1.7.3 rc8)例外单独成条、排在「不写具体语句」之前,给照抄句式:藏在后半句时语句常被漏写
# (v1.7.8)用户点名的模式曾被写成「GRANT USAGE ON SCHEMA <模式名>」(占位只给本次没读到的取值):点名的对象逐个写
INCONCLUSIVE_STATEMENT_RULE = ("- 判读确认后的授权、推进序列、启停触发器、重建索引这类处置照抄「若……，由 DBA 经审批后人工执行：`语句`」，"
                               "对象照申请区块或读数原样写，用户点名的模式、表、账号逐个写进语句、不写成占位，"
                               "不写「人工补授」这类；结束会话、删除、DROP、TRUNCATE、REVOKE、调参只写方向。")
INCONCLUSIVE_PROPOSAL_RULE = ("- 本问题提交了白名单申请：按申请区块的判读结果，各写一句附条件的处置方向（「若……，由……经审批后人工执行……」），"
                              "写明由谁经审批后人工执行；其余不写具体语句，不写成已确定的处置。")
ALL_ASKED_RULE = ("- 用户一次问了几件事（几个现象、几个实例），每一件都在正文里正面回答；这份素材没覆盖到的那件，"
                  "写明还没查到、还差什么，不能略过。")
# 有据(v1.7.2 rc7):口径写在素材「读数口径」一节和累计计数的注记里,这里只立规矩
# (v1.7.2 rc9)计数和它的语句写在同一分句(曾写成「停在 `UPDATE …` 之后，共 N 个会话」,数和语句对不上);
# 为不增加素材长度,同时压缩了「只看到名字」「数据库机制」两句的措辞
GROUNDING_RULE = ("- 有据：读数带上素材里的时刻，不同时刻的读数不拼进一句；计数和它的语句或对象写在同一分句（「`UPDATE …` 这类"
                  "会话有 N 个」，中间不用逗号断开）；只列了前几行的不相加当合计；累计计数写明从何时起算；一次采样只说明那一刻，不推成常态；没有时刻记录的"
                  "不写时间吻合；只看到名字的作业、应用、会话不推断它在做什么、是不是用户说的那个；「您说的」「您提到」只接用户原话；出处只"
                  "写素材里的检查、知识库条目和执行过的白名单条目，「没有某类条目」只限本轮查过的；素材没有的机制不写成确定的断言。")
# 用词(v1.7.2 rc9):「实例」曾被用来指应用(「滚动重启实例」);劝阻放在句尾(「……也不行」)读的人容易看成建议。
# (v1.7.3 rc9)劝阻改成开头就写「不要对 X 做 Y」、理由另起一句用「它」指代(曾先讲理由句尾才否定、中间插条件);字节不增
# 实测查到的时刻曾被写成「您还提到……」:GROUNDING_RULE 里「您说的」一句补上「您提到」
WORDING_RULE = ("- 用词：「实例」只指数据库实例，应用侧写「应用节点」「服务副本」；"
                "劝阻开头写「不要对 X 做 Y」，理由另起一句、用「它」指代。")
# 白名单读数的写法(v1.7.2 rc8):读数摘要后面括注的「整行」是取数结果原文(列名=值),曾被原样抄进正文。
# 只在台账里有白名单读数时紧跟 GROUNDING_RULE 出现;有的回答要同时认列名和中文说法,列名不要求删掉。
# (v1.7.2 rc9)原来让列名放进中文说法后面的括号,被写成「库级连接上限（列名）为 N」,列名和值隔开了:改成列名紧挨着值、不加括号;
# 示例只写「中文说法 列名 为 值」,不放具体列名和数字(具体数字可能被当读数照搬);
# 另曾把列名单独写进括注(「（failed，列名 时刻、列名 时刻）」),补一句列名不单独出现
WL_ROW_RULE = ("- 白名单读数后面括注的「整行」是取数结果原文，引用时把用到的列写成中文说法放进句子；列名不单独出现，要带时写成「中文说"
               "法 列名 为 值」，紧挨着值、不加括号，不照抄「列名=值」的写法。")
# 确定程度跟着实测走(v1.7.2 rc7):白名单读数已能区分方向时,潜在根因的写法不能还停在「只能缩小、尚未确证」;
# 实测分不开时也要给倾向,但倾向只能引素材里的依据(读数或参数、时长、时刻这类条件),一点依据都没有时不凭空排序。
# 对用户说「还不能确定」(v1.7.2 rc9):「确证」是证据门的说法,给用户的正文用平常话
CERTAINTY_RULE = ("- 确定程度跟着实测走：实测（含白名单条目读数、「读数口径」里的分项对比）已经把几个方向分开的，开头直接写「从……看，主要是……」，"
                  "被实测排除的方向一句话交代排除依据，不再当潜在根因展开；方向已明确、只差逐次对应或闭环记录的，「还差」只写这一环。"
                  "实测还分不开时，仍按可能性排序：开头写更可能的那一个和素材里的依据（读数，或参数、时长、时刻对不对得上这类条件），"
                  "再写要确认还差哪一项；「还不能确定」可以说，但不能代替倾向。素材里确实没有能分出主次的依据时，不凭空排序，"
                  "写清靠哪份数据能把这几个方向分开。")
# 已确证且因果闭环就是分项对比时(v1.7.2 rc7 复盘):确定程度写足,不停在「主要是」;排除依据是结论的一部分
CONFIRMED_CERTAINTY_RULE = ("- 确定程度：根因已由「读数口径」里的分项对比确证，开头直接写「确认是……」，不写「主要是」「倾向于」；"
                            "其余各项紧跟一句「可以排除……」，带上这组对比里的原值（这一句是结论的一部分，其余排除项照旧留给"
                            "「看排查过程」）；哪一次现象对应哪一次计数没有取到的，放进 **下一步**，不写成结论还没确证。")
_LABELS = "「怎么做：」「为什么是它：」「做完看：」「做完后复查：」「复查：」「风险：」「实测：」「还差证据：」"
_REPORTED_AND_EXCLUDED = ("- 现象与排除项：用户报告的现象（使用率、耗时、落后量等）没有本次实测读数的，写成「您反馈的……」，"
                          "不写成已确证；排除项按实测量级写「占比小、不是主要来源」，不写「完全不占」「停了毫无作用」。")


def _env_brief_lines(ledger: EvidenceLedger, status_label: str, headline: str = "") -> List[str]:
    """headline:素材开头那句(已确证时写「根因已确证」,不写「结论状态：已确证」,免得把「确证」套到现象上)。"""
    environment = ledger_environment(ledger)
    lines = [
        "【证据门校验通过｜写作素材】" + (headline or "结论状态：%s" % status_label),
        *(["- 实例环境：" + environment["sentence"]] if environment else []),
        "- 评估时段：" + environment_window(ledger),
    ]
    if ledger.reliability_warnings:
        warn = "；".join(ledger.reliability_warnings[:2])
        if status_label == "还不能确定根因" and _has_unflushed_asp_gap(ledger):
            warn += "（仅影响窗口累计计数相减，不代替 gs_asp 样本尚未落表这一回看主因）"
        lines.append("- 数据可信度提醒：%s" % warn)
    if ledger.skipped_items:
        lines.append("- 单项降级说明：%s" % "；".join(ledger.skipped_items[:2]))
    return lines


# 排在主因之后的潜在根因还没有处置时那一句(v1.7.7):原先与主因同一句「写处置方向（谁来做、
# 做什么、代价）」,回答照着给次要叠加的报表会话写了结束会话。前半「还没有能确定的处置」是事实,后半是写给写作者的
SECONDARY_UNCOVERED = ("还没有能确定的处置。它的可能性排在主因之后，回答里只写能确认或排除它的取证和不依赖确证的防复发做法，"
                       "不给它写结束会话、取消语句这类止血动作。")
# 升级路径(知识库或内置的后备做法)的条目名(v1.7.2 rc7):原来的「条件后备」被原样抄成正文标签,改成写给写作者的说明
FALLBACK_TITLE = "前面的处置没奏效时的升级做法（只说明升级路径，正文写成「若……，再由……」）"
# 收口时与高分先例的关系仍没核清(v1.7.3 rc5):写给写作者的说明,不让它把这几条先例写成已排除或已采用
UNRESOLVED_PRECEDENT_TITLE = ("与以下知识库先例的异同尚未核实（回答里如实写一句「与先例……的异同尚未核实」，"
                              "不要写成已排除，也不要说成已采用）")
# 收口时记成待核、可模型在被摘掉的先例说明里已写明排除的(v1.7.8,precedent_note):写排除理由,不再写「异同尚未核实」
EXCLUDED_PRECEDENT_TITLE = "已按本次实测排除的先例（回答里照写排除理由，不写成已采用）"


def _unresolved_lines(judgment, ledger, catalog, corrections) -> List[str]:
    """待核先例:模型已写明排除的写排除理由(只留数字对得上的分句),其余照旧写异同尚未核实;先例名都不上色。"""
    kb_ad = judgment.kb_adoption
    pids = kb_ad.unresolved_precedent_ids
    titles = {pid: (entry.title if entry else (hit or {}).get("title", ""))
              for pid in pids for entry, hit in (_kb_source(pid, ledger, catalog),)}
    cited = [eid for root in judgment.confirmed_root_causes() for eid in root.evidence_ids + root.confirm_check.all_ids()]
    rows = entries([*cited, *kb_ad.rejected_precedent_evidence_ids], ledger)
    reasons = precedent_note.excluded_reasons(pids, titles, corrections, rows, ledger.env_summary)
    lines = ["- %s：%s：%s" % (EXCLUDED_PRECEDENT_TITLE, _format_kb_cite(pid, ledger, catalog, colored=False) or pid, why)
             for pid, why in reasons.items()]
    rest = [pid for pid in pids if pid not in reasons]
    if rest:
        cites = "、".join(_format_kb_cite(pid, ledger, catalog, colored=False) or pid for pid in rest)
        lines.append("- " + UNRESOLVED_PRECEDENT_TITLE + "：" + cites)
    return lines


def _format_kb_brief(judgment: StructuredJudgment, ledger: EvidenceLedger, *, catalog: Optional[kbcatalog.Catalog] = None,
                     corrections=()) -> List[str]:
    """corrections:本次提交的修正记录(v1.7.8),待核先例据此找回模型写过的排除理由。"""
    from ..triage.knowledge import knowledge_guidance

    kb_ad = judgment.kb_adoption
    guidance = knowledge_guidance(judgment, ledger, catalog)
    lines: List[str] = []
    if kb_ad.precedent_matched and kb_ad.precedent_id:
        cite = "；".join(filter(None, (_format_kb_cite(pid, ledger, catalog) for pid in kb_ad.matched_ids())))
        if cite:
            lines.append("- 采用的历史案例（题名及出处）：%s" % cite)
    elif kb_ad.precedent_note:
        lines.append("- 先例核对：%s" % kb_ad.precedent_note)
    if kb_ad.adopted_rule_ids:
        rules = "；".join(filter(None, (_format_kb_cite(rid, ledger, catalog) for rid in kb_ad.adopted_rule_ids)))
        if rules:
            lines.append("- 遵循规范（请保留上色出处并讲清来由）：%s" % rules)
    # 已知缺陷(v1.7.3):只在归因过了证据门时出(规避 → 点名 → 修复版本);命中而没归因的不出缺陷的话
    lines.extend(defect_writing.brief_lines(judgment, ledger, catalog))
    lines.extend(_selected_kb_text(judgment, ledger, catalog))
    if kb_ad.not_adopted_reason or kb_ad.rejected_precedent_evidence_ids:
        refs = entries(kb_ad.rejected_precedent_evidence_ids, ledger)
        roots = entries([eid for root in judgment.confirmed_root_causes() for eid in root.evidence_ids], ledger)
        difference = kb_ad.not_adopted_reason or " ".join(it.summary for it in refs)
        sources = [p["id"] for p in ledger.kb_hits.get("precedents", ()) if isinstance(p, dict) and p.get("id")
                   and kb_policy._refuted(kb_policy._source(p, catalog), refs, difference, roots)]
        citations = "、".join(filter(None, (_format_kb_cite(pid, ledger, catalog, colored=False) for pid in sources)))
        comparisons = guidance["comparisons"]
        for row in comparisons:          # 每个先例压成一行(v1.7.3):旧案区分特征只留首句,实测读数不被淹没;没采用的不上色
            cite = _format_kb_cite(row["case_id"], ledger, catalog, colored=False)
            lines.append(f"- 需讲清未采用的先例对照｜出处={cite}｜相似现象={row['similarity']}"
                         f"｜旧案区分特征={action_writing.first_sentence(row['expected'])}"
                         f"｜本次实测（{row['evidence_id']}）={action_writing.first_sentence(row['observed'])}")
        if not comparisons or any(pid not in {c["case_id"] for c in comparisons} for pid in sources):
            lines.append("- 未采用先例/规范说明：%s %s" % (kb_ad.not_adopted_reason, citations))
    if kb_ad.unresolved_precedent_ids:      # 收口时仍没说清区别的高分先例(v1.7.3 rc5,submission.precedent_waiver)
        lines.extend(_unresolved_lines(judgment, ledger, catalog, corrections))
    for row in guidance["fallbacks"]:
        cite = _format_kb_cite(row["source_id"], ledger, catalog)
        pool = f"｜配套处置={row['pool_action']}（{row['pool_basis']}）" if row["pool_action"] else ""
        lines.append(f"- {FALLBACK_TITLE}｜依据={cite}｜触发条件={row['condition']}"
                     f"｜前置要求={row['approval']}（{row['approval_basis']}）｜执行人={row['executor']}｜动作={row['operation']}"
                     f"｜目标={row['target']}{pool}｜来源原文={row['source_text']}")
    return lines


def _selected_kb_text(judgment, ledger, catalog):
    adopted = judgment.kb_adoption
    lines = []
    action_refs = [act.kb_ref_id for act in judgment.actions if act.kb_ref_id]
    for ref in dict.fromkeys((*adopted.adopted_rule_ids, *adopted.matched_ids(), *action_refs)):
        entry, hit = _kb_source(ref, ledger, catalog)
        meta = entry.meta if entry else hit or {}
        if not meta:
            continue
        kind = entry.type if entry else meta.get("type") or meta.get("kind")
        if ref in adopted.adopted_rule_ids or kind in ("rule", "norm"):
            fields = (("条款原文", meta.get("rule")), ("条款理由", meta.get("rationale")))
        elif kind == "runbook":
            selected = {term for act in judgment.actions if act.kb_ref_id == ref
                        for term in _condition_parts(act.kb_conditions)}
            fields = [("手册适用原文", condition) for condition in _declared_conditions(meta, None)
                      if (terms := set(_condition_parts((condition,)))) and terms <= selected]
        else:
            continue
        lines.extend(f"- {label}（{ref}）：{value}" for label, value in fields if isinstance(value, str) and value.strip())
    return lines


def _case_comparison(judgment, ledger, catalog):
    adoption = judgment.kb_adoption
    if not adoption.precedent_matched:
        return [], []
    rows = entries([eid for root in judgment.confirmed_root_causes()
                    for eid in root.evidence_ids + root.confirm_check.all_ids()], ledger)
    positive, archive = [], []
    if adoption.precedent_note:
        target = positive if _verbatim(adoption.precedent_note, rows) else archive
        target.append("- 先例核对：%s" % adoption.precedent_note)
    for ref in adoption.matched_ids():
        entry, hit = _kb_source(ref, ledger, catalog)
        meta = entry.meta if entry else hit or {}
        if (meta.get("conclusion") or (entry.verification if entry else meta.get("verification"))) != "已确认":
            continue
        sections = meta.get("sections") or {}
        fields = sections if isinstance(sections, Mapping) else {}
        title = entry.title if entry else meta.get("title", "")
        observed = (title, fields.get("现场", ""), *kb_policy._parts(meta.get("objects")))
        names = [obj for row in rows if row.source != "env.profile" for obj in row.objects
                 if not re.fullmatch(r"(?:(?:pid|sessionid|会话号?)\s*[=:]?\s*)?\d+", obj, re.I)
                 and _verbatim(obj, (), observed)]
        names.extend(str(s) for s in kb_policy._parts(meta.get("signals")) if s and _verbatim(str(s), rows))
        if names:
            positive.append(f"- 本次与案例 {ref} 共同记录的对象或特征：" + "、".join(dict.fromkeys(names)))
        action = fields.get("处置") or meta.get("action")
        if action:
            positive.append(f"- 旧案处置原文（{ref}，仅指当时的操作）：{action}")
        for label in ("最终验证", "教训", "处置风险"):
            if fields.get(label):
                positive.append(f"- 旧案{label}（{ref}）：{fields[label]}")
        if action and not fields.get("最终验证"):
            positive.append(f"- 案例 {ref} 缺少最终验证记录。")
        for risk in kb_policy._parts(meta.get("anti_patterns")):
            positive.append(f"- 旧案记下的处置禁忌（{ref}）：{risk}")
        archive.extend(f"- 旧案{key}（{ref}）：{value}" for key, value in fields.items()
                       if isinstance(value, str) and value.strip())
    if positive or archive:
        positive.insert(0, "### 历史先例对照\n引用案例时交代当时的做法、结果和规范来由，依原文记载。"
                        "本次应用路径、处置与授权按本次证据说明。")
    return positive, archive


def _partition_timeline(ledger, cited, released=lambda event: False):
    """released:没关联上、但也不进禁提的事件(excluded_named.released_event),两边都不列。"""
    selected = [it for it in ledger.items if it.id in cited]
    related, other = [], []
    for event in ledger.timeline:
        eid = event.get("evidence_id")
        summary = str(event.get("summary") or event.get("event") or "")
        linked = eid in cited if eid else bool(summary and any(summary in it.summary for it in selected))
        description = " ".join(str(v) for v in (event.get("ts"), summary) if v)
        if description and (linked or not released(event)):
            (related if linked else other).append(description)
    return related, other


_QUALIFIED_OBJ = re.compile(r"^[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*$", re.I)
_PID_OBJ = re.compile(r"^(?:pid|sessionid|会话号?|进程号)\s*[=:：]?\s*(\d+)$", re.I)
_SQL_OBJ = re.compile(r"^(?:unique_)?sql_id\s*[=:：]?\s*(-?\d+)$", re.I)


def _active_object_sets(ledger, judgment, cited):
    """汇总已确证根因与所引证据自身的对象别名，避免将其重复写入「正文禁提」。"""
    exact, bare_tables, pids, sqls = set(), set(), set(), set()

    def _add(raw: str) -> None:
        token = str(raw or "").strip().lower()
        if not token:
            return
        exact.add(token)
        if _QUALIFIED_OBJ.fullmatch(token):
            bare_tables.add(token.rsplit(".", 1)[1])
        m = _PID_OBJ.fullmatch(token)
        if m:
            pids.add(m[1])
            exact.update((m[1], f"pid={m[1]}", f"sessionid={m[1]}"))
        elif re.fullmatch(r"-?\d+", token):
            if not token.startswith("-"):
                pids.add(token)
            sqls.add(token)
        sm = _SQL_OBJ.fullmatch(token)
        if sm:
            sqls.add(sm[1])
            exact.update((sm[1], f"sql_id={sm[1]}"))

    for it in ledger.items:
        if it.id in cited:
            for obj in it.objects:
                _add(obj)
    for sql in _running_sqls(ledger, set(pids)):     # 被引用会话正在执行的那条语句,号不进禁提(v1.7.3)
        _add(sql)
    for rc in judgment.confirmed_root_causes():
        for part in re.split(r"[/、，,|]", rc.primary_object or ""):
            _add(part)
    for act in judgment.actions:
        for part in re.split(r"[/、，,|]", act.target or ""):
            _add(part)
    return exact, bare_tables, pids, sqls


_SESSION_IN_TEXT = re.compile(r"(?:pid|sessionid|会话号?|进程号)\s*[=:：]?\s*(\d+)", re.I)


def _running_sqls(ledger, pids):
    """同一条记录里点了某个被引用会话、又带语句号的,这个语句号就是该会话正在执行的那条(按会话取计划时记账对象
    可能只有「会话 N」,语句号记在会话清单等别处)。"""
    out = []
    for it in ledger.items if pids else ():
        own = {m[1] for m in _SESSION_IN_TEXT.finditer(" ".join((*map(str, it.objects), it.summary or "")))}
        if own & pids:
            out.extend(o for o in it.objects if _SQL_OBJ.fullmatch(str(o).strip().lower())
                       or re.fullmatch(r"\d{6,}", str(o).strip()))
    return out


def _is_active_obj(obj: str, exact, bare_tables, pids, sqls) -> bool:
    token = str(obj or "").strip().lower()
    if not token:
        return True
    if token in exact:
        return True
    if _QUALIFIED_OBJ.fullmatch(token):
        return False
    if token in bare_tables:
        return True
    m = _PID_OBJ.fullmatch(token)
    if m and m[1] in pids:
        return True
    sm = _SQL_OBJ.fullmatch(token)
    if sm and sm[1] in sqls:
        return True
    return False


def _named_in(obj, text):
    return bool(re.search(r"(?<![\w.])" + re.escape(str(obj)) + r"(?![\w])", text, re.I))


_SNAP_OBJ = re.compile(r"^快照\s*(\d+)$")


def _cited_name(obj, text):
    """对象在所引实测原文里出现过;「快照 N」在原文里写成「快照 M→N」这类、只剩编号时也算。"""
    snap = _SNAP_OBJ.match(str(obj).strip())
    return _named_in(obj, text) or bool(snap and re.search(r"(?<!\d)%s(?!\d)" % snap[1], text))


_GENERIC_OBJECTS = frozenset({"实例"})   # 泛指整个实例的对象名:素材首句就用到,列进禁提会和正文冲突


def _excluded_brief(ledger, judgment, cited, unrelated_events):
    exact, bare_tables, pids, sqls = _active_object_sets(ledger, judgment, cited)
    # 所引实测原文里点了名的对象(如对照证据里的另一条语句)不能同时列进禁提。
    cited_text = " ".join(it.summary for it in ledger.items if it.id in cited)
    cited_readings = asked.readings(cited_text)     # 局部名不用 readings,免得遮住同名模块
    said = excluded_named.judgment_text(judgment)   # 根因文字与转述的关键事实点了名的实测对象不进禁提(v1.7.3 rc8)

    def free(o):   # 可以列进禁提:不是根因 / 所引证据的对象,不是口径(快照号),也不是复述已引用读数的另一种写法(v1.6.2)
        o = str(o).strip()
        return not (o in _GENERIC_OBJECTS or _is_active_obj(o, exact, bare_tables, pids, sqls) or _cited_name(o, cited_text)
                    or asked.scope_text(o) or asked.restates(o, cited_readings) or excluded_named.named(o, said))
    names, stated = [], asked.stated_sql_ids(ledger.items, cited, free)   # 已有「不要把 SQL N 写成原因」的语句号不再单列
    for it in ledger.items:
        statement = asked.unadopted_statement(it) if it.id not in cited else None
        if it.id in cited or (statement and not free(it.objects[0])):
            continue
        if statement:   # 窗口内语句级实测没被采用:只禁把它写成原因,语句号、表名照常可写
            names.append(statement)
        elif it.objects:
            kept = [o for o in it.objects if free(o) and asked.sql_key(o) not in stated]
            if kept:
                names.append("、".join(kept))
        elif it.summary and free(it.summary):
            names.append(it.summary)
    names.extend(e for e in unrelated_events if free(e))
    # 排除的假设点到用户问到的参数时不进禁提(v1.7.3 rc8):用户问「要不要调大」,回答要能写「不建议调大」
    names.extend(f"已排除 {ex.hypothesis}" for ex in judgment.investigation_trace.excluded
                 if ex.hypothesis and not asked_readings.asks_param(ex.hypothesis, ledger.query_text))
    if not names:
        return []
    return ["- " + n for n in dict.fromkeys(names)]


def root_label(rc, ev_map) -> str:
    """根因的显示标题:标题被校正清空时,依次回退到因果链实测、直接引用实测的摘要和所指对象。"""
    if rc.title:
        return rc.title
    for eid in (*rc.confirm_check.chain_closed_ids, *rc.evidence_ids):
        if eid in ev_map and ev_map[eid].summary:
            return ev_map[eid].summary
    return rc.primary_object or "（未命名的原因）"


def _root_brief(rc, ev_map, instance=""):
    title = root_label(rc, ev_map)
    lines = ["- " + title]
    if rc.primary_object:
        lines.append("  对象=" + degraded.plain_object(rc.primary_object))
    if rc.impact:
        lines.append("  影响=" + rc.impact)
    if rc.app_view and rc.app_view != rc.title:
        lines.append("  应用视角：%s" % rc.app_view)
    if rc.db_mechanism and rc.db_mechanism not in (rc.title, rc.app_view):
        lines.append("  数据库机制：%s" % rc.db_mechanism)
    if rc.mechanism:
        lines.append("  机制与版本/参数展开：%s" % rc.mechanism)
    if rc.evidence_points:
        lines.append("  模型补充数据解读：%s" % "；".join(rc.evidence_points))
    evidence = _format_evidence_detail(rc.evidence_ids + rc.confirm_check.all_ids(), ev_map, instance=instance)
    if evidence:
        lines.extend(["  实测数据（请写入正文并讲清与基线/预期的对比及因果关系）：", *evidence])
    return lines


def _lines_bytes(lines: Sequence[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _completion_room(judgment: StructuredJudgment, ledger: EvidenceLedger, catalog=None) -> int:
    """生产变更补齐的五要素(action_policy.complete)在素材里多占的字节(v1.7.7 P5)。"""
    extra = 0
    for act in judgment.actions:
        done = action_policy.complete(act)
        if done is act:
            continue
        full, raw = (_format_action_brief(a, ledger, catalog=catalog, fill=False) for a in (done, act))
        if ledger.is_inspect:      # 巡检素材写成句子(brief_prose),按句子算
            full, raw = brief_prose.naturalize(full), brief_prose.naturalize(raw)
        extra += max(_lines_bytes(full) - _lines_bytes(raw), 0)
    return extra


def _given_room(judgment: StructuredJudgment, ledger: EvidenceLedger, catalog=None) -> int:
    """v1.7.7 P5 补进素材的字节:生产变更补齐的五要素,加上只写处置方向时那一句回退要求。"""
    room = _completion_room(judgment, ledger, catalog)
    if judgment.status in ("confirmed", "potential") and playbook.direction_only(ledger, judgment):
        room += _lines_bytes([playbook.direction_line(ledger, judgment)])
    return room


RECEIPT_OVERHEAD = 1024      # 回执行里 call、ledger_id、pack_id 与行前缀(估大不估小)
MAX_GIVE_ROUNDS = 4          # 超上限时等待方逐条说明最多重列几次(每次按还超出的字节再让)


def writing_receipt(trusted: Sequence[str], ledger: EvidenceLedger, submitted: Submission) -> dict:
    """GSDB_RENDER_WRITING 回执的字段(diagnose.py _emit_writing 打印的同一份):素材只给摘要,不再抄原文(v1.7.8)。"""
    from .public_answer import render_public_answer
    return writing_receipt_mod.receipt_fields(trusted, ledger_environment(ledger), render_public_answer(submitted))


def _output_bytes(md: str, trusted: Sequence[str], submitted: Submission, ledger: EvidenceLedger) -> int:
    """render 一次的标准输出约多大:素材全文,加上回执(素材摘要、环境与后备正文)。"""
    receipt = writing_receipt(trusted, ledger, submitted)
    return len(md.encode("utf-8")) + writing_receipt_mod.receipt_bytes(receipt) + RECEIPT_OVERHEAD


def status_tail(judgment: StructuredJudgment, ledger: EvidenceLedger) -> str:
    """素材末尾再写一次结论状态(v1.7.8):回包过长被截掉开头时,看得到的那一截里也有它。只用于诊断档的确证 / 潜在根因。"""
    if ledger.is_inspect or judgment.status not in ("confirmed", "potential"):
        return ""
    count = len(judgment.confirmed_root_causes())
    label = POTENTIAL_HEADLINE % count if judgment.status == "potential" else CONFIRMED_HEADLINE % count
    return "结论状态：" + label


def _sample_wording(ledger, judgment, room=0):
    """room:素材里另要腾出的字节(已知缺陷结论,v1.7.3),等待方逐条说明相应少列几条;没有时为 0,与原来逐字相同。"""
    lines = []
    for root in judgment.confirmed_root_causes():
        rows = entries(root.evidence_ids + root.confirm_check.all_ids(), ledger)
        measured_wait = bool(_wait_times(rows))
        for item in rows:
            lines.extend(lock_sample_material(item, measured_wait=measured_wait, room=room))
    return list(dict.fromkeys(lines))


def change_review(ledger, cited=()):
    """仅在本次问题涉及变更时展开已核对的汇总及其采集缺口。"""
    item, missing = change_coverage(ledger)
    if not item:
        item = next((row for row in ledger.items if row.source == "triage.changes" and row.kind == "measured"
                     and row.confirmed), None)
    if not item or (item.id not in cited and not re.search(r"变更|发布|上线|DDL|配置改动", ledger.query_text, re.I)):
        return None, (), ()
    # 历史台账保留汇总文本。维度逐条交给写作者，未知值不补零。
    fields = tuple(part.strip() for part in item.summary.rstrip("。").split("｜") if part.strip())
    return item, fields, missing


CONFIRMED_HEADLINE = "根因已确证（共 %d 个）"
POTENTIAL_HEADLINE = "潜在根因（共 %d 个，尚未确证）"


def _render_confirmed_brief(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    *,
    catalog: Optional[kbcatalog.Catalog] = None,
    corrections=(),
) -> _BriefParts:
    roots: Sequence[RootCause] = judgment.confirmed_root_causes()
    ev_map = ledger.by_id()
    potential = judgment.status == "potential"
    if potential:
        lines = _env_brief_lines(ledger, POTENTIAL_HEADLINE % len(roots))
        lines.extend(["", POTENTIAL_TITLE])
        for n, rc in enumerate(roots, 1):
            lines.extend(_potential_brief(rc, n, ev_map, ledger))
    else:
        lines = _env_brief_lines(ledger, "已确证", headline=CONFIRMED_HEADLINE % len(roots))
        lines.extend(["", "### 已确证核心根因（按影响排序，有几个讲几个）"])
        for rc in roots:
            lines.extend(_root_brief(rc, ev_map, ledger.instance_key))

    if judgment.data_interpretation:
        lines.extend(["", "### 数据解读补充", judgment.data_interpretation])
    if judgment.mechanism_notes:
        lines.extend(["", "### 机制与环境行为补充", judgment.mechanism_notes])

    kb_lines = _format_kb_brief(judgment, ledger, catalog=catalog, corrections=corrections)
    if kb_lines:
        lines.extend(["", "### 知识库依据", *kb_lines])

    if judgment.actions:
        lines.extend(["", "### 建议要素（写成连贯自然段，不要逐项填表）"])
        manual = manual_fallbacks(judgment, ledger, catalog)   # 事务内空闲的根会话:DBA 人工结束的后备,紧跟同一根会话的止血
        single = len(roots) == 1
        for act in sorted(judgment.actions, key=lambda a: _PRIORITY_ORDER.get(a.priority, len(_PRIORITY_ORDER))):
            root = resolve_action_root(act, roots, ledger)
            bound_ids = act.evidence_ids or (root.evidence_ids if root else ())
            lines.extend(_format_action_brief(replace(act, evidence_ids=bound_ids), ledger,
                                               cause_title=_cause_title(root, single), catalog=catalog))
            here, manual = manual_split(act, manual, bound_ids)
            lines.extend(manual_brief(_without_cause(here, single)))
        lines.extend(manual_brief(_without_cause(manual, single)))
    covered = {r.id for a in judgment.actions if (r := resolve_action_root(a, roots, ledger))}
    # 潜在根因下还没有通过的处置(v1.7.2 rc8):不写「没有通过」(会被改写成「未通过校验」照搬给用户),只说还没有能确定的处置
    uncovered = ("还没有能确定的处置。回答里写处置方向（谁来做、做什么、代价、回退、复验）和不依赖确证的防复发做法，用「建议先……」「可以考虑……」的口气。"
                 if potential else "本次没有能落地的处置建议，需要人工判断。")
    for n, root in enumerate(roots):
        if root.id not in covered:
            # 排在主因之后的潜在根因(v1.7.7):只写取证与防复发,复合题各管一件事的照旧
            text = SECONDARY_UNCOVERED if potential and n and not ledger.compound_leads else uncovered
            lines.append(f"- {root.title or degraded.plain_object(root.primary_object)}：{text}")

    root_evidence = {eid for rc in roots for eid in root_ids(rc)}
    cited = root_evidence | {eid for act in judgment.actions for eid in act.evidence_ids}
    cited.update(judgment.kb_adoption.rejected_precedent_evidence_ids)
    cited.update(defect_claim.evidence_ids(judgment))      # 已知缺陷的鉴别读数(v1.7.3):列进依据,不落进禁提
    cited.update(playbook.cited_ids(ledger))      # 领域要点点了编号的参数读数(v1.7.2 rc9):列进依据,不落进禁提
    additional = [it.id for it in ledger.items if it.id in cited - root_evidence]
    if additional:
        lines.extend(["", "### 建议的补充实测依据", *_format_evidence_detail(additional, ev_map, instance=ledger.instance_key)])
    # 「读数与出处的口径」一节放在这里,各项口径按此刻所引的读数算;出处那一句要等后面各节都列完、按素材实际列出的读数定
    # (v1.7.8),所以整节最后再插回这个位置
    readings_at, readings_cited = len(lines), frozenset(cited)
    reset, reset_ids = readings.stats_reset(ledger.items)
    counters = any(readings.uses_instance_reset(it, reset) for it in ledger.items if it.id in cited)
    if counters:          # 注记用到的起算时刻是读数口径的一部分,不能列进禁提(v1.7.2 rc7;语句统计这类不用它,照旧)
        cited.update(reset_ids)
    coverage, fields, missing = change_review(ledger, cited)
    if coverage:
        cited.add(coverage.id)
        lines.extend(["", "### 变更核查范围", *("- " + part for part in fields),
                      *(["- 仍待核对=" + "、".join(missing)] if missing else []),
                      "- 变更计数的含义=窗口内活动；与本次根因的联系需另有直接证据"])
    attribution, change_ids, changed = asked.change_attribution(ledger, roots, potential)
    symptoms, mix_ids = asked.symptom_lines(ledger, cited)
    grain, grain_ids = asked.grain_lines(ledger, cited)
    outside, outside_ids = asked.outside_db_lines(ledger, roots, cited)   # 根因在库外:库内变更读数是排除依据
    cited.update(change_ids | mix_ids | grain_ids | outside_ids)
    timeouts, timeout_ids = idle_timeouts.timeout_lines(ledger, judgment, cited)   # 根因涉及事务内空闲:超时现值写进正文(v1.7.2 rc9)
    cited.update(timeout_ids)
    named, named_ids = asked_readings.asked_lines(ledger, cited)   # 用户点名问到、根因读数没涉及的(v1.7.2 rc9):写进正文,不进禁提
    # 与根因同一对象或同一现象、讲清机制的读数(v1.7.3 rc5):估算与实际的偏差、通用计划倾斜、作业 / 自治事务等,写进正文
    keys, key_ids = key_readings.key_lines(ledger, judgment, cited | named_ids)
    named_ids = named_ids | key_ids
    # 已核实实测明细表(仅诊断档):逐次执行表、关键算子表、Top N SQL 排行表,释放其 ID(含算子上的表对象)不进正文禁提
    table_lines, table_ids = report_sections.build_sections(ledger, judgment, cited | named_ids)
    named_ids = named_ids | table_ids
    lines.extend(attribution + asked.change_notes(ledger, roots) + param_rollback.rollback_lines(judgment, ledger) + symptoms + grain + outside
                 + timeouts + named + keys + table_lines + asked.sub_question_lines(ledger.query_text, potential))
    lines[readings_at:readings_at] = _readings_section(ledger, readings_cited, judgment, listed_ids=cited | named_ids)
    # 被判断点了名、或同一对象同一时刻已在所引读数里的时间线事件,不进禁提(v1.7.3 rc8)
    quoted = [it for it in ledger.items if it.id in cited | named_ids]
    said = excluded_named.judgment_text(judgment)
    related, other = _partition_timeline(
        ledger, cited, released=lambda event: excluded_named.released_event(event, quoted, said))
    other = [e for e in other if not any(name in e for name in changed)]      # 变更归因核对已点名的 DDL 不进禁提
    if counters:
        other = [e for e in other if reset[:16] not in e]
    if related:
        lines.extend(["", "### 与根因相关的时间线", *("- " + v for v in related)])
    instructions = (_potential_instructions(judgment) if potential
                    else _confirmed_instructions(judgment, _confirmed_by_breakdown(ledger, judgment), ledger.query_text))
    if not potential:      # 按持久状态确认的结论用确认语气,形成时刻另写待核(v1.7.7 B;没有持久状态时为空)
        instructions = [*instructions[:1], *persistent_state.writing_rules(ledger, judgment), *instructions[1:]]
    if table_lines:
        instructions.append(report_sections.TABLE_RULE)
    return lines, _excluded_brief(ledger, judgment, cited | named_ids, other), _with_row_rule(instructions, ledger)


def _cause_title(root: Optional[RootCause], single: bool) -> str:
    """处置的「针对根因」:只有一个根因时每条处置都针对它,不再逐条写(v1.7.3,素材字节预算);多个根因时照写标题。"""
    return (root.title or root.primary_object) if root and not single else ""


def _without_cause(options: Sequence[Mapping], single: bool) -> List[Mapping]:
    """人工结束的后备条目:只有一个根因时同样不写「针对根因」(返回新字典,不改原条目)。"""
    return [dict(o, cause="") for o in options] if single else list(options)


def _with_row_rule(instructions: List[str], ledger: EvidenceLedger) -> List[str]:
    """台账里有白名单读数时,在 GROUNDING_RULE 后面紧跟 WL_ROW_RULE(返回新列表);否则原样返回。"""
    if GROUNDING_RULE not in instructions or not any(readings.is_wl(it) for it in ledger.items):
        return instructions
    at = instructions.index(GROUNDING_RULE) + 1
    return [*instructions[:at], WL_ROW_RULE, *instructions[at:]]


def _confirmed_chain_ids(judgment: StructuredJudgment) -> Set[str]:
    """已确证根因因果闭环引用的条目编号;潜在根因时为空。"""
    if judgment.status != "confirmed":
        return set()
    return {eid for rc in judgment.confirmed_root_causes() for eid in rc.confirm_check.chain_closed_ids}


def _confirmed_by_breakdown(ledger: EvidenceLedger, judgment: StructuredJudgment) -> bool:
    """已确证根因的因果闭环引用了分项悬殊的白名单读数(readings.separates)。"""
    ids = _confirmed_chain_ids(judgment)
    return any(readings.separates(it) for it in ledger.items if it.id in ids)


def _readings_section(ledger: EvidenceLedger, cited, judgment: StructuredJudgment, listed_ids=None) -> List[str]:
    """「读数与出处的口径」一节(v1.7.2 rc7):分项对比、同一读数的多个时刻、只列了前几行、只有名字的定时作业、
    本轮执行过的白名单条目、知识库出处只写素材列出的。listed_ids:素材最终列出的全部读数编号(v1.7.8),出处只点
    其中有读数的白名单条目。"""
    rows = [it for it in ledger.items if it.id in cited]
    listed = None if listed_ids is None else [it for it in ledger.items if it.id in listed_ids]
    involved = bool(ledger.wl_proposals or ledger.wl_blocked or readings.executed_entries(ledger.items))
    texts = [it.summary for it in rows] + list(judgment.facts)
    adoption = judgment.kb_adoption       # 模型本轮另用 kb.py 查到并采纳的条目只在判断里,首诊的 kb_hits 里没有
    kb_cited = bool(adoption.adopted_rule_ids or adoption.matched_ids() or judgment.investigation_trace.kb_hits
                    or any(act.kb_ref_id for act in judgment.actions))
    return readings.section_lines(rows, ledger.items, involved, texts=texts, kb_hits=ledger.kb_hits, kb_cited=kb_cited,
                                  confirmed_ids=_confirmed_chain_ids(judgment), listed=listed, facts=judgment.facts)


# 潜在根因离「已确认」还差的实测(v1.7.2 rc7):用写作者能直接讲给用户的话,不用证据门四条件的名称
# (「存在性、时间吻合、量级贡献、因果闭环」曾被原样抄进正文)。
# 小标题逐字不改:下游的数字出处核对按这行原文认潜在根因块(改了会认不出块里的实测行);确定程度靠写作要求里的 CERTAINTY_RULE
POTENTIAL_TITLE = "### 潜在根因（按可能性排序，最多 3 个；白名单脚本取到的证据还不足以确证）"
GAPS_TITLE = "  要说成已确认还差的实测（用自己的话讲）："
_CONDITION_LABELS = missing_text.CONDITION_LABELS


def confirm_gaps(rc: RootCause, ledger: EvidenceLedger) -> List[str]:
    """潜在根因离确证还差哪几条:没填或没有真实实测支撑的确证条件,外加四条件核对给出的缺口说明。"""
    measured = set(ledger.measured_confirmed_ids())
    gaps = ["缺%s" % label for key, label in _CONDITION_LABELS
            if not measured.intersection(getattr(rc.confirm_check, key))]
    if not gaps:     # 退回原话里写给提交者的内部用语不进素材(public_gaps,v1.7.3 rc9)
        gaps = [public_gaps.public(detail) for _, detail in proof_errors(rc, ledger)]
    return list(dict.fromkeys(gap for gap in gaps if gap))[:4]


def _potential_brief(rc, index, ev_map, ledger):
    lines = _root_brief(rc, ev_map, ledger.instance_key)
    lines[0] = "%d. %s" % (index, lines[0][2:])
    if rc.missing:
        lines.append("  还差什么才能确证（提交者）：%s" % rc.missing)
    gaps = confirm_gaps(rc, ledger)
    if gaps:
        lines.append(GAPS_TITLE + "；".join(gaps))
    return lines


def _potential_instructions(judgment):
    lines = ["### 写作要求（不要照抄本素材）"]
    lines.append("- 骨架：`**潜在根因**` 独占一行作小标题，开头一句交代确定程度；再按可能性每个潜在根因写成一条顶层编号条目"
                 "（1. 2. 3.，最多 3 条），条目里用连贯的话点名对象、讲清实测依据和还差哪项证据，不拆成「实测依据：」「还差：」"
                 "「配置依据：」这类标签子项。块后另起一行接独占一行的小标题（**止血（P0）** / **处置建议（P1）** / **处置方向** / "
                 "**下一步**），「可能是 / 疑似」只许出现在潜在根因块里。")
    lines.append(CERTAINTY_RULE)
    priorities = sorted({act.priority for act in judgment.actions if act.priority in _PRIORITY_ORDER},
                        key=_PRIORITY_ORDER.get)
    if priorities:
        lines.append("- 处置：本次通过的处置优先级为 %s，用 **止血（P0）** / **处置建议（P1）** 写，说明针对哪一个潜在根因、"
                     "做完看什么既能验证效果也能顺带确认或排除这个原因；审批、执行人和风险只用上面有依据的要素。" % "、".join(priorities))
    else:
        lines.append("- 处置：还没有能确定的处置建议，不写 P0/P1 编号；但不能只写取证 —— 先用 **处置方向** 写可能性最高的那个潜在根因"
                     "该怎么处理、由谁执行（DBA / 运维 / 应用方，按对象归属）、做完看什么：方向已由实测指明的直接写，还分不开的写成"
                     "「若确认是……」的附条件方向；再用 **下一步** 给出最能区分这几个潜在根因的一项取证。")
    lines.extend([DISPOSAL_RULE, *_order_rule(judgment), ALL_ASKED_RULE, GROUNDING_RULE, WORDING_RULE])
    lines.append("- 口吻与禁区：像资深 DBA 跟同事讲明白，块内称「潜在根因」、不写「根因是」；严禁%s这类短词加冒号起句的逐项标签；不超出上面列出的"
                 "潜在根因（最多 3 个），不写没有实测依据的原因，不提与本次问题无关的发现或全景表，不写系统 SQL（如 pg_terminate_backend / "
                 "pg_* / gs_*），不用「候选原因」「可能原因1 / 可能原因一」「可能有以下」「以下几种可能」这类候选列表措辞。" % _LABELS)
    lines.append(_REPORTED_AND_EXCLUDED)
    if judgment.followup_prompt:
        followup = re.sub(r"[，,]?\s*(?:大约|约需|预计|约)\s*\d+(?:\.\d+)?\s*(?:分钟|秒)", "", judgment.followup_prompt)
        lines.append("- 可选收尾引导：%s" % followup)
    return lines


def _order_rule(judgment) -> List[str]:
    """同一根因挂了两条及以上处置、其中有对具体对象的维护操作时,要求按列出的先后写「先……，再……」(v1.7.3);
    否则为空,写作要求与之前逐字一致。"""
    roots = judgment.confirmed_root_causes()
    by_id = {rc.id: rc.id for rc in roots if rc.id}
    single = roots[0].id if len(roots) == 1 else None
    return ([action_writing.ORDER_RULE]
            if action_writing.needs_order_rule(judgment.actions, lambda a: by_id.get(a.root_cause_id) or single) else [])


# 审批与执行人的配对(v1.7.2 rc9):原来「每项审批只适用于这一动作、执行人和目标」是一句陈述,被改写成
# 「三者的审批只适用于各自的动作、执行人和目标」照搬进正文;改成写法上的要求
APPROVAL_PAIRING = "本次通过的处置优先级为 %s。审批和执行人照建议要素逐项配对写，不挪到另一项上。"


def _confirmed_instructions(judgment, by_breakdown=False, query_text=""):
    """by_breakdown:因果闭环是分项对比(_confirmed_by_breakdown),加一句确定程度的写法;问的又是总体主因时
    再加「累计主次已确认」与「单次对应待核」两句(v1.7.7 P3);否则与之前逐字一致。"""
    lines = []
    lines.append("### 写作要求（不要照抄本素材）")
    if by_breakdown:
        lines.append(CONFIRMED_CERTAINTY_RULE)
        lines.extend(cumulative_scope.writing_rules(query_text, by_breakdown))
    priorities = sorted({act.priority for act in judgment.actions if act.priority in _PRIORITY_ORDER},
                        key=_PRIORITY_ORDER.get)
    lines.append("逐个根因交代实际通过的建议。同一根因有止血和根治时，两者都写清。")
    if priorities:
        lines.append(APPROVAL_PAIRING % "、".join(priorities))
    lines.extend([DISPOSAL_RULE, *_order_rule(judgment), ALL_ASKED_RULE, GROUNDING_RULE, WORDING_RULE])
    lines.append("- 口吻：像资深 DBA 跟同事讲明白，每块内写连贯的自然段落；严禁出现%s这类短词加冒号起句的逐项标签。" % _LABELS)
    lines.append("- 内容：把上面实测数字、基线/预期对比、因果链与机制讲透；按通过的建议顺序写，理由、复查和风险仅使用上面有依据的要素。数字多需对比可用小表，合法维护语句用代码块。")
    lines.append("- 严禁：不写未确证猜测（「可能是」/候选列表）；排除项留给「看排查过程」，不提与本次问题无关的其他发现或全景表；严禁写系统 SQL（如 pg_terminate_backend / pg_* / gs_*）。")
    lines.append(_REPORTED_AND_EXCLUDED)
    if judgment.followup_prompt:
        followup = re.sub(r"[，,]?\s*(?:大约|约需|预计|约)\s*\d+(?:\.\d+)?\s*(?:分钟|秒)", "", judgment.followup_prompt)
        lines.append("- 可选收尾引导：%s" % followup)
    return lines


def _render_db_normal_brief(ledger: EvidenceLedger, judgment: StructuredJudgment) -> _BriefParts:
    dn = judgment.db_normal
    lines = _env_brief_lines(ledger, "数据库侧正常")
    lines.append("")
    lines.append("### 核对事实")
    if dn and dn.summary:
        lines.append("- 结论：%s" % dn.summary)
    if dn and dn.key_metrics:
        lines.append("- 关键实测指标：%s" % "；".join(dn.key_metrics))
    measured = [it for it in ledger.items if it.kind == "measured" and it.confirmed]
    if measured:
        lines.append("- 台账实测数据：")
        for it in measured[:5]:
            lines.extend(_format_evidence_detail([it.id], ledger.by_id(), instance=ledger.instance_key))
    if dn and dn.handoff_direction:
        lines.append("- 建议排查方向：%s" % dn.handoff_direction)
    return lines, [], ["### 写作要求", "- 用 **结论** 和 **建议** 轻量小标题（自然段落）写清「不是数据库的问题」、用上面的实测数字与耗时对比证明数据库侧正常；仅在有据时写明下一步；禁止编造数据库侧 P0/P1 动作或无关发现。"]


def _render_inconclusive_brief(ledger: EvidenceLedger, judgment: StructuredJudgment) -> _BriefParts:
    inc = judgment.inconclusive
    lines = _env_brief_lines(ledger, "还不能确定根因")
    lines.append("")
    lines.append("### 核对事实")
    if inc:
        for label, value in (("已确认到哪一步", inc.confirmed_so_far), ("还缺的证据", inc.missing_evidence),
                             ("下一步", inc.next_step)):
            if value:
                lines.append(f"- {label}：{value}")
    shown = ledger.measured_confirmed_ids()[:5]
    lines.extend(_format_evidence_detail(shown, ledger.by_id(), instance=ledger.instance_key))
    for limit in closing_facts.session_limits(ledger):
        if limit.id not in shown:
            lines.append(f"- [{limit.id}] {limit.text}")
    table_lines, _table_ids = report_sections.build_sections(ledger, judgment, set(shown))
    if table_lines:
        lines.extend(table_lines)
    instructions = [
        "### 写作要求",
        "- 用 **结论** 和 **下一步** 轻量小标题自然说清「现在还不能确定根因」，仅采用已核对的事实和已提交的取证方向；严禁猜列「可能是 A、可能是 B」候选原因，严禁输出 P0/P1 处置。",
        *([INCONCLUSIVE_STATEMENT_RULE, INCONCLUSIVE_PROPOSAL_RULE, DISPOSAL_RULE, action_defaults.DIRECTION_RULE]
          if ledger.wl_proposals else []),
        ALL_ASKED_RULE,
    ]
    if table_lines:
        instructions.append(report_sections.TABLE_RULE)
    seeds = tpotential.anomalies(ledger.items)
    if seeds:
        instructions.append(
            "- 台账里已有带对象的实测异常（%s）：有实测依据的方向改交 potential —— 不要按「还不能确定」写，"
            "改交 status=potential 重新 render，1–3 个潜在根因各引实测编号，missing 写还差什么。"
            % "、".join("%s %s" % (ev.id, ev.objects[0]) for ev in seeds))
    if _has_unflushed_asp_gap(ledger):
        instructions.append(
            "- 历史回看缺证要求：正文须明确说清「回看不了」及主因（活跃会话样本还在内存里、尚未落进 gs_asp 历史表，且生产环境禁止查询 ASP 内存视图），切勿把实例重启或数据可信度提醒写成回看不了的主因；将「下一步」里列出的替代排查路径全部交代清楚。"
        )
    elif _has_lock_history_coverage(ledger):
        instructions.append(
            "- 历史回看缺证要求：正文须明确说清「回看不了」及上述缺证原因，并将「下一步」里列出的替代排查路径全部交代清楚。"
        )
    return lines, [], instructions


def _healthy_facts(ledger, judgment, ev_map):
    lines = _env_brief_lines(ledger, "巡检无待处理异常")
    lines.append("")
    lines.append("### 核对事实")
    lines.append("- 本次巡检未报告待处理异常。")
    measured = [it for it in ledger.items if it.kind == "measured" and it.confirmed]
    if measured:
        for it in measured[:6]:
            lines.extend(_format_evidence_detail([it.id], ev_map, instance=ledger.instance_key))
    if judgment.observations:
        lines.append("")
        lines.append("### 可留意但不用处理的观察项")
        for obs in judgment.observations[:5]:
            note = ("（%s）" % obs.note) if obs.note else ""
            lines.append("- %s：%s%s" % (obs.metric, obs.value, note))
    return lines, [], ["### 写作要求", "- 巡检无问题时可以不用小标题，用两三段自然的话交代环境、报出关键健康数字，若有观察项一句带过即可；不铺全景表，不提已豁免项。"]



def _render_health_brief(
    ledger: EvidenceLedger,
    judgment: StructuredJudgment,
    *,
    catalog: Optional[kbcatalog.Catalog] = None,
) -> _BriefParts:
    ev_map = ledger.by_id()
    if judgment.status == "healthy":
        return _healthy_facts(ledger, judgment, ev_map)

    lines = _env_brief_lines(ledger, "巡检发现 %d 项待处理异常" % len(judgment.health_issues))
    lines.append("")
    lines.append("### 待处理异常（按严重程度排序）")
    ordered_issues = sorted(judgment.health_issues, key=lambda i: _PRIORITY_ORDER.get(i.severity, 9))
    for hi in ordered_issues:
        parts = [p for p in (hi.title, ("影响：" + hi.impact) if hi.impact else "",
                              ("建议：" + hi.action) if hi.action else "") if p]
        lines.append("- [%s] %s" % (hi.severity, " ｜ ".join(parts)))
        lines.extend(_format_evidence_detail(hi.evidence_ids, ev_map, instance=ledger.instance_key))
    if judgment.actions:
        lines.append("")
        lines.append("### 建议要素")
        for act in judgment.actions:
            lines.extend(_format_action_brief(act, ledger, catalog=catalog))
        cited = {eid for issue in judgment.health_issues for eid in issue.evidence_ids}
        additional = [eid for act in judgment.actions for eid in act.evidence_ids if eid not in cited]
        if additional:
            lines.extend(["### 建议的补充实测依据", *_format_evidence_detail(additional, ev_map, instance=ledger.instance_key)])
    if judgment.observations:
        lines.append("")
        lines.append("### 观察项（最多 5 条）")
        for obs in judgment.observations[:5]:
            note = ("（%s）" % obs.note) if obs.note else ""
            lines.append("- %s：%s%s" % (obs.metric, obs.value, note))
    return lines, [], ["### 写作要求", "- 用轻量小标题（如 **核心异常**、**处置建议**、**可留意项**）自然分段写清每个异常的实测数据、影响与处理要点，不要逐项填表、不要铺满全景清单、不要报已豁免项；严禁系统 SQL。"]


def render_writing_views(
    ledger: EvidenceLedger,
    judgment: Union[StructuredJudgment, Submission],
    *,
    catalog: Optional[kbcatalog.Catalog] = None,
    corrections=None,
) -> tuple[str, list[str]]:
    """同一已校验输入生成完整回包和其中可直接交给写作者的两段连续原文。"""
    if isinstance(judgment, Submission):
        if judgment.ledger != ledger:
            error = GateViolation("ledger", "gate2.ledger", "提交对应另一份证据台账")
            return render_degraded_inconclusive(ledger, (error,)), []
        submitted, catalog = judgment, judgment.catalog
    else:
        submitted = prepare_submission(ledger, judgment, catalog=catalog)
    if not submitted.result.ok:
        return render_degraded_inconclusive(ledger, submitted.result.violations), []
    sys.audit("gsdb.kb.decision", submitted.judgment.kb_adoption, ledger.kb_hits)
    judgment = submitted.judgment
    # 首诊变更汇总里「未取数」、本轮已补取到的分项按补取的写(v1.7.8);证据门已按原台账核对过
    ledger = change_refresh.refreshed(ledger)
    if judgment.status in ("confirmed", "potential"):
        facts, excluded, instructions = _render_confirmed_brief(ledger, judgment, catalog=catalog,
                                                                corrections=(*submitted.corrections, *(corrections or ())))
    elif judgment.status == "db_normal":
        facts, excluded, instructions = _render_db_normal_brief(ledger, judgment)
    elif judgment.status == "inconclusive":
        facts, excluded, instructions = _render_inconclusive_brief(ledger, judgment)
    else:
        facts, excluded, instructions = _render_health_brief(ledger, judgment, catalog=catalog)
    if judgment.status not in ("confirmed", "potential"):
        facts.extend(_format_kb_brief(judgment, ledger, catalog=catalog,
                                      corrections=(*submitted.corrections, *(corrections or ()))))
    comparison, history = _case_comparison(judgment, ledger, catalog)
    if comparison:
        facts.extend(["", *comparison])
    facts.extend(reading_scope.section(ledger, cited_ids(judgment)))   # 窗口长短不同的同类读数不直接比较(v1.7.7 P4d)
    if judgment.status in ("confirmed", "potential") and not ledger.is_inspect:
        cited = cited_ids(judgment)
        selected = closing_facts.select_facts(ledger, cited=cited, primary=primary_objects(judgment))
        # 不扩大已校验的引用范围。把获准引用的关键数值紧靠写作任务放置。
        facts.extend(f"- [{r.id}] {r.text}" for r in selected if r.id in cited)
        follow = dict.fromkeys(r.next_step for r in selected if r.id in cited and r.next_step)
        instructions.extend("按已核实证据说明处置条件与复验：" + step for step in list(follow)[:2])
    supplement = login_context.supplement(ledger, set(re.findall(r"\[(E\d+)\]", "\n".join(facts))))
    if supplement:
        facts.append("- " + supplement)
    facts.extend(relayed_facts.brief_lines(judgment.facts))
    edits = dict.fromkeys((*submitted.corrections, *(corrections or ())))
    audit = _audit_lines(inspect_writing.keep_excluded(ledger, excluded, judgment), edits)   # 素材列出的依据不进禁提
    notes = [a.note for a in judgment.actions if a.candidate_id and a.note]
    if notes:
        audit.extend(["", "### 提交者的补充说明（留供查证）", *("- " + json.dumps(n, ensure_ascii=False) for n in notes)])
    archive = ["", "### 旧案原文（保留供查证）", *history] if history else []
    room = defect_writing.material_bytes(judgment, ledger, catalog)
    waiter_from = len(instructions)
    instructions.extend(_sample_wording(ledger, judgment, room))
    waiters = slice(waiter_from, len(instructions))
    instructions.extend(relayed_facts.rules(judgment))
    instructions.extend(defect_writing.writing_rules(judgment))   # 归因了已知缺陷时的写法(v1.7.3),没归因为空
    if ledger.is_inspect:   # 巡检档的五处写作微调(v1.7.0);诊断台账不经过这里
        facts.extend(inspect_writing.fact_lines(ledger, judgment))
        instructions.extend(inspect_writing.instructions(ledger, judgment))
        visible = set(re.findall(r"\[(E[0-9]+)\]", "\n".join(facts)))
        instructions.extend(inspect_writing.focus_lines(ledger, visible))
        from ..inspect.fact_sequence import timeline_facts
        time_rows = timeline_facts(ledger, judgment, visible=visible)
        if time_rows:
            facts.extend(["", "### 时序核对（已核实读数，时间相邻不能证明因果）", *("- " + r.text for r in time_rows)])
            instructions.append("按时序核对已取得的字段，勿写成缺失。分开写告警起止、恢复时刻、曲线末值和下次作业复发条件。应用分钟均值与语句时段均值不能计算包含关系或占比。保留原读数精度，区分估算行数与实测行数。")
            timeline = " ".join(r.text for r in time_rows)
            if re.search(r"work_mem|落盘|临时文件", timeline):
                instructions.append("按变更前、变更当小时和后续窗口分别核对单次耗时和溢出量。用快照起止时间标注均值，勿用结束小时标注起点。整窗均值不能代替分段均值。节点或库的溢出量不能归给单条语句。调整前评估并发内存及回退条件。")
            if re.search(r"计划|统计信息", timeline):
                instructions.append("按装载、统计收集、计划变化的先后复核估算与实际行数。区分已查实的时间与未核实的触发阈值。")
        facts[:], instructions[:] = brief_prose.naturalize(facts), brief_prose.rules(instructions)   # 字段写成句子
    if ledger_environment(ledger):
        instructions.append("第一句话带出素材首项的实例与环境，可和结论合写；全文只交代这一次，后文不再写「本次核对的是……」。")
    instructions.append("取证已结束，直接用自己的话讲给用户。把同一处置的审批、执行人、实施方式、风险和复查融入做法；"
                        "保留实测数字、条件与知识出处。只输出正文。")
    sys.audit("gsdb.answer.facts", "ledger", ledger.items)
    sys.audit("gsdb.answer.facts", "writing", tuple(dict.fromkeys(re.findall(r"\[(E\d+)\]", "\n".join(facts)))))
    instructions.append("先回答用户要做的决定。按问题分短段，同一组读数和同一个缺口各讲一次。已查到的状态不要再写成未查，复发条件单独说明。")
    proposals = wl_proposals.material_section(ledger)     # 本轮白名单申请(v1.7.1):SQL 原样,不过 metric_text
    if proposals:
        instructions.extend([wl_proposals.MATERIAL_RULE, wl_proposals.CITE_RULE])
        instructions.extend(wl_proposals.precheck_rules(ledger))     # 预检没通过的如实交代(v1.7.2 rc7)
    instructions.extend(asked.act_request_rules(ledger.query_text))   # 用户要直接动手:说明只读、写清由谁怎么做(rc7)
    instructions.extend(playbook.rules(ledger))     # 处置有固定套路的现象:领域写作要点(v1.7.2 rc8,认不出时为空)
    if judgment.status in ("confirmed", "potential"):     # 按根因与处置认出的固定套路(v1.7.2 rc9,认不出时为空)
        instructions.extend(playbook.disposal_rules(ledger, judgment, _submitted_roots(edits)))
    blocked = wl_proposals.blocked_section(ledger)        # 不予执行的现成条目(v1.7.2):回答里如实说明有这条、为什么不执行
    if blocked:
        instructions.append(wl_proposals.BLOCKED_RULE)
    extra = [part for part in (blocked, proposals) if part]
    tail = status_tail(judgment, ledger)          # 素材末尾再写一次结论状态(v1.7.8),只在回包里,不进写作素材

    def views():
        trusted = [metric_text("\n".join(part).strip()) for part in (facts, instructions)] + extra
        notes = audit + archive
        audit_text = metric_text("\n".join(notes)) if notes else ""        # 没有禁提、也没有留查的内容:整段不出
        return "\n\n".join(part for part in (trusted[0], audit_text, *trusted[1:], tail) if part) + "\n", trusted

    md, trusted = views()
    # 按实际渲染结果判断(v1.7.7):整份输出超上限时,不论多出来的是哪一段(补齐的回退等五要素、人工后备的回退、
    # 写满的数据解读……),都由等待方逐条说明让位。回执不再抄素材(v1.7.8),逐条说明只占一份,按还超出的字节让
    # (第一次至少让出补齐五要素的那么多);还超就按剩下的再让,等待方已让无可让时停。不超时与原来逐字相同。
    # 上限 STDOUT_BUDGET_BYTES 不放宽,回退、五要素这些素材段本身不截。
    give, floor = room, _given_room(judgment, ledger, catalog)
    for _ in range(MAX_GIVE_ROUNDS):
        over = _output_bytes(md, trusted, submitted, ledger) - STDOUT_BUDGET_BYTES
        if over <= 0:
            break
        give, floor = give + max(over, floor), 0
        lines = _sample_wording(ledger, judgment, give)
        if lines == instructions[waiters]:
            break
        instructions[waiters] = lines
        waiters = slice(waiters.start, waiters.start + len(lines))
        md, trusted = views()
    # 还超(v1.7.8):先去掉留查用的旧案原文(不进写作素材),再把计划全文的条件明细行去掉、只留计划节点
    if archive and _output_bytes(md, trusted, submitted, ledger) > STDOUT_BUDGET_BYTES:
        archive = []
        md, trusted = views()
    if _output_bytes(md, trusted, submitted, ledger) > STDOUT_BUDGET_BYTES:
        facts = [writing_receipt_mod.plan_outline(line) for line in facts]
        md, trusted = views()
    return md, trusted


_ROOT_WORDING = re.compile(r"^root_causes\[\d+\]\.(?:title|db_mechanism|mechanism)$")


def _submitted_roots(edits) -> str:
    """证据门改写前的根因原文(标题、机制):维护对象只在原文里点到时,也要提示写出维护语句(v1.7.3)。"""
    return "\n".join(str(c.original) for c in edits if _ROOT_WORDING.match(c.field or "") and c.original)


def _audit_lines(excluded, edits):
    omitted = [c for c in edits if c.original and c.original not in ("null", "[]", "{}")]
    if not excluded and not omitted:
        return []                                  # 条目为空时不打出空的禁提标题
    lines = ["### 正文禁提的无关、未采用或已排除项", *excluded]
    if omitted:
        lines.extend(["", "以下提交原文未作为写作依据。不要照写这些说法，其中的读数以上方实测为准。只引用上方实测、知识原文和有依据的建议。"])
        lines.extend(audit_text.audit_line(c.field, c.original, c.reason) for c in omitted)   # 原文是 JSON 时不照抄(v1.7.3 rc9)
    return lines


def render_writing_brief(ledger: EvidenceLedger, judgment: Union[StructuredJudgment, Submission], *,
                         catalog: Optional[kbcatalog.Catalog] = None, corrections=None) -> str:
    """给诊断和审计保留完整写作回包。"""
    return render_writing_views(ledger, judgment, catalog=catalog, corrections=corrections)[0]


# 向后兼容函数名：证据门改定位后 render_judgment 直接返回写作素材
render_judgment = render_writing_brief


def _requested_plan_observation(question, measured):
    """只报告题中原查询的计划形状，保留估算或实际的来源，不把计划代价当成慢因。"""
    sql = explicit_select(question).rstrip(";").strip()
    if not sql:
        return ""
    matched = []
    for row in measured:
        if row.source != "sqltune.plan" or row.metric != "observed_plan":
            continue
        prefix = "本次语句 " + sql
        if not row.summary.startswith(prefix):
            continue
        details = row.summary[len(prefix):].lstrip().removeprefix(";").lstrip()
        label, separator, text = details.partition("：")
        if not separator or label not in ("。估算执行计划", "。实际执行计划"):
            continue
        plan = text.partition("。已核对索引目录")[0]
        names = {"sort": "排序", "seq scan": "顺序扫描", "cstore scan": "列存扫描"}
        nodes = re.findall(r"^\s*(?:->\s*)?(Sort|Seq Scan|CStore Scan)(?=\s+(?:on\b|\())", plan, re.M | re.I)
        steps = "、".join(dict.fromkeys(names[node.lower()] for node in nodes))
        kind = "估算计划" if label == "。估算执行计划" else "实际执行计划"
        matched.append("这条查询的%s列有%s" % (kind, steps) if steps else "")
    return matched[0] if len(matched) == 1 else ""


def _asked_now(ledger) -> bool:
    """问的是此刻(评估时段是当前采样、问题不是问过去)。"""
    current_window = all(str(ledger.eval_window.get(key) or "now").lower() == "now" for key in ("begin", "end"))
    return bool(ledger.query_text) and current_window and not historical_question(ledger.query_text)


def _live_clues(ledger, measured):
    """问的是此刻时降级正文用的线索素材:(首诊候选, 只有一条锁链时的当前阻塞采样, 所问语句的计划形状);
    不是此刻的问题时都为空(候选与阻塞采样都只说明此刻)。"""
    if not (measured and _asked_now(ledger)):
        return [], "", ""
    groups = candidate_causes(measured, query_text=ledger.query_text, eval_window=ledger.eval_window,
                              topics=ledger.topics)
    selected = {group["candidate_id"] for group in groups}
    chains = [it for it in measured if it.id in selected and it.source == "triage.lock_chain"
              and it.metric == "root_waiters" and isinstance(it.value, (int, float))
              and it.value > 0 and it.objects]
    lock = chains[0].summary.partition("，持锁方语句")[0].strip() if len(chains) == 1 else ""
    return groups, lock, _requested_plan_observation(ledger.query_text, measured)


def cited_ids(judgment) -> tuple:
    """判断里根因所引的实测编号(直接引用在前、确证条件在后,去重、保持顺序);不是判断或没有根因时为空。"""
    roots = judgment.confirmed_root_causes() if isinstance(judgment, StructuredJudgment) else ()
    return tuple(dict.fromkeys(eid for rc in roots for eid in (*rc.evidence_ids, *rc.confirm_check.all_ids())))


def primary_objects(judgment) -> tuple:
    """判断里各根因的 primary_object(多个对象按「/、，,|」拆开,去重、保持顺序);收口时线索先取它们的读数(v1.7.3 rc9)。"""
    roots = judgment.confirmed_root_causes() if isinstance(judgment, StructuredJudgment) else ()
    parts = (p.strip() for rc in roots for p in re.split(r"[/、，,|]", rc.primary_object or ""))
    return tuple(dict.fromkeys(p for p in parts if p))


def render_degraded_inconclusive(
    ledger: EvidenceLedger,
    violations: Sequence[GateViolation] = (),
    *,
    reason: str = "",
    cited: Sequence[str] = (),
    primary: Sequence[str] = (),
) -> str:
    """D3 硬降级输出:第 3 次校验仍不过或到截止线仍未证实、且按潜在根因也收不了口时使用。

    以轻量小标题「结论 / 下一步」写两段人话:还不能确定根因、目前最强的线索(带读数,只作方向)、还差哪一环,
    再给一个具体的下一步(写法见 degraded.py)。绝不罗列候选列表、绝不编造 P0/P1 结论。cited:最后一次提交所引的
    实测编号(cited_ids),没有更强的线索时从这几条里取读数作线索(1.7.2 rc7:原先降级后回答里一个读数都没有);
    primary:最后一次提交的根因对象(primary_objects),这些对象的读数先取(v1.7.3 rc9)。
    """
    measured = [it for it in ledger.items if it.kind == "measured" and it.confirmed]
    candidates, lock, plan = _live_clues(ledger, measured)
    environment = ledger_environment(ledger)
    observed = environment.get("sentence", "").removeprefix("本次核对的是").rstrip("。") or "实例环境未记录"
    selected = closing_facts.select_facts(ledger, cited=cited, primary=primary, pair=True)
    if ledger.is_inspect and not selected:
        from ..inspect.fact_sequence import history_hint
        selected = history_hint(ledger)
    lines = degraded.conclusion_lines(
        (metric_text(observed), environment_window(ledger)), measured,
        cited=[it for it in entries(cited, ledger) if it.kind == "measured" and it.confirmed],
        candidates=candidates, lock=lock, plan=plan, live=_asked_now(ledger),
        family=degraded.violation_family([v.rule for v in violations]), primary=primary, query=ledger.query_text,
        comparisons=ledger.items, selected=selected, ledger=ledger)
    sys.audit("gsdb.answer.facts", "ledger", ledger.items)
    supplement = login_context.supplement(ledger)
    if supplement:
        lines.extend(["", supplement])
    sys.audit("gsdb.answer.facts", "degraded", tuple(i for r in selected for i in (r.id, *getattr(r, "also", ()))))
    proposals = wl_proposals.fallback_lines(ledger)       # 本问题提交过白名单申请时带上编号与 SQL(v1.7.1)
    return "\n".join([*lines, *proposals]).rstrip() + "\n"
