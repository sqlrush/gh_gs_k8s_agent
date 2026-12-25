"""超时兜底(设计 §3.7 第 9 条):落盘守护进程在时限到了还没拿到正文时调 `inspect.py fallback --work <目录>`,
标准输出就是整份兜底正文(最后一行是 fallback=true 的状态注释),同时改写 status.json 与之一致。

  - 已有通过证据门的结论:用 public_answer 交付这份结论(与 runtime 的写作后备同一个渲染),级别照 finish 的判定;
    告警触发的巡检在最前面加一句告警核实(结论 + 依据,与回执同一措辞)—— 插件识别出正文被输出上限截断时也走这里,
    交付的正文得先回答告警本身;
  - 没有:写已查实的事实与缺口,不给结论,status=failed;
  - 没进入取证就结束的(被拒、繁忙、失败):原样重放当时的说明。
兜底不连库、不调接口,只读本地台账与结论包,几秒内必出结果。
"""
from __future__ import annotations

import pathlib
import sys
import time
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from . import attention, closing, ending, receipt, status as st, workdir
from .slots import INSPECT_CATEGORY

MAX_FACTS = 8
NO_CONCLUSION = "本次巡检在时限内没有形成经过校验的结论，下面是已经查实的部分和还没查完的部分。"
TIMEOUT_HUMAN = "本次巡检超时，没有形成经过校验的结论，需人工复核"


def _public_answer(ledger: Any, pack: Any) -> str:
    """把结论包里的判断按本台账重新过一遍证据门,过了才交付(public_answer 只收已校验的提交)。"""
    from ..evidence.public_answer import render_public_answer
    from ..evidence.submission import prepare_submission
    judgment = getattr(pack, "judgment", None)
    if pack is None or getattr(pack, "degraded", False) or judgment is None:
        return ""
    try:
        submission = prepare_submission(ledger, judgment.to_dict())
        return render_public_answer(submission) if submission.result.ok else ""
    except (ValueError, TypeError, KeyError):
        return ""


def _fact_lines(ledger: Any) -> List[str]:
    rows = [it for it in ledger.items if it.kind == "measured" and it.confirmed and it.summary]
    platform = [it for it in rows if it.category == INSPECT_CATEGORY]
    other = [it for it in rows if it.category != INSPECT_CATEGORY]
    # 优先保留专项补查、风险与对应的复测值，避免前几条基础清单挤掉本次检查的重点。
    def priority(it):
        if getattr(it, "source", "").startswith("record:gaussdb-whitelist") and it.metric:
            return 0
        if "发现 " in it.summary or any(k in it.summary for k in (
                "阻塞", "idle in transaction", "空闲事务", "执行计划", "内存压力", "复制槽")):
            return 1
        return 2
    other.sort(key=priority)
    return ["- %s" % it.summary[:200] for it in (other[:MAX_FACTS - min(3, len(platform))] + platform[:3])]


def _section(title: str, lines: Sequence[str]) -> str:
    return "**%s**\n\n%s" % (title, "\n".join(lines)) if lines else ""


def known_facts_body(ledger: Optional[Any], state: Mapping[str, Any]) -> str:
    facts = _fact_lines(ledger) if ledger is not None else []
    gaps = ["- %s" % attention.label(str(u)) for u in state.get("unchecked") or ()]
    parts = [NO_CONCLUSION, _section("已查实", facts or ["- 本次没有取到可用的实测数据"]), _section("还没查完", gaps)]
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
    answer = _public_answer(ledger, pack) if ledger is not None else ""
    if answer:
        decision = closing.decide(ledger, pack, state)
        value = closing.status_of(state, decision, fallback=True)
        gaps = _section("还没查完", ["- " + str(g) for g in state.get("unchecked") or ()])
        body = "\n\n".join(p for p in (_verdict_line(state), answer, gaps, _human_section(decision.human)) if p)
    elif ledger is not None and closing.impact.current(ledger, state.get("alert_verdict")):
        decision = closing.decide(ledger, None, state)
        value = closing.status_of(state, decision, fallback=True)
        body = "\n\n".join((_verdict_line(state), "已确认当前影响：" + decision.graded[0].title + "。",
                            known_facts_body(ledger, state), _human_section(decision.human)))
    else:
        decision = closing.Decision("failed", "none", str(state.get("alert_verdict") or "n/a"),
                                    (TIMEOUT_HUMAN,))
        value = closing.status_of(state, decision, fallback=True, status="failed")
        body = "\n\n".join(p for p in (known_facts_body(ledger, state), _human_section(decision.human)) if p)
    st.write(work, value)
    workdir.updated_state(work, phase="fallback", status=value.to_dict(), unchecked=list(value.unchecked),
                          readings=state.get("readings", []),
                          **closing.report_details(decision))
    if ledger is not None:
        try:
            workdir.copy_ledger(work, str(state.get("ledger") or ""), ledger.pack_detail_file)
        except OSError as exc:
            print("warn: 巡检兜底未能更新台账副本（%s）" % type(exc).__name__, file=sys.stderr)
    closing.release(work, state)
    return 0, st.with_comment(body, value)
