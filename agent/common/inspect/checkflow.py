"""inspect.py check 的读写与补调:读台账与 state.json → 充分性判定 → 不足时程序补调库外接口 → 给出库内补采命令。

库外补采在取证截止线前、最多两轮,补三类缺口(调哪几组、什么时间窗见 probe_plan.for_check):
  · 缺变化槽、范围槽;
  · 根因只有库内一类来源(设计 §3.3 第 4 轮「两类以上独立来源」):补能给出库外来源的数据 —— 变化槽的
    参数修改历史、任务、操作日志一律补,根因与语句有关时再补范围槽的平台 TopSql、慢 SQL(sufficiency.second_slots);
  · 告警核实为口径不一致(平台说高、库内不高):补库外负荷 —— 备份列表、任务、操作日志,往回 72 小时。
start 或前一轮已调过的(state.json 的 probed)不重复调。补到的事实与 start 时的平台事实同一口径记进台账
(source=api:<登记名>),没查成的按登记名记进「查不了的部分」。补调要用登录会话,按 state.json 里的会话句柄
重新选中;句柄失效(会话过期)时只给库内补采命令,不报错。

日检还没有体检实测(start 第 1 轮没跑成)时,时间够就由程序补跑一次整体体检(health_round,与
record -- gaussdb-health 同一条命令),记进台账与补采记录;补不成记进「查不了的部分」(health),
并给出补体检的命令 ——「健康」的结论要有体检读数为证,不能因为没查就交 healthy。不占补采轮次。
台账里有过了告警档的内存挤占(triage.running_mem)、还没有内存分析时,同样由程序补跑一次 memanalyze snapshot
(mem_round),记进台账与补采记录;补不成记进「查不了的部分」(memanalyze)。也不占补采轮次。
"""
from __future__ import annotations

import pathlib
import sys
import time
from typing import Any, List, Mapping, Sequence, Tuple

from ..triage import budget
from . import (call_gaps, closing, connect, ending, factlog, health_round, mem_round, platform_probe, probe_plan, slots,
               submit_block, sufficiency, workdir)

API_BUDGET_CAP_S = 30.0
API_BUDGET_FLOOR_S = 5.0
HEALTH_RESERVE_S = 10.0          # 补跑体检时给提交与写作留的时间
HEALTH_WHY = "日检补体检（check 程序补跑）"
CLOSED_PHASES = ("finished", "fallback", ending.PHASE_CLOSED)


def _candidates(ledger: Any) -> List[Mapping[str, Any]]:
    from ..triage.candidates import candidate_causes
    try:
        return list(candidate_causes(ledger.items, query_text=ledger.query_text, eval_window=ledger.eval_window,
                                     topics=ledger.topics))
    except (ValueError, TypeError, KeyError) as exc:
        print("warn: 候选原因没算出来（%s）" % exc, file=sys.stderr)
        return []


def supplement_probes(missing: Sequence[str], second: Sequence[str], done: Sequence[str] = (),
                      verdict: str = "") -> Tuple[platform_probe.Probe, ...]:
    """这一轮要补调的平台探查项(按组的顺序展开,去掉已调过的)。"""
    return tuple(p for _g, todo in probe_plan.pending(probe_plan.for_check(missing, second, verdict), done)
                 for p in todo)


def _probe_groups(mgmt: Any, pending: Sequence[Tuple[probe_plan.Group, Tuple[platform_probe.Probe, ...]]],
                  window: Mapping[str, Any], deadline: float) -> platform_probe.ProbeResult:
    out = platform_probe.ProbeResult()
    now = str(mgmt.now()) if hasattr(mgmt, "now") else ""
    for group, todo in pending:
        start, end = probe_plan.window_of(group, window.get("begin", ""), window.get("end", ""), now)
        out = out.merged(platform_probe.probe(mgmt, deadline, todo, start=start, end=end))
    return out


