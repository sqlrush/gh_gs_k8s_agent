"""超时兜底(设计 §3.7 第 9 条):落盘守护进程在时限到了还没拿到正文时调 `inspect.py fallback --work <目录>`,
标准输出就是整份兜底正文(最后一行是 fallback=true 的状态注释),同时改写 status.json 与之一致。

  - 已有通过证据门的结论:用 public_answer 交付这份结论(与 runtime 的写作后备同一个渲染),级别照 finish 的判定;
    告警触发的巡检在最前面加一句告警核实(结论 + 依据,与回执同一措辞)—— 插件识别出正文被输出上限截断时也走这里,
    交付的正文得先回答告警本身;
  - 降级收口(还不能确定根因)的结论包:交付收口时存下的那份正文,级别照 finish 的判定(v1.7.7:不再当成没有结论
    改判 failed —— render 已自动收尾成 issues 后模型接口报错,兜底把已有的判定改坏了);
  - 已 finish(phase=finished,或兜底跑过、state 里记着 finish_status)却交不出结论正文(再过证据门仍不过、读不到
    结论包):状态与级别照 finish 的判定,写定级的问题项与已查实的事实,不改判 failed(v1.7.7);
  - 没有:写已查实的事实、缺口与下一步,不给结论,status=failed;
  - 没进入取证就结束的(被拒、繁忙、失败):原样重放当时的说明。
各路都带「已查实」(推断起点在最前,挑法见 fallback_text)与「还没查完」;告警触发的在最前面一句告警核实。
插件到点(时限前留出余量)不再等模型、或模型接口报错时直接交这份正文(docker/opencode-plugins/inspect-deadline.js)。
兜底不连库、不调接口,只读本地台账与结论包,几秒内必出结果。
"""
from __future__ import annotations

import pathlib
import sys
import time
from typing import Any, Mapping, Optional, Sequence, Tuple

from . import closing, ending, health_grade, receipt, severity, status as st, workdir
from .fallback_text import (INTERNAL_DIMENSION, NO_FACTS, clip, fact_lines, fact_text, gap_lines, next_lines, plain,
                            section as _section)

NO_CONCLUSION = "本次巡检在时限内没有形成经过校验的结论，下面是已经查实的部分和还没查完的部分。"
TIMEOUT_HUMAN = "本次巡检超时，没有形成经过校验的结论，需人工复核"
PHASE_FALLBACK = "fallback"
# finish 的定级:兜底把 phase 改成 fallback 后仍认它(插件到点交过一次兜底、落盘守护进程再跑一次,也不低于 finish)
FINISH_KEY = "finish_status"
FINISHED_LEAD = "本次巡检已按台账与结论定级：%s。正文没能在时限内写完，下面是定级的问题项和已经查实的部分。"
ITEM_CHARS = 200
ITEM_NO_READING = "体检发现的问题（读数见台账 %s）"


def _public_answer(ledger: Any, pack: Any) -> str:
    """把结论包里的判断按本台账重新过一遍证据门,过了才交付(public_answer 只收已校验的提交)。

    结论包里存的是证据门投影后的判断:没采用先例的说明若被当成未证实的附带说法摘掉,再过一次门只差
    「先例没采用」这一条。这时不论判断 status(巡检异常
    issues_found 也一样)把这几条先例记成「与先例的关系尚未核清」再过一次门(submission.waive_pending_precedents),
    其余规则(实测引用、处置、禁忌)照旧核对;还不过的,再按 render 修正机会用完时的同一条路(precedent_waiver)试。"""
    from ..evidence.public_answer import render_public_answer
    from ..evidence.submission import precedent_waiver, prepare_submission, waive_pending_precedents
    judgment = getattr(pack, "judgment", None)
    if pack is None or getattr(pack, "degraded", False) or judgment is None:
        return ""
    profile = health_grade.env_profile_of(ledger.instance_key)
    try:
        raw = judgment.to_dict()
        submission = prepare_submission(ledger, raw, env_profile=profile)
        if not submission.result.ok:
            submission = (waive_pending_precedents(ledger, raw, submission, env_profile=profile)
                          or precedent_waiver(ledger, submission, env_profile=profile))
        return render_public_answer(submission) if submission is not None and submission.result.ok else ""
    except (ValueError, TypeError, KeyError):
        return ""


