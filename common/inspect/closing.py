"""收尾:定级、写 status.json、给出状态注释(finish),以及超时兜底(fallback)共用的部分。

finish 在 render 通过证据门之后由 inspect.py 自动调用(模型也可以单独调):
  - 找到本台账的结论包(render 存的),按 severity.py 定 status / top_severity,按 attention.py 算待人工确认;
  - 写 status.json、更新 state.json(report.json 要的 role / level / findings / needs_human 逐条都在这里);
  - 放掉并发租约,把本次核心指标记成一条基线快照(common/memory),供以后「偏离同期基线」比较。
"""
from __future__ import annotations

import dataclasses
import pathlib
import sys
from typing import Any, Mapping, Optional, Tuple

from ..evidence.wl_proposals import pending_ids
from . import readings, impact
from . import attention, call_gaps, digest, ending, health_grade, lock as lockmod, severity, status as st, workdir

MAX_BASELINE_METRICS = 40
PHASE_FINISHED = "finished"
STATE_PERSISTENT = "persistent_codes"    # 第一次定级时用的「长期如此」代码,重跑 finish / 兜底沿用
# 降级收口(还不能确定根因)的素材沿用诊断的「下一步」写法,里面有「请补充……」:巡检正文不对读者说话,这里再提醒一次
# 降级收尾的待人工确认(v1.7.8):诊断脚本的降级原因(「已用完修正机会」「采集时间已到」)是写给提交者的,不拼进来
UNDECIDED_ITEM = "这次巡检里还没能把根因核实到可以下结论"
OUT_OF_TIME = "取证时间不够，"
NO_ASK_LINE = "素材里「请补充」「请提供」这类对读者的话不照抄：要人做的事只写进「待人工确认」，正文不向读者提问。"


@dataclasses.dataclass(frozen=True)
class Decision:
    status: str
    top: str
    verdict: str
    human: Tuple[str, ...]
    graded: Tuple[severity.Graded, ...] = ()
    confidence: str = ""
    actionable_codes: Tuple[str, ...] = ()      # 这次需处理的健康发现代码(记进基线快照,下次判「长期如此」)
    # 这次判「长期如此」用的历史代码;没走健康分级(降级收口)为 None,不记进 state,免得以后正式收尾当成「没有历史」
    persistent_codes: Optional[Tuple[str, ...]] = None


def load(work: pathlib.Path) -> Tuple[dict, Any]:
    """(state, 台账)。start 没走到建账时台账为 None。"""
    from ..evidence.ledger import load_ledger
    state = workdir.load_state(work)
    state["readings"] = readings.outcomes(work)
    path = str(state.get("ledger") or "")
    return state, (load_ledger(path) if path and pathlib.Path(path).is_file() else None)


def conclusion_for(ledger: Any) -> Optional[Any]:
    """本台账的结论包(render 存的最新一份);不是这份台账的不算。"""
    from ..evidence.pack import load_latest
    pack = load_latest(ledger.instance_key)
    return pack if pack is not None and pack.ledger_id == ledger.ledger_id else None


def _missing_readings(state: Mapping[str, Any], ledger: Any) -> Tuple[list, bool]:
    """(没取到的同目标读数说明, 是否因补查权限关着而取不到)。"""
    missing = readings.missing(state, ledger)
    if not missing:
        return [], False
    from ..wl import settings
    cfg = settings.load()
    if cfg.inspect and not cfg.allowed("run"):
        reason = "本次仅可申请" if cfg.allowed("propose") else "本次补查关闭"
        return [note + "（%s）" % reason for note in missing], True
    return list(missing), False


def with_gaps(state: Mapping[str, Any], ledger: Any, pack: Any) -> dict:
    """正常收尾和兜底使用相同的本轮待补证据，保留原有平台缺项。

    调用记录(call_gaps)与推理缺口分开记:上一次收尾追加进未核实项的推理缺口(reasoning_gaps,或本结论的缺口在
    老版本落盘时的写法)不再当成调用记录;处置执行后才能验证的小句移进 after_change(复验步骤)。"""
    judgment = None if getattr(pack, "degraded", False) else getattr(pack, "judgment", None)
    notes, after, old = call_gaps.reasoning(judgment)
    earlier = {*(state.get(call_gaps.REASONING_KEY) or ()), *notes, *old}
    base = [u for u in state.get("unchecked") or () if u not in earlier]
    pending = pending_ids(ledger)
    missing, blocked = _missing_readings(state, ledger)
    calls = call_gaps.from_calls(base, state.get(call_gaps.NOT_RUN_KEY) or (), pending, missing, blocked,
                                 state.get("readings", ()), state.get(call_gaps.ERRORS_KEY) or ())
    missing = missing + ["白名单补查 #%s %s，未取得可用读数" % (rec.get("entry", "未知"), rec["status"])
                         for rec in state.get("readings", ()) if rec["status"] != "返回数据"]
    gaps = base + ["待核实的白名单申请 " + pid for pid in pending] + missing
    # 推理上的缺口仍列入状态和人工核实，不能再报成接口或权限故障。
    collection_gaps = tuple(dict.fromkeys(gaps))
    return {**state, "unchecked": list(dict.fromkeys(gaps + list(notes))), "reading_gaps": missing,
            "collection_gaps": collection_gaps, call_gaps.STATE_KEY: [g.to_dict() for g in calls],
            call_gaps.REASONING_KEY: list(notes), call_gaps.AFTER_KEY: list(after)}


