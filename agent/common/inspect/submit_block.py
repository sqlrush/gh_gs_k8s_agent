"""照抄即可提交的判断(巡检):按台账现有的实测预填好判断 JSON,先在本地过一遍证据门,给出完整的 render 命令。

**为什么要有。** 较弱的模型读了回执、--help 与技能说明,仍不知道判断 JSON 怎么写(健康问题的字段、发现代码、证据编号),
就去读产品源码反推格式,步数耗尽也没走到收尾。提交这一步不该靠模型自己拼:程序按台账能确定的部分预填好,
模型照抄执行,或只改措辞。按下面的顺序取第一个能用的:

  1. 首诊 / 补采后有候选原因:沿用诊断的台账提交块(triage.summary.ledger_submission,已按巡检改成预填潜在根因);
  2. 告警口径不一致、且有程序合成的库外负荷归因记录(load_attribution):按确证预填,对象是备份 / 任务 id,
     四组核对都引这条记录,再引库内 CPU 与平台曲线两类读数(有改备份策略的操作记录时一并引上);本地过不了证据门就改潜在根因;
  2'. 台账里有参数变更记录、首诊增量清单里有变慢的语句(param_attribution):按参数变更根因预填,处置是按变更流程回退到原值;
     机理读数齐了交确证,不齐交潜在根因。变更类触发(报文写明变更、改参……)时它排在候选原因之前;
  3. 健康检查的发现(台账里带「发现 CODE」的实测):先过一遍与定级同一套的脚本分级(health_grade → finding_triage),
     环境事实 / 已豁免的不列;申报级别照定级规则预判 —— 引用的实测有 P0/P1 依据(severity.justification:此刻正在
     发生、正在恶化)的报 P1,其余 P2,
     免得照抄出一个脚本马上又降掉的级别。每条带发现代码(exemption_code)与证据编号;处置先用健康检查给的处置原话,
     原话被截断、过不了证据门时改成「复查 <对象> 的 <指标>(实测值、发现代码)」。本地过不了证据门的那条去掉;
     日检里要报的发现都只到 P2(没有偏离基线、没有恶化)、也没有候选原因时,按「健康 + 观察项」申报(观察项最多 5 条);
     但拐点定位找到了起点(state.json 的 onset_found:时段里有过一次突增)时不按健康申报 —— 冲高可能已回落,
     不等于没发生过,照常报健康发现;
  4. 没有告警、也没有要报的发现:status=healthy —— **前提是台账里有体检实测**(health_round.covered);没有体检时
     不预填 healthy,改给补体检的 record 命令,并附按「查不全」预填的提交块(来不及补时交它);
     有告警而什么都没查到:沿用 1 的缺证模板。
没有候选、但台账里有换计划又单次变慢的语句(首诊 window_sql 或拐点定位记的)时,按它预填潜在根因,排在健康发现之前。
日检(只给实例或调度触发)先看健康发现,再看候选;其余先看候选。例外:日检时候选的证据有 P0/P1 依据(severity.justification:
此刻的锁链、过了告警档的内存挤占……)就先给候选 —— 那是正在发生的事,健康发现的清单里没有它(锁类发现过不了证据门、
内存挤占不在体检的维度里),只交健康发现会把它压成一串 P2。
每一种都先用 prepare_submission 在本地过一遍证据门(与 render 同一套规则),过不了的不交出去,免得照抄就被退回。
"""
from __future__ import annotations

import json
import pathlib
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import (factlog, health_grade, health_round, issue_aids, load_attribution, param_attribution, probe_plan,
               readings, severity, workdir, worsening)
from .slots import INSPECT_CATEGORY

SUBMIT_TITLE = ("提交块（已按台账实测预填并在本地过了证据门；照抄执行即提交，可按实测改写措辞，"
                "不要读源码、不要先写文件）")