def _api_supplement(state: Mapping[str, Any], ledger: Any, pending: Sequence[Any],
                    remaining_s: float) -> Tuple[Any, List[str], List[str], Tuple[str, ...], Tuple[str, ...]]:
    """(新台账, 补到的事实说明, 新增的没查成接口, 这次真调了的探查项, 没查成里时间内没来得及调的接口)。
    没有可补的、时间不够或会话失效时原样返回。"""
    budget_s = min(API_BUDGET_CAP_S, remaining_s - API_BUDGET_FLOOR_S)
    if not pending or budget_s <= 0:
        return ledger, [], [], (), ()
    try:
        opened = connect.open_session(str(state.get("handle") or ""))
    except Exception as exc:          # noqa: BLE001 —— 会话过期等:库外补调做不了,库内补采命令照给
        print("warn: 会话不可用，库外补采跳过（%s）" % exc, file=sys.stderr)
        return ledger, [], [], (), ()
    from ..evidence.ledger import update_ledger
    mgmt = connect.mgmt_session(opened)
    if mgmt is None:
        return ledger, [], [platform_probe.NO_SESSION_NAME], (), ()
    window = (ledger.inspect.get("window") or {}) if ledger.inspect else {}
    result = _probe_groups(mgmt, pending, window, time.monotonic() + budget_s)
    path = str(state.get("ledger") or "")
    updated, _p = update_ledger(path, ledger, lambda cur: factlog.record(cur, result.facts)[0])
    failed = [o.api for o in result.failed]
    skipped = tuple(dict.fromkeys(o.api for o in result.failed if not o.called))
    return updated, result.lines(), failed, result.called, skipped


def _health_supplement(state: Mapping[str, Any], ledger: Any, remaining_s: float,
                       script_path: str) -> Tuple[Any, str, List[str]]:
    """(新台账, 补到的说明, 没做成的说明)。只在日检、台账里还没有体检实测时调用。"""
    from ..evidence.ledger import update_ledger
    try:
        rows = health_round.collect(health_round.skills_dir_of(script_path), str(state.get("handle") or ""),
                                    remaining_s - HEALTH_RESERVE_S)
    except health_round.HealthRoundError as exc:
        return ledger, "", ["%s：%s" % (health_round.ROUND_NAME, exc)]
    box: dict = {}

    def add(current: Any) -> Any:
        updated, ids = health_round.apply(current, rows)
        box["ids"] = ids
        return updated

    try:
        updated, _p = update_ledger(str(state.get("ledger") or ""), ledger, add)
    except (OSError, ValueError) as exc:
        return ledger, "", ["%s：台账没写进去（%s）" % (health_round.ROUND_NAME, exc)]
    ids = box.get("ids") or ()
    return updated, ("%s–%s 共 %d 条" % (ids[0], ids[-1], len(ids)) if ids else "没有新条目"), []


def _with_health(work: pathlib.Path, state: Mapping[str, Any], ledger: Any, remaining_s: float,
                 script_path: str) -> Tuple[Any, str, List[str]]:
    """日检缺体检时补跑并记账(补采记录、查不了的部分);不缺或不是日检原样返回。"""
    if not health_round.daily_state(state) or health_round.covered(ledger):
        return ledger, "", []
    before = {it.id for it in ledger.items}
    ledger, done, failed = _health_supplement(state, ledger, remaining_s, script_path)
    if done:
        added = [it.id for it in ledger.items if it.id not in before]
        entry = {"skill": health_round.SKILL, "why": HEALTH_WHY, "evidence_ids": added}
        workdir.updated_state(work, supplements=list(state.get("supplements") or []) + [entry])
    return ledger, done, failed


def _with_memory(work: pathlib.Path, state: Mapping[str, Any], ledger: Any, remaining_s: float,
                 script_path: str) -> Tuple[Any, str, List[str]]:
    """台账里有内存挤占、还没有内存分析时补跑并记账;不需要时原样返回。"""
    from ..evidence.ledger import update_ledger
    if not mem_round.wanted(ledger):
        return ledger, "", []
    try:
        rows = mem_round.collect(health_round.skills_dir_of(script_path), str(state.get("handle") or ""),
                                 remaining_s - HEALTH_RESERVE_S)
    except mem_round.MemRoundError as exc:
        return ledger, "", ["%s：%s" % (mem_round.ROUND_NAME, exc)]
    box: dict = {}

    def add(current: Any) -> Any:
        updated, ids = mem_round.apply(current, rows)
        box["ids"] = ids
        return updated

    try:
        ledger, _p = update_ledger(str(state.get("ledger") or ""), ledger, add)
    except (OSError, ValueError) as exc:
        return ledger, "", ["%s：台账没写进去（%s）" % (mem_round.ROUND_NAME, exc)]
    ids = list(box.get("ids") or ())
    entry = {"skill": "%s %s" % (mem_round.SKILL, " ".join(mem_round.ARGS)), "why": mem_round.WHY, "evidence_ids": ids}
    workdir.updated_state(work, supplements=list(workdir.load_state(work).get("supplements") or []) + [entry])
    return ledger, ("内存分析 %s–%s 共 %d 条" % (ids[0], ids[-1], len(ids)) if ids else ""), []


def _time_short(failed: Sequence[str]) -> bool:
    """体检 / 内存分析没做成的说明全是「时间不够，没有跑」:本次没执行,不是调用报错。"""
    return bool(failed) and all(call_gaps.TIME_SHORT.search(f) for f in failed)