def call_records(state: Mapping[str, Any]) -> Optional[call_gaps.Records]:
    """收尾核对过的调用缺口与处置后复验(巡检状态用);老状态为 None。"""
    return call_gaps.records(state)


def persisted_gaps(state: Mapping[str, Any]) -> dict:
    """收尾写回 state.json 的核对结果:未核实项里哪些是推理缺口(下一次收尾剔掉)、调用缺口与处置后复验。"""
    return {key: list(state.get(key) or ()) for key in (call_gaps.REASONING_KEY, call_gaps.STATE_KEY,
                                                        call_gaps.AFTER_KEY)}


def persistent_of(ledger: Any, state: Mapping[str, Any]) -> Tuple[str, ...]:
    """判「长期如此」用的历史代码。第一次定级时读实例记忆,随 report_details 记进 state;之后沿用那一份 ——
    收尾后记忆里已有本次自己的快照,再读会把本次也数进去,同一份结论两次收尾判级不一致。"""
    saved = state.get(STATE_PERSISTENT)
    if isinstance(saved, list):
        return tuple(str(c) for c in saved)
    return health_grade.persistent_codes(ledger.instance_key)


def undecided_item(reason: Any) -> str:
    """降级收尾那一条待人工确认:取证时间不够时点明,其余一律写还没核实到能下结论(原因的原话只给提交者)。"""
    return (OUT_OF_TIME if "时间" in str(reason or "") else "") + UNDECIDED_ITEM


def decide(ledger: Any, pack: Any, state: Mapping[str, Any]) -> Decision:
    verdict = str(state.get("alert_verdict") or "n/a")
    judgment = getattr(pack, "judgment", None)
    if pack is None or getattr(pack, "degraded", False) or judgment is None:
        human = (undecided_item(getattr(pack, "degrade_reason", "")),) + attention.from_state(None, state)
        observed = impact.current(ledger, verdict)
        if observed:
            human = (impact.FOLLOW, *human)
        return Decision("issues", observed.level if observed else severity.P2, verdict,
                        tuple(dict.fromkeys(human))[:attention.MAX_ITEMS], (observed,) if observed else (),
                        confidence="inconclusive")
    onset_found, persistent = bool(state.get("onset_found")), persistent_of(ledger, state)
    graded = severity.graded_items(judgment, ledger, verdict, onset_found,
                                   env_profile=health_grade.env_profile_of(ledger.instance_key),
                                   persistent_codes=persistent)
    status, top = severity.overall_of(judgment, graded)
    if status == "healthy" and (pending_ids(ledger) or state.get("reading_gaps")):
        return Decision("issues", severity.P2, verdict, attention.from_state(None, state),
                        confidence="inconclusive")
    codes = tuple(sorted({g.code for g in graded if g.bucket == health_grade.ACTIONABLE and g.code}))
    return Decision(status, top, verdict, attention.from_state(judgment, state, ledger=ledger), graded, judgment.status, codes,
                    persistent)


def session_of(state: Mapping[str, Any]) -> workdir.SessionInfo:
    raw = state.get("session") if isinstance(state.get("session"), Mapping) else {}
    return workdir.SessionInfo(str(raw.get("id") or ""), str(raw.get("title") or ""),
                               int(raw.get("created_ms") or 0), bool(raw.get("local")))


def status_of(state: Mapping[str, Any], decision: Decision, *, fallback: bool = False,
              status: str = "") -> st.InspectStatus:
    session = session_of(state)
    return st.InspectStatus(
        folder=ending.folder_of(str(state.get("instance") or ""), session), status=status or decision.status,
        top_severity=decision.top if (status or decision.status) == "issues" else severity.NONE,
        alert_verdict=decision.verdict, needs_human=len(decision.human), unchecked=tuple(state.get("unchecked") or ()),
        elapsed_s=ending.elapsed_s(session), fallback=fallback)


def report_details(decision: Decision) -> dict:
    """state.json 里给 report.json 用的明细:findings 逐条(级别、标题、置信度)与待人工确认逐条。
    脚本分级判成环境事实 / 已豁免(级别 none)的不算问题,不进 findings,只留在 graded 里备查。"""
    details = {"findings": [{"severity": g.level, "title": g.title, "confidence": decision.confidence}
                            for g in decision.graded if g.level != severity.NONE],
               "needs_human": list(decision.human), "graded": [g.to_dict() for g in decision.graded]}
    if decision.persistent_codes is None:
        return details
    return {**details, STATE_PERSISTENT: list(decision.persistent_codes)}