def _degraded_answer(pack: Any) -> str:
    """降级收口(还不能确定根因)时存下的正文:结论与下一步,原样交付。"""
    if pack is None or not getattr(pack, "degraded", False):
        return ""
    return str(getattr(pack, "rendered_markdown", "") or "").strip()


def _facts_section(ledger: Optional[Any], state: Mapping[str, Any]) -> str:
    return _section("已查实", fact_lines(ledger, state) or ["- " + NO_FACTS])


def known_facts_body(ledger: Optional[Any], state: Mapping[str, Any]) -> str:
    facts = fact_lines(ledger, state)
    parts = [NO_CONCLUSION, _section("已查实", facts or ["- " + NO_FACTS]), _section("还没查完", gap_lines(state)),
             _section("下一步", next_lines(state, bool(facts)))]
    return "\n\n".join(p for p in parts if p)


def _human_section(human: Sequence[str]) -> str:
    return _section("待人工确认", ["- " + h for h in human])


def _verdict_line(state: Mapping[str, Any]) -> str:
    """告警核实一句(与回执「告警核实」同一措辞);不是告警触发、或没有结论(n/a)时为空。"""
    verdict, basis = str(state.get("alert_verdict") or ""), str(state.get("alert_basis") or "").strip().rstrip("。；;")
    if verdict in ("", "n/a"):
        return ""
    return "告警核实：%s%s。" % (receipt.VERDICT_WORDS.get(verdict, verdict), "，" + basis if basis else "")


def _replay_closed(work: pathlib.Path, state: Mapping[str, Any]) -> Tuple[int, str]:
    old = st.InspectStatus.from_dict(state["status"])
    value = st.InspectStatus(**{**old.to_dict(), "unchecked": tuple(old.unchecked), "fallback": True})
    st.write(work, value)
    return 0, st.with_comment(str(state.get("body") or ""), value)


def _with_session(work: pathlib.Path, state: Mapping[str, Any]) -> dict:
    """start 没走到写 state.json 时补会话信息:会话号就是工作目录名,创建时刻取 trigger.json 的修改时刻。"""
    if isinstance(state.get("session"), Mapping) and state["session"].get("id"):
        return dict(state)
    trigger = work / workdir.TRIGGER_FILE
    created = int((trigger.stat().st_mtime if trigger.is_file() else time.time()) * 1000)
    return {**state, "session": {"id": work.name, "title": "", "created_ms": created, "local": False}}


def _join(*parts: str) -> str:
    return "\n\n".join(p for p in parts if p)