def run(work: pathlib.Path, script_path: str) -> Tuple[int, str]:
    state, ledger = closing.load(pathlib.Path(work))
    if ledger is None:
        return 2, "error: 本次巡检还没有建立证据台账，先跑 start\n"
    if state.get("phase") in CLOSED_PHASES:
        return 0, "本次巡检已收口，不再补采。\n"
    limit = float(state.get("deadline_s") or budget.INSPECT_DEFAULT_LIMIT_S)
    remaining = budget.inspect_render_deadline_s(limit) - ending.elapsed_s(closing.session_of(state))
    used = int(state.get("check_rounds") or 0)
    ledger, health_done, health_failed = _with_health(work, state, ledger, remaining, script_path)
    ledger, mem_done, mem_failed = _with_memory(work, state, ledger, remaining, script_path)
    need_health = health_round.daily_state(state)
    board = slots.absorb_items(slots.SlotBoard.from_dict(state.get("slots") or {}), ledger.items)
    candidates = _candidates(ledger)
    report = sufficiency.assess(ledger, board, candidates=candidates, rounds_used=used, remaining_s=remaining,
                                need_health=need_health)
    supplemented: List[str] = []
    unchecked = list(dict.fromkeys(list(state.get("unchecked") or ())
                                   + ([health_round.UNCHECKED_NAME] if health_failed else [])
                                   + ([mem_round.UNCHECKED_NAME] if mem_failed else [])))
    not_run = list(dict.fromkeys(list(state.get(call_gaps.NOT_RUN_KEY) or ())
                                 + ([health_round.UNCHECKED_NAME] if _time_short(health_failed) else [])
                                 + ([mem_round.UNCHECKED_NAME] if _time_short(mem_failed) else [])))
    probed = list(state.get("probed") or ())
    last_round = False
    if not report.sufficient and not report.wrap_up:
        used += 1
        last_round = used >= sufficiency.MAX_CHECK_ROUNDS
        groups = probe_plan.for_check(report.missing, report.second_slots, str(state.get("alert_verdict") or ""))
        ledger, supplemented, failed, called, skipped = _api_supplement(state, ledger,
                                                                        probe_plan.pending(groups, probed), remaining)
        unchecked = list(dict.fromkeys(unchecked + failed))
        errored = set(failed) - set(skipped)            # 这一轮真调了、报错的:不再算没执行
        not_run = list(dict.fromkeys([n for n in not_run if n not in errored] + list(skipped)))
        probed = list(dict.fromkeys(probed + list(called)))
        board = slots.absorb_items(board, ledger.items)
        report = sufficiency.assess(ledger, board, candidates=_candidates(ledger), rounds_used=used,
                                    remaining_s=remaining, need_health=need_health)
    window = (ledger.inspect.get("window") or {}) if ledger.inspect else {}
    commands = sufficiency.record_commands(report.missing, script_path=script_path,
                                           ledger_path=str(state.get("ledger") or ""),
                                           handle=str(state.get("handle") or ""), begin=window.get("begin", ""))
    if report.health_missing:
        commands = ["`%s`" % health_round.record_command(script_path, str(state.get("ledger") or ""),
                                                         str(state.get("handle") or ""))] + commands
    workdir.updated_state(work, slots=report.board.to_dict(), check_rounds=used, unchecked=unchecked, probed=probed,
                          **{call_gaps.NOT_RUN_KEY: not_run})
    workdir.copy_ledger(work, str(state.get("ledger") or ""), ledger.pack_detail_file)
    text = sufficiency.render(report, commands, supplemented, last_round=last_round and remaining > 0,
                              health_done=health_done)
    text += "".join("- %s\n" % f for f in health_failed + mem_failed)
    text += "- 程序已补跑内存分析（库内）：%s\n" % mem_done if mem_done else ""
    collect_ok = remaining > 0 and (not report.wrap_up or last_round)
    return 0, text + "\n" + _submit(ledger, state, script_path, collect_ok)


def _submit(ledger: Any, state: Mapping[str, Any], script_path: str, collect_ok: bool = True) -> str:
    """输出末尾的提交块(按台账预填、本地过了证据门)。生成出错时说清楚,不让 check 失败、也不悄悄不给。"""
    try:
        return submit_block.block(ledger, state, script_path, collect_ok)
    except Exception as exc:          # noqa: BLE001 —— 预填只是帮手:出错照样交出 check 结论,并指回回执的提交块
        print("warn: 提交块没预填成（%s）" % exc, file=sys.stderr)
        return "### 提交块\n- 这次没能按台账预填（%s）：照首诊回执末尾的提交块提交。\n" % type(exc).__name__