REVIEW_LINE = ("第一次执行会返回同行复核清单（退出码 3）：逐项自检后，在同一条命令里加 --peer-reviewed 重交同一份判断；"
               "通过后脚本自动收尾并给出状态注释。")
_CODE = re.compile(r"发现 ([A-Z][A-Z0-9_]+)")
MAX_OBSERVATIONS = 5                  # 与证据门 gate.MAX_OBSERVATIONS 一致(单测核对)
# 观察项的备注只照抄实测摘要里「发现 CODE，阈值 …」那一段:证据门把摘要里没有的说法(「没有偏离基线」之类)
# 当成没被证实的表述,列进正文禁提,照抄反倒让正文不能写
_FINDING_NOTE = re.compile(r"（(发现 [A-Z][A-Z0-9_]+[^；）]*)")
NEED_HEALTH_TITLE = "### 提交块（还不能下「健康」的结论：本次没有健康检查的实测）"
NEED_HEALTH_STEPS = ("- 先补一次整体体检（几十秒），补完再跑 check，照它末尾的提交块提交：",
                     "- 时间不够补体检时，照抄下面按「查不全」预填的命令提交（不能写 healthy）：",
                     "- 已过取证截止线或补采轮次已用完，不再补体检：照抄下面按「查不全」预填的命令提交（不能写 healthy），"
                     "在「查不了的部分」写明体检没做成：")
NO_WINDOW_ALERT = ("", "n/a")
# 预填只差首诊命中的先例没采用时(本地预检已按「关系尚未核清」核对过):第一次 render 会因先例退回,原样重交即按同一机制核对
WAIVER_HINT = ("；首诊命中的先例 %s 与本次的健康发现对不上，第一次 render 若只因这几条先例被退回，原样再交一次"
               "（第二次按「与先例的关系尚未核清」核对）")
# 几类发现会让证据门要求在 data_interpretation 里对混淆对表态;下面这几种的表态由发现本身的含义就能写出
# (实测编号 {id}、对象 {obj}),其余的不替模型写 —— 过不了证据门就不预填这条
PAIR_NOTES: Mapping[str, str] = {
    "WAL_SLOT_INACTIVE": "复制延迟的网络与回放：{obj} 说的是复制槽没有活跃的消费连接、保留的日志不推进（{id}），"
                         "不是备库落后，与网络传输、备库回放无关",
    "WAL_SLOT_LAG": "复制延迟的网络与回放：{obj} 说的是复制槽的消费方跟不上、保留的日志堆积（{id}），"
                    "看的是槽的保留量，不是备库的网络传输或回放",
    "SYNC_COMMIT_NO_STANDBY": "复制延迟的网络与回放：{obj} 说的是同步备整个不可用（{id}：要求同步确认，却没有可用的同步备），"
                              "主库的提交在等同步确认，不是备库网络传输慢，也不是回放慢",
    "WAIT_LWLOCK_HEAVY": "锁与 CPU：{id} 是轻量级锁（LWLock）等待在数据库总耗时里的占比，说的是等待构成，"
                         "不是表锁 / 行锁阻塞，也不是 CPU 不够",
}


def pending_precedents(ledger: Any, judgment: Mapping[str, Any]) -> Tuple[str, ...]:
    """预填判断原样过证据门时还要求采用或说明区别的先例(首诊自动命中、与本次信号对不上的高分先例);
    原样就过、或预检出错时为空。"""
    from ..evidence import kb_policy
    from ..evidence.submission import prepare_submission
    try:
        got = prepare_submission(ledger, dict(judgment))
    except Exception:                 # noqa: BLE001 —— 预检出错按没有先例要豁免,由 _gate_ok 判不过
        return ()
    return () if got.result.ok else kb_policy.pending_precedents(got.result.violations)