def finish_status(state: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """finish 定下的状态(status.json 那份):phase=finished 时就是 state 里的 status;兜底改写过 state 的,认它记下的那份。"""
    if state.get("phase") == closing.PHASE_FINISHED and isinstance(state.get("status"), Mapping):
        return state["status"]
    saved = state.get(FINISH_KEY)
    return saved if isinstance(saved, Mapping) else None


def _graded_of(row: Mapping[str, Any]) -> severity.Graded:
    return severity.Graded(str(row.get("title") or ""), str(row.get("claimed") or ""),
                           str(row.get("level") or severity.NONE), bool(row.get("deviates")),
                           tuple(str(e) for e in row.get("evidence_ids") or ()), str(row.get("code") or ""),
                           str(row.get("bucket") or ""), str(row.get("basis") or ""), bool(row.get("capped")))


def _finished(ledger: Optional[Any], pack: Any, state: Mapping[str, Any]) -> Optional[closing.Decision]:
    """finish 已定级时兜底用的判定:有本台账的结论包就按 finish 的同一判定(closing.decide)重算;读不到结论包或台账的,
    按 state 里 finish 存的状态与明细。还没 finish 的为 None。"""
    saved = finish_status(state)
    if saved is None:
        return None
    if ledger is not None and pack is not None:
        return closing.decide(ledger, pack, state)
    try:
        value = st.InspectStatus.from_dict(saved)
    except (ValueError, TypeError):
        return None
    graded = tuple(_graded_of(g) for g in state.get("graded") or () if isinstance(g, Mapping))
    return closing.Decision(value.status, value.top_severity, value.alert_verdict,
                            tuple(str(h) for h in state.get("needs_human") or ()), graded)


def _issue_label(item: severity.Graded, by_id: Mapping[str, Any]) -> str:
    """问题项一句:有标题用标题;结论包里的标题被写作投影摘掉的,用所引第一条不带内部维度名的实测摘要。"""
    if item.title:
        return item.title
    for eid in item.evidence_ids:
        summary = getattr(by_id.get(eid), "summary", "")
        if plain(summary) and not INTERNAL_DIMENSION.search(plain(summary)):
            return fact_text(summary)
    return ITEM_NO_READING % "、".join(item.evidence_ids) if item.evidence_ids else ""


def _finished_body(ledger: Optional[Any], decision: closing.Decision, state: Mapping[str, Any]) -> str:
    """finish 已定级、结论正文却交不出(再过证据门仍不过 / 读不到结论包):写定级结果、定级的问题项和已查实的事实。"""
    items = [g for g in decision.graded if g.level != severity.NONE]
    if decision.status == "issues":
        what = ("发现 %d 项待处理问题，最高级别 %s" % (len(items), decision.top)) if items else "最高级别 %s" % decision.top
    else:
        what = "没有发现需要处理的问题"
    by_id = ledger.by_id() if ledger is not None else {}
    lines = ["- %s：%s" % (g.level, clip(label, ITEM_CHARS)) for g in items for label in [_issue_label(g, by_id)] if label]
    return _join(FINISHED_LEAD % what, _section("待处理问题", lines), _facts_section(ledger, state),
                 _section("还没查完", gap_lines(state)))


def _decided(ledger: Optional[Any], pack: Any, state: Mapping[str, Any]) -> Tuple[Any, st.InspectStatus, str]:
    """(判定, 状态, 正文)。有结论包(过了证据门的,或降级收口的)按 finish 的同一判定;已 finish 却交不出结论正文的,
    状态与级别仍按 finish(不改判 failed);都没有的看当前影响,再不然 failed。"""
    verdict = _verdict_line(state)
    answer = (_public_answer(ledger, pack) or _degraded_answer(pack)) if ledger is not None else ""
    if answer:
        decision = closing.decide(ledger, pack, state)
        body = _join(verdict, answer, _facts_section(ledger, state), _section("还没查完", gap_lines(state)),
                     _human_section(decision.human))
        return decision, closing.status_of(state, decision, fallback=True), body
    finished = _finished(ledger, pack, state)
    if finished is not None:
        body = _join(verdict, _finished_body(ledger, finished, state), _human_section(finished.human))
        return finished, closing.status_of(state, finished, fallback=True), body
    if ledger is not None and closing.impact.current(ledger, state.get("alert_verdict")):
        decision = closing.decide(ledger, None, state)
        body = _join(verdict, "已确认当前影响：" + decision.graded[0].title + "。", known_facts_body(ledger, state),
                     _human_section(decision.human))
        return decision, closing.status_of(state, decision, fallback=True), body
    decision = closing.Decision("failed", "none", str(state.get("alert_verdict") or "n/a"), (TIMEOUT_HUMAN,))
    body = _join(verdict, known_facts_body(ledger, state), _human_section(decision.human))
    return decision, closing.status_of(state, decision, fallback=True, status="failed"), body


def run(work: pathlib.Path) -> Tuple[int, str]:
    work = pathlib.Path(work)
    try:
        state, ledger = closing.load(work)
    except (OSError, ValueError) as exc:
        print("warn: 读取巡检状态失败（%s），按没有结论兜底" % exc, file=sys.stderr)
        state, ledger = {}, None
    state = _with_session(work, state)
    if state.get("phase") == ending.PHASE_CLOSED and isinstance(state.get("status"), Mapping):
        return _replay_closed(work, state)
    pack = closing.conclusion_for(ledger) if ledger is not None else None
    state = closing.with_gaps(state, ledger, pack)
    decision, value, body = _decided(ledger, pack, state)
    finished = finish_status(state)
    st.write(work, value)
    workdir.updated_state(work, phase=PHASE_FALLBACK, status=value.to_dict(), unchecked=list(value.unchecked),
                          readings=state.get("readings", []), **closing.persisted_gaps(state),
                          **closing.report_details(decision), **closing.digest_of(state, ledger, pack, decision),
                          **({FINISH_KEY: dict(finished)} if finished else {}))
    if ledger is not None:
        try:
            workdir.copy_ledger(work, str(state.get("ledger") or ""), ledger.pack_detail_file)
        except OSError as exc:
            print("warn: 巡检兜底未能更新台账副本（%s）" % type(exc).__name__, file=sys.stderr)
    closing.release(work, state)
    return 0, st.with_comment(body, value)