def numeric_metrics(ledger: Any) -> dict:
    """本次实测里的数值指标(来源.指标 → 数值),作为一条基线快照。编排记的平台事实不算(没有单一数值)。"""
    out: dict = {}
    for it in ledger.items:
        value = it.value
        if it.kind != "measured" or not it.confirmed or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        key = "%s.%s" % (it.source, it.metric) if it.metric else it.source
        out.setdefault(key, value)
        if len(out) >= MAX_BASELINE_METRICS:
            break
    return out


def digest_of(state: Mapping[str, Any], ledger: Any, pack: Any, decision: Decision) -> dict:
    """对外那一行结论的取材(digest),记进 state.json 由归档服务拼;降级收口的判断没过证据门,按没有判断取。"""
    judgment = None if getattr(pack, "degraded", False) else getattr(pack, "judgment", None)
    return {digest.STATE_KEY: digest.safe(state, ledger, judgment, decision)}


def record_baseline(ledger: Any, decision: Decision) -> None:
    """本次实测的数值指标 + 需处理的健康发现代码,记成一条基线快照。每次 finish 都记(代码为空也记),
    「长期如此」要数连续几次,漏记一次就会把断档当成连续。"""
    metrics = {**numeric_metrics(ledger), health_grade.BASELINE_CODES_KEY: list(decision.actionable_codes)}
    try:
        from ..memory.store import record_baseline_snapshot
        record_baseline_snapshot(ledger.instance_key, metrics)
    except (OSError, ValueError) as exc:     # 基线只是参照,记不上不影响本次结论;原因写标准错误
        print("warn: 基线快照没有记上（%s）" % exc, file=sys.stderr)


def release(work: pathlib.Path, state: Mapping[str, Any]) -> None:
    sid = str((state.get("session") or {}).get("id") or "")
    if sid:
        lockmod.release(pathlib.Path(work).parent, sid)


def status_block(value: st.InspectStatus, human: Tuple[str, ...], graded: Tuple[severity.Graded, ...] = (), *,
                 calls: Optional[call_gaps.Records] = None) -> str:
    """巡检状态一段。calls 是收尾核对过的调用记录:全部正常返回时写明,处置后才能验证的事放到复验步骤。
    未核实项既有调用缺口也有推理上还差的证据,条数照实写「未核实」,不说成「没查成」。"""
    lines = ["", "---", "巡检状态已由脚本按台账与结论判定（写作时不改级别、不增删问题项）：",
             "- 总体 %s，最高级别 %s，告警核实 %s，待人工确认 %d 项，未核实 %d 项" % (
                 value.status, value.top_severity, value.alert_verdict, value.needs_human, len(value.unchecked))]
    lines += call_gaps.status_lines(calls, human)
    lines += ["- 已确认当前影响（根因另判）：" + g.title for g in graded if g.level == severity.P0 and g.title.startswith("同步备不可用，")]
    lines += ["- " + line for line in health_grade.writing_lines(graded)]
    if value.unchecked:
        lines.append("未核实项与下方待人工确认合并说明，每项只写一次，缺数不能当正常：" + "；".join(value.unchecked))
    lines += ["- " + line for line in severity.cap_lines(graded)]           # 申报 P0/P1 没有依据、封顶为 P2 的原因
    if human:
        lines += ["正文末尾写一段「待人工确认」，下面每一条都要写到（不增不减），可以按上下文写成通顺的话，"
                  "不要照搬引号和冒号这类格式："] + ["- " + h for h in human]
    lines += [NO_ASK_LINE, "正文最后一行原样贴下面这行状态注释，前后不加任何字：", value.comment()]
    return "\n".join(lines) + "\n"


def finish(work: pathlib.Path) -> Tuple[int, str]:
    state, ledger = load(work)
    if ledger is None:
        return 2, "error: 本次巡检还没有建立证据台账，没有可收尾的内容\n"
    pack = conclusion_for(ledger)
    if pack is None:
        return 2, "error: 还没有通过证据门的结论：先按回执的提交块跑 render\n"
    # render 通过后会自动收尾,模型也可能再单独跑一次 finish:同一次巡检只记一条基线快照,
    # 否则「长期如此」会把同一次巡检数成两次
    first_finish = state.get("phase") != PHASE_FINISHED
    state = with_gaps(state, ledger, pack)
    decision = decide(ledger, pack, state)
    value = status_of(state, decision)
    st.write(work, value)
    workdir.updated_state(work, phase=PHASE_FINISHED, status=value.to_dict(), unchecked=list(value.unchecked),
                          readings=state.get("readings", []), **persisted_gaps(state),
                          **report_details(decision), **digest_of(state, ledger, pack, decision))
    workdir.copy_ledger(work, str(state.get("ledger") or ""), ledger.pack_detail_file)
    release(work, state)
    if first_finish:
        record_baseline(ledger, decision)
    return 0, readings.source_note(ledger) + status_block(value, decision.human, decision.graded,
                                                          calls=call_records(state))