def _gate_ok(ledger: Any, judgment: Mapping[str, Any]) -> bool:
    """本地预检:原样过证据门;只因首诊命中的先例没采用被拒的,把这几条先例记成「与先例的关系尚未核清」再核对一次
    (与收口、重交时同一机制:submission 的 waived_precedents,其余规则照旧)。与本次信号对不上的先例不该把整份预填拒掉,
    原来所有健康发现的预填都因此被拒,只剩过不了门的「查不全」。"""
    from ..evidence.submission import prepare_submission
    try:
        got = prepare_submission(ledger, dict(judgment))
        if got.result.ok:
            return True
        from ..evidence import kb_policy
        pids = kb_policy.pending_precedents(got.result.violations)
        return bool(pids) and bool(prepare_submission(ledger, dict(judgment), waived_precedents=pids).result.ok)
    except Exception:                 # noqa: BLE001 —— 预检本身出错就当没过,不把可能被退回的样例交出去
        return False


# ---------------------------------------------------------------- 健康发现

def findings(ledger: Any) -> List[Any]:
    """台账里健康检查的发现(带发现代码的本次实测);同一代码同一对象只留最后一次。"""
    latest: Dict[Tuple[str, str], Any] = {}
    for it in ledger.items:
        m = _CODE.search(str(getattr(it, "summary", "") or ""))
        if m and getattr(it, "kind", "") == "measured" and getattr(it, "confirmed", False):
            latest[(m.group(1), str(getattr(it, "metric", "")))] = it
    return list(latest.values())


def _actions(item: Any, objects: str, code: str = "") -> List[str]:
    """处置的候选写法,按优先:高风险动作补上前置条件与风险的处置原话(issue_aids.guarded),健康检查给的处置原话
    (证据门同一套拆法,记录截断的半句不要),再是几种复查写法(证据门对「复查」要求能对上所引实测的说法,
    写法不同结果不同,所以多给几种,由证据门挑)。"""
    from ..evidence import health_disposal
    steps = health_disposal.disposal_steps([item])
    said = [s for s in (str(x).strip() for x in steps) if s]
    out = [issue_aids.guarded(code, said)] + (["；".join(said)] if said else []) + said[:1]
    metric = str(item.metric or "").strip()
    out += ["复查%s" % metric, "复查%s的%s" % (objects, metric), "复查%s的读数" % metric]
    return list(dict.fromkeys(a for a in out if a))


def _note(issue: Mapping[str, Any], item: Any) -> str:
    template = PAIR_NOTES.get(str(issue.get("exemption_code") or ""))
    objects = "、".join(o for o in item.objects if o) or "实例"
    return template.format(id=item.id, obj=objects) if template else ""


def _level(item: Any, by_id: Mapping[str, Any]) -> str:
    """申报级别照定级规则预判:有 P0/P1 依据(此刻正在发生、正在恶化)的报 P1,引的是严重级脚本发现
    (worsening.claim_of)时报它给的级别;没有依据的 P2。"""
    if not severity.justification((item.id,), by_id):
        return "P2"
    return worsening.claim_of((item.id,), by_id) or "P1"


def _issue(item: Any, by_id: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """一个发现 → 几种写法的 health_issue(处置写法、引不引库外佐证不同),交给证据门挑第一个过的。"""
    code = _CODE.search(item.summary).group(1)
    objects = "、".join(o for o in item.objects if o) or "实例"
    base = {"severity": _level(item, by_id), "title": "%s：%s" % (item.metric, item.value),
            "impact": "%s 实测 %s = %s（健康检查发现 %s，见 %s）" % (objects, item.metric, item.value, code, item.id),
            "evidence_ids": [item.id], "exemption_code": code}
    extra = [e for e in issue_aids.corroboration(code, by_id.values()) if e != item.id]
    cited = ([[item.id] + extra] if extra else []) + [[item.id]]
    return [dict(base, action=a, evidence_ids=ids) for ids in cited for a in _actions(item, objects, code)]


def _buckets(ledger: Any, issues: Sequence[Dict[str, Any]]) -> List[str]:
    """脚本分级的桶(与定级同一套:health_grade → finding_triage,看环境档案与「长期如此」的历史)。"""
    from types import SimpleNamespace
    probe = SimpleNamespace(health_issues=[SimpleNamespace(**i) for i in issues])
    key = str(getattr(ledger, "instance_key", "") or "")
    grades = health_grade.grades(probe, ledger, env_profile=health_grade.env_profile_of(key) if key else None,
                                 persistent_codes=health_grade.persistent_codes(key) if key else ())
    return [g.bucket for g in grades]


def _with_case(ledger, judgment):
    adoption = readings.slot_case(ledger)
    return dict(judgment, kb_adoption=adoption) if adoption else judgment


def _first_ok(ledger: Any, variants: Sequence[Dict[str, Any]], note: str) -> Optional[Dict[str, Any]]:
    extra = {"data_interpretation": note} if note else {}
    return next((v for v in variants
                 if _gate_ok(ledger, _with_case(ledger, {"status": "issues_found", "health_issues": [v], **extra}))), None)


def health_judgment(ledger: Any) -> Optional[Dict[str, Any]]:
    """要报的发现 → issues_found(每条取第一个过得了证据门的写法,都过不了的去掉);没有要报的 → None。"""
    by_id = ledger.by_id()
    variants = [_issue(it, by_id) for it in findings(ledger)]
    if not variants:
        return None
    kept, notes = [], []
    items = findings(ledger)
    for item, options, bucket in zip(items, variants, _buckets(ledger, [v[0] for v in variants])):
        if bucket in health_grade.QUIET_BUCKETS:
            continue
        if bucket == health_grade.OBSERVATION:
            options = [dict(o, severity="P2") for o in options]
        note = _note(options[0], item)
        chosen = _first_ok(ledger, options, note)
        if chosen is not None:
            kept.append(chosen)
            notes += [note] if note else []
    judgment = {"status": "issues_found", "health_issues": kept}
    if notes:
        judgment["data_interpretation"] = "；".join(dict.fromkeys(notes))
    judgment = _with_case(ledger, judgment)
    return judgment if kept and _gate_ok(ledger, judgment) else None


# ---------------------------------------------------------------- 库外负荷归因

def _first(ledger: Any, pred) -> str:
    return next((it.id for it in ledger.items if pred(it)), "")


def attribution_judgment(ledger: Any) -> Optional[Dict[str, Any]]:
    """有程序合成的库外负荷归因记录时,按确证预填;过不了证据门改潜在根因;都过不了返回 None。"""
    att = next((it for it in ledger.items if it.source == load_attribution.SOURCE), None)
    if att is None:
        return None
    value = att.value if isinstance(att.value, Mapping) else {}
    event = value.get("event") if isinstance(value.get("event"), Mapping) else {}
    ident, label = str(event.get("ident") or ""), str(event.get("label") or "库外任务")
    db = _first(ledger, lambda it: it.source == "sql:health.live_counters")
    curve = _first(ledger, lambda it: it.source == "api:api.tpops.monitor.metrics")
    plat = _first(ledger, lambda it: factlog.source_kind(it) == "api" and it.category == INSPECT_CATEGORY
                  and isinstance(it.value, Mapping) and it.value.get("probe") in ("backups", "tasks"))
    ops = _first(ledger, lambda it: factlog.source_kind(it) == "api" and it.category == INSPECT_CATEGORY
                 and isinstance(it.value, Mapping) and it.value.get("probe") == "operations")
    cited = [i for i in (att.id, db, curve, plat, ops) if i]
    root = {"title": "主机 CPU 的抬升来自%s %s（库外负荷），不是数据库业务" % (label, ident), "primary_object": ident,
            "db_mechanism": "%s在主机上占用 CPU，记在主机上、不进数据库的时间模型；库内 CPU 没有跟着涨" % label,
            "evidence_ids": cited,
            "confirm_check": {k: [att.id] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}}
    note = ("锁与 CPU：是主机 CPU，不是锁等待；主机 CPU 与库内 CPU：平台主机 CPU %s%%、库内 CPU %s%%，多出的部分不在数据库里（%s）"
            % (value.get("host_now_pct", "?"), value.get("db_now_pct", "?"), "、".join(cited)))
    confirmed = {"status": "confirmed", "root_causes": [root], "actions": [], "data_interpretation": note}
    if _gate_ok(ledger, confirmed):
        return confirmed
    potential = dict(confirmed, status="potential",
                     root_causes=[dict(root, missing="把这项库外负荷与主机 CPU 冲高直接连起来的进程级实测")])
    return potential if _gate_ok(ledger, potential) else None


# ---------------------------------------------------------------- 组装

def _command(script_path: str, handle: str, ledger_path: str) -> str:
    """与诊断台账提交块同一写法(脚本路径不加引号):工具权限只放行不加引号的绝对路径与技能目录变量两种写法,
    加了引号的绝对路径会被拒,照抄就交不上。"""
    from ..triage import summary as tsummary
    return tsummary.render_command(ledger_path, handle, script_path)


def _block(judgment: Mapping[str, Any], script_path: str, handle: str, ledger_path: str, how: str) -> str:
    body = json.dumps(judgment, ensure_ascii=False, separators=(",", ":"))
    return "\n".join(["### " + SUBMIT_TITLE, "- 预填依据：" + how, "- " + REVIEW_LINE, "",
                      _command(script_path, handle, ledger_path), body, "JSON"]) + "\n"


def _candidate_list(ledger: Any) -> List[Mapping[str, Any]]:
    from ..triage.candidates import candidate_causes
    try:
        return list(candidate_causes(ledger.items, query_text=ledger.query_text, eval_window=ledger.eval_window,
                                     topics=getattr(ledger, "topics", None)))
    except (ValueError, TypeError, KeyError):
        return []


def _has_candidates(ledger: Any) -> bool:
    return bool(_candidate_list(ledger))


def _acute_candidates(ledger: Any) -> bool:
    """有候选的证据是此刻正在发生的或正在恶化的(severity.justification):日检时它排在健康发现之前。"""
    by_id = ledger.by_id()
    return any(severity.justification(tuple(c.get("evidence_ids") or ()), by_id) for c in _candidate_list(ledger))


def _ledger_block(ledger: Any, script_path: str, handle: str, ledger_path: str) -> str:
    from ..triage import summary as tsummary
    from ..triage.candidates import action_candidates
    try:
        choices = action_candidates(ledger)
    except (ValueError, TypeError, KeyError):
        choices = []
    return "### " + SUBMIT_TITLE + "\n- " + REVIEW_LINE + "\n" + tsummary.ledger_submission(
        ledger, ledger_path, handle, choices, script_path=script_path)


def observed_healthy(ledger: Any, issues: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """要报的发现都只到 P2:按「健康 + 观察项」预填(每条写明发现代码与编号);有 P1 或过不了证据门返回 None。"""
    rows = list(issues.get("health_issues") or ())
    if not rows or any(r.get("severity") != "P2" for r in rows):
        return None
    by_id = ledger.by_id()
    obs = []
    for row in rows[:MAX_OBSERVATIONS]:
        item = by_id[row["evidence_ids"][0]]
        note = _FINDING_NOTE.search(str(item.summary or ""))
        obs.append({"metric": str(item.metric), "value": str(item.value), "note": note.group(1) if note else ""})
    judgment = _with_case(ledger, {"status": "healthy", "observations": obs})
    return judgment if _gate_ok(ledger, judgment) else None


def _need_health_block(ledger: Any, script_path: str, handle: str, ledger_path: str, collect_ok: bool) -> str:
    """没有体检实测:不给 healthy。还能取证时先给补体检的命令;都附「查不全」的提交块(来不及补时交它)。"""
    head = [NEED_HEALTH_TITLE, "- " + health_round.NEED_HEALTH + "。"]
    if collect_ok:
        head += [NEED_HEALTH_STEPS[0], "", "  `%s`" % health_round.record_command(script_path, ledger_path, handle),
                 "", NEED_HEALTH_STEPS[1], ""]
    else:
        head += [NEED_HEALTH_STEPS[2], ""]
    return "\n".join(head) + "\n" + _ledger_block(ledger, script_path, handle, ledger_path)


def _collect_ok(state: Mapping[str, Any]) -> bool:
    """还没过取证截止线(submit 单独调用时按 state.json 的时限与会话创建时刻算)。"""
    from ..triage import budget
    from . import closing, ending
    try:
        limit = float(state.get("deadline_s") or budget.INSPECT_DEFAULT_LIMIT_S)
        return budget.inspect_render_deadline_s(limit) - ending.elapsed_s(closing.session_of(state)) > 0
    except (TypeError, ValueError, KeyError):
        return True


def _spiked(state: Mapping[str, Any]) -> bool:
    """拐点定位找到了起点:巡检时段里有过一次突增(此刻可能已回落),不能按健康申报。"""
    return bool(state.get("onset_found"))


def _waiver_hint(ledger: Any, judgment: Mapping[str, Any]) -> str:
    pids = pending_precedents(ledger, judgment)
    return WAIVER_HINT % "、".join(pids) if pids else ""


def _health_block(ledger: Any, health: Mapping[str, Any], daily: bool, candidates: bool, script_path: str,
                  handle: str, ledger_path: str, spiked: bool = False) -> str:
    codes = "、".join(i["exemption_code"] for i in health["health_issues"])
    calm = observed_healthy(ledger, health) if daily and not candidates and not spiked else None
    if calm is not None:
        return _block(calm, script_path, handle, ledger_path,
                      "日检的体检发现（%s）都没有偏离基线、没有恶化，按健康申报、列作观察项；"
                      "有要处理的问题就改成 issues_found" % codes + _waiver_hint(ledger, calm))
    return _block(health, script_path, handle, ledger_path,
                  "健康检查的发现（%s），按脚本分级申报；最终级别由脚本按偏离 / 恶化的实测定" % codes
                  + _waiver_hint(ledger, health))


def _change_trigger(state: Mapping[str, Any]) -> bool:
    trig = state.get("trigger") if isinstance(state.get("trigger"), Mapping) else {}
    return any(probe_plan.CHANGE_WORDS.search(str(trig.get(k) or "")) for k in ("text", "source"))


def _param_block(ledger: Any, script_path: str, handle: str, ledger_path: str) -> str:
    got = param_attribution.judgment(ledger)
    if got is None:
        return ""
    return _block(got, script_path, handle, ledger_path,
                  "台账里有参数变更记录，首诊增量最大的语句在变更之后变慢，按参数变更根因预填（%s）；处置是按变更流程"
                  "回退到变更记录里的原值，参数基线要保留新值时，可改为只对受影响应用的账号单独设置" % got["status"])


def _plan_shift(ledger: Any) -> bool:
    from ..triage import window_sql
    return bool(window_sql.shift_items(ledger.items))


def block(ledger: Any, state: Mapping[str, Any], script_path: str, collect_ok: Optional[bool] = None) -> str:
    """照抄即可提交的提交块(含标题、说明、render 命令、预填好的判断 JSON 与结束标记)。
    collect_ok:还能不能补采(check 按本轮结论给;不给时按 state.json 的时限算),决定缺体检时给不给补体检命令。"""
    handle, ledger_path = str(state.get("handle") or ""), str(state.get("ledger") or "")
    verdict = str(state.get("alert_verdict") or "")
    daily = health_round.daily_state(state)
    candidates = _has_candidates(ledger)
    param = _param_block(ledger, script_path, handle, ledger_path) if _change_trigger(state) else ""
    if param:
        return param
    if not daily and candidates:
        return _ledger_block(ledger, script_path, handle, ledger_path)
    if verdict == load_attribution.MISMATCH:
        got = attribution_judgment(ledger)
        if got is not None:
            return _block(got, script_path, handle, ledger_path,
                          "告警口径不一致，程序已把主机 CPU 的抬升与同时段的库外负荷对上（%s）" % got["status"])
    if daily and candidates and _acute_candidates(ledger):
        return _ledger_block(ledger, script_path, handle, ledger_path)
    param = "" if _change_trigger(state) else _param_block(ledger, script_path, handle, ledger_path)
    if param:
        return param
    if not candidates and _plan_shift(ledger):
        # 换计划又单次变慢的语句(首诊或拐点定位记的,v1.7.0):按潜在根因预填(ledger_submission 认这条),排在健康发现之前
        return _ledger_block(ledger, script_path, handle, ledger_path)
    health = health_judgment(ledger)
    if health is not None:
        return _health_block(ledger, health, daily, candidates, script_path, handle, ledger_path, _spiked(state))
    if daily and candidates:
        return _ledger_block(ledger, script_path, handle, ledger_path)
    if verdict in NO_WINDOW_ALERT and not health_round.covered(ledger):
        ok = _collect_ok(state) if collect_ok is None else collect_ok
        return _need_health_block(ledger, script_path, handle, ledger_path, ok)
    calm = _with_case(ledger, {"status": "healthy"})
    if verdict in NO_WINDOW_ALERT and not _spiked(state) and _gate_ok(ledger, calm):
        return _block(calm, script_path, handle, ledger_path,
                      "没有告警，体检也没有需处理的发现；有要报的问题就改成 issues_found")
    return _ledger_block(ledger, script_path, handle, ledger_path)


# 取证截止后插件替模型提交预填判断(inspect.py submit --render,v1.7.8)时不提交的原因
CONCLUDED = "本次巡检已有结论（status.json 已写），不再替模型提交"
TOO_EARLY = "还没到取证截止线，按提交块自己提交（第一次返回同行复核清单）"
NO_LEDGER = "本次巡检还没有建立证据台账"
NO_PREFILL = "按台账预填的判断没过本地核对，留给模型按提交块改写后提交"


def render_args(work: pathlib.Path) -> Tuple[Optional[List[str]], str, str]:
    """(render 参数, 判断 JSON, 不提交的原因)。参数与提交块里那条命令同一写法(带 --session、--ledger),
    另加 --peer-reviewed:预填判断是程序按台账实测写的、已在本地过了证据门,同行复核清单是给模型自检的。
    只在过了取证截止线之后提交(之前模型还能取证、按复核清单自检);已有结论、没建账、预填没过本地核对(_gate_ok)时
    参数为 None。"""
    from . import close_out, closing
    work = pathlib.Path(work)
    if (work / workdir.STATUS_FILE).exists():
        return None, "", CONCLUDED
    state, ledger = closing.load(work)
    if ledger is None:
        return None, "", NO_LEDGER
    if _collect_ok(state):
        return None, "", TOO_EARLY
    judgment = close_out.prefilled_judgment(ledger)
    if not judgment or not _gate_ok(ledger, judgment):
        return None, "", NO_PREFILL
    argv = ["--session", str(state.get("handle") or ""), "--ledger", str(state.get("ledger") or ""),
            "--judgment", "-", "--peer-reviewed"]
    return argv, json.dumps(judgment, ensure_ascii=False), ""


def for_work(work: pathlib.Path, script_path: str) -> Tuple[int, str]:
    """inspect.py submit:读工作目录的 state.json 与台账,给出提交块。"""
    from . import closing
    state, ledger = closing.load(pathlib.Path(work))
    if ledger is None:
        return 2, "error: 本次巡检还没有建立证据台账，先跑 start\n"
    return 0, block(ledger, state, script_path)


__all__ = ["SUBMIT_TITLE", "attribution_judgment", "block", "findings", "for_work", "health_judgment",
           "render_args"]
