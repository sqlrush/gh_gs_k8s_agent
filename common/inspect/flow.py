"""巡检 start:第 0–2 轮编排,产出证据台账、state.json 与巡检首诊回执(设计 §3.3)。

  第 0 轮  校验触发(不合格 → 被拒)、并发保护(超限 → 繁忙)、判级、按触发填槽、登录(失败 → failed)
  第 1 轮  几路并行:首诊全开采集 / 平台探查 / 告警核实 / 日检的整体体检(rounds.round_one)
  第 2 轮  时间槽为空时拐点定位(rounds.round_two)
  建账     首诊包 → 台账,打巡检标记,记入平台与分析事实,追加体检条目;首诊记下过了告警档的内存挤占时
           补跑一次内存分析(mem_round),落盘并拷进工作目录
  回执     巡检头 + 诊断首诊回执(命令都指向 inspect.py)

同一会话重复 start 时直接重放第一次的回执,不重复取证(模型偶尔会重跑第一步)。
"""
from __future__ import annotations

import dataclasses
import pathlib
import sys
import time
import traceback
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import config as gconfig
from ..evidence.ledger import save_ledger
from ..triage import budget
from . import (analysis, asked, call_gaps, connect, digest, ending, factlog, health_round, levels, lock as lockmod, mem_round,
               platform_probe, readings, receipt, rounds, seed, slots, workdir)
from .facts import SLOT_TIME
from .trigger import Trigger, TriggerError, normalized as normalized_trigger, parse as parse_trigger

ROUND_NAMES = {"首诊": "triage", "首诊（告警时段）": "triage", "平台探查": "platform_probe", "告警核实": "alertcheck",
               "拐点定位": "onset", rounds.ASKED_NAME: "asked_metrics", health_round.ROUND_NAME: health_round.UNCHECKED_NAME}
PHASE_STARTED = "started"


@dataclasses.dataclass(frozen=True)
class Runtime:
    env: Mapping[str, str]
    login_script: str
    script_path: str


@dataclasses.dataclass(frozen=True)
class Gathered:
    """第 1、2 轮的产出,建账与回执共用。"""
    one: rounds.RoundOne
    onset: Optional[analysis.Bridged]
    profile: analysis.Bridged
    mgmt: Any


def start(raw: str, rt: Runtime, given_db: str = "") -> Tuple[int, str]:
    """given_db:智能体读原话得出的业务库名(start --database),原话里没有的不用(connect.resolve_target)。"""
    session = workdir.session_info(rt.env)
    root = workdir.work_root(rt.env)
    work = workdir.ensure(workdir.work_dir(root, session.id))
    workdir.save_trigger(work, normalized_trigger(raw))
    replay = _replay(work)
    if replay:
        return 0, replay
    try:
        trig = parse_trigger(raw, connect.known_names())
        target = connect.resolve_target(trig, mode=gconfig.mode(), aliases=_aliases(), given_db=given_db)
    except (TriggerError, connect.TargetError) as exc:
        return ending.rejected(work, session, _guess_instance(raw), str(exc))
    limit = budget.inspect_limit_s(trig.deadline_s)
    held = lockmod.acquire(root, trig.instance, session.id, limit, limit=lockmod.max_concurrent(rt.env))
    if not held.ok:
        return ending.busy(work, session, trig.instance, held.message(lockmod.max_concurrent(rt.env)))
    try:
        return 0, _inspect(work, session, trig, target, limit, rt)
    except connect.LoginError as exc:
        lockmod.release(root, session.id)
        return ending.failed(work, session, trig.instance, str(exc), unchecked=("login",))
    except Exception as exc:          # noqa: BLE001 —— 编排自身的意外:细节进标准错误,对外按 failed 收口
        traceback.print_exc(file=sys.stderr)
        lockmod.release(root, session.id)
        return ending.failed(work, session, trig.instance, "巡检编排出错（%s）" % type(exc).__name__)


def _replay(work: pathlib.Path) -> str:
    try:
        state = workdir.load_state(work)
    except ValueError:
        return ""
    if state.get("phase") == ending.PHASE_CLOSED and isinstance(state.get("status"), Mapping):
        from . import status as st
        value = st.InspectStatus.from_dict(state["status"])
        return st.with_comment(str(state.get("body") or "本次巡检已收口。"), value)
    return str(state.get("receipt") or "") if state.get("phase") == PHASE_STARTED else ""


def _aliases() -> Sequence[Any]:
    try:
        return tuple(gconfig.instance_aliases())
    except Exception:                 # noqa: BLE001 —— 别名配置读不到时只认 IP,不让触发因此被拒
        return ()


def _guess_instance(raw: str) -> str:
    """被拒时文件夹名里的实例:原文能认出 IP 就用,认不出留空(命名规则写「无实例」)。"""
    from .trigger import find_instance
    try:
        return find_instance(raw or "", ()) or ""
    except Exception:                 # noqa: BLE001
        return ""


def _gather(trig: Trigger, level: levels.Level, opened: connect.Opened, handle: str, board: slots.SlotBoard,
            limit: float, used_s: float, run: Optional["Run"] = None) -> Tuple[Gathered, str, str]:
    from ..kb import config as kbconfig
    tz = str(getattr(getattr(opened.profile, "version_layer", None), "db_timezone", "") or "")
    begin, end = rounds.window_of(trig, tz)
    profile = analysis.build_profile(level.code, trig.text, trig.alert, trig.hints)
    kb_dir = kbconfig.resolve_kb_dir(None)
    inputs = rounds.Inputs(trigger=trig, level=level.code, runner=opened.runner, instance_key=opened.instance_key,
                           env_profile=opened.profile, handle=handle, profile=profile.value,
                           mgmt=connect.mgmt_session(opened),
                           begin=begin, end=end, kb_dir=kb_dir if kb_dir.is_dir() else None,
                           skills_dir=run.skills_dir if run is not None else "",
                           child_env=run.child_env if run is not None else None)
    b1, b2 = rounds.budgets(limit, used_s)
    one = rounds.round_one(inputs, b1)
    need_onset = board.get(SLOT_TIME).state == slots.EMPTY and b2 > 0
    onset = rounds.round_two(inputs, b2) if need_onset else None
    return Gathered(one, onset, profile, inputs.mgmt), begin, end


def _unchecked(g: Gathered) -> Tuple[List[str], List[str]]:
    """(状态注释里的名字, 回执里的说明行):没查成的管控接口、降级的库内脚本、没做成的取证路。"""
    names: List[str] = []
    lines: List[str] = []
    covered = list(g.mgmt.coverage()) if g.mgmt is not None else []
    for cov in covered:
        if not cov.ok:
            names.append(cov.api)
            lines.append(cov.line())
    if g.mgmt is None and g.one.probe.failed:
        names.append(platform_probe.NO_SESSION_NAME)
        lines.append(platform_probe.NO_SESSION_LINE % len(g.one.probe.failed))
    # 覆盖账本里没有的探查失败(时间不够没调、适配层抛了异常):同样按登记名记,不能静默丢掉
    seen = {cov.api for cov in covered}
    for out in (g.one.probe.failed if g.mgmt is not None else ()):
        if out.api not in seen:
            seen.add(out.api)
            names.append(out.api)
            lines.append(out.unchecked_line())
    pack = g.one.pack
    for text in (getattr(pack, "skipped_items", ()) or ()):
        head = str(text).split(":", 1)[0].strip()
        names.append(head)
        lines.append(str(text))
    failures = list(g.one.failures) + ([("拐点定位：" + g.onset.error)] if g.onset and not g.onset.ok else [])
    for text in failures:
        names.append(ROUND_NAMES.get(text.split("：", 1)[0], text.split("：", 1)[0]))
        lines.append(text)
    return list(dict.fromkeys(names)), list(dict.fromkeys(lines))


def _not_run(g: Gathered) -> Tuple[str, ...]:
    """_unchecked 里本次没执行的接口:有管控会话、取证时间内没来得及调(called=False)。收尾写「本次未执行」,
    不当成调用报错(call_gaps)。没有管控会话时整体记成 mgmt,那是授权 / 配置问题,不在这里。"""
    if g.mgmt is None:
        return ()
    covered = {cov.api for cov in g.mgmt.coverage()}
    return tuple(dict.fromkeys(out.api for out in g.one.probe.failed if not out.called and out.api not in covered))


def _verdict(trig: Trigger, g: Gathered) -> Tuple[str, str]:
    alert = g.one.alert
    if alert is None or not alert.ok:
        return "n/a", ("告警核实没做成" if rounds.needs_verify(trig) else "")
    value = alert.value
    return str(getattr(value, "verdict", "n/a") or "n/a"), str(getattr(value, "basis", "") or "")


def _facts(g: Gathered) -> Tuple[Any, ...]:
    out = list(g.one.probe.facts) + list(g.one.attribution)
    if g.one.alert is not None:
        out += analysis.facts_of(g.one.alert)
    out += g.one.asked.facts
    if g.onset is not None:
        out += analysis.facts_of(g.onset)
    return tuple(out)


def _claims(board: slots.SlotBoard, facts: Sequence[Any]) -> Tuple[Dict[str, Any], ...]:
    out = [{"slot": e.slot, "summary": slots.claim_text(e.basis[0]), "source": "trigger"} for e in board.entries
           if e.state == slots.CLAIMED and e.basis]
    return tuple(out + [factlog.claim_dict(f) for f in factlog.claimed(facts)])


@dataclasses.dataclass(frozen=True)
class Run:
    """一次巡检的固定上下文:触发、目标、级别、时限与登录结果。"""
    work: pathlib.Path
    session: workdir.SessionInfo
    trig: Trigger
    target: connect.Target
    level: levels.Level
    limit: float
    login: connect.Login
    opened: connect.Opened
    role: str
    version: str
    skills_dir: str = ""                         # 日检第 1 轮跑体检用的技能目录
    child_env: Optional[Mapping[str, str]] = None


@dataclasses.dataclass(frozen=True)
class Summary:
    """第 1、2 轮取证汇总成的结论素材:建账、回执、state.json 共用。"""
    gathered: Gathered
    begin: str
    end: str
    names: Tuple[str, ...]
    lines: Tuple[str, ...]
    verdict: str
    basis: str
    facts: Tuple[Any, ...]
    onset_line: str
    claims: Tuple[Dict[str, Any], ...]
    not_run: Tuple[str, ...] = ()        # names 里本次没执行的(时间内没来得及调的接口、没跑的分析)

    @property
    def onset_found(self) -> bool:
        onset = self.gathered.onset
        return bool(onset and onset.ok and getattr(onset.value, "found", False))


def _connect(work: pathlib.Path, session: workdir.SessionInfo, trig: Trigger, target: connect.Target,
             limit: float, rt: Runtime) -> Run:
    login = connect.login(rt.login_script, target, env=rt.env)
    if target.guess and connect.UNLISTED in login.text:
        target = connect.without_guess(target)
        login = connect.login(rt.login_script, target, env=rt.env)
    opened = connect.open_session(login.handle)
    return Run(work, session, trig, target, levels.classify(trig), limit, login, opened,
               connect.role_of(login.role, opened.profile), connect.version_of(opened.profile),
               skills_dir=health_round.skills_dir_of(rt.script_path),
               child_env=dict(rt.env))


def _summarize(run: Run, board: slots.SlotBoard) -> Summary:
    g, begin, end = _gather(run.trig, run.level, run.opened, run.login.handle, board, run.limit,
                            ending.elapsed_s(run.session), run)
    names, lines = _unchecked(g)
    verdict, basis = _verdict(run.trig, g)
    facts = _facts(g)
    onset_line = analysis.onset_text(g.onset.value) if g.onset is not None and g.onset.ok else ""
    return Summary(g, begin, end, tuple(names), tuple(lines), verdict, basis, facts, onset_line,
                   _claims(board, facts), not_run=_not_run(g))


def _topics(profile: analysis.Bridged) -> List[str]:
    """台账标记里的画像主题:候选原因按它开关(不再按原话拦「搜索类短问题」);画像没做成时全开。"""
    from ..triage import switches as tsw
    topics = getattr(profile.value, "topics", None) if profile.ok else None
    return sorted(topics if topics else tsw.ALL_TOPICS)


def _inspect_window(run: Run, sm: Summary) -> Dict[str, str]:
    """巡检自己的时间窗(台账标记,证据时间核对用):只有告警起点时终点开放(首诊截到收到触发的时刻,
    巡检进行中补采到的仍激活告警可能更晚)。"""
    return {"begin": sm.begin, "end": "" if rounds.open_ended(run.trig) else sm.end}


MEM_RESERVE_S = 30.0          # 建账时补跑内存分析,给模型取证、提交与写作至少留这么久


def _mem_budget(run: Run) -> float:
    return budget.inspect_render_deadline_s(run.limit) - ending.elapsed_s(run.session) - MEM_RESERVE_S


def _ledger_of(run: Run, sm: Summary) -> Tuple[Any, pathlib.Path, str]:
    mark = seed.marker(session_id=run.session.id, work=str(run.work), deadline_s=run.limit, level=run.level.code,
                       instance=run.trig.instance, db=run.target.database,
                       window=_inspect_window(run, sm), alert_verdict=sm.verdict, alert_basis=sm.basis,
                       onset=sm.onset_line, sparse=run.level.sparse, unchecked=list(sm.names),
                       claims=list(sm.claims), topics=_topics(sm.gathered.profile))
    ledger, _ids = seed.build(sm.gathered.one.pack, instance_key=run.opened.instance_key, handle=run.login.handle,
                              env_summary="", query_text=rounds.query_text(run.trig),
                              started_s=run.session.created_s, mark=mark, facts=sm.facts)
    if "复制槽" in run.trig.text or "wal" in run.trig.text.lower():
        ledger = readings.login_slots(ledger, run.opened.profile)
    ledger, _health_ids = health_round.apply(ledger, sm.gathered.one.health)
    ledger, _mem_ids, mem_note = mem_round.supplement(ledger, run.skills_dir, run.login.handle, _mem_budget(run),
                                                      env=run.child_env)
    path = save_ledger(ledger).resolve()
    workdir.copy_ledger(run.work, str(path), ledger.pack_detail_file)
    return ledger, path, mem_note


ATTRIBUTION_LINE = "程序对齐的库外负荷归因（可作确证的因果链）：%s"


def _findings(one: rounds.RoundOne) -> Tuple[str, ...]:
    """回执「平台发现」:口径不一致时合成的归因记录排最前(回执超长按条数截时它最该留下),其后是平台探查各项。"""
    return tuple(ATTRIBUTION_LINE % f.summary for f in one.attribution) + tuple(one.probe.lines())


def _health_lines(run: Run, ledger: Any) -> Tuple[str, ...]:
    """回执「健康检查」一段:日检才有。跑成了列关键健康数字与发现;没跑成交给「查不了的部分」,这里只点一句。"""
    if not health_round.wanted(run.trig, run.level.code):
        return ()
    ids = health_round.health_ids(ledger)
    if not ids:
        return (receipt.HEALTH_MISSING,)
    head = receipt.HEALTH_DONE % (ids[0], ids[-1], len(ids))
    samples = tuple("%s %s" % (it.id, it.summary) for it in ledger.items if it.source == "inspect.login_slots")
    if samples:
        samples += tuple("%s 体检复测 %s" % (it.id, it.value) for it in ledger.items
                         if it.id in ids and it.metric == "概况" and it.category == "Checkpoint / WAL / Archiving")
    return (head, *samples, *health_round.key_lines(ledger), *receipt.finding_lines(ledger, ids))


def _head(run: Run, sm: Summary, board: slots.SlotBoard, path: pathlib.Path, rt: Runtime,
          ledger: Any = None) -> receipt.Head:
    return receipt.Head(
        request=run.trig.text,
        instance=run.trig.instance, db=run.target.database, role=run.role, version=run.version,
        level=run.level.code, level_reason=run.level.reason, limit_s=run.limit,
        cutoff_s=budget.inspect_render_deadline_s(run.limit), elapsed_s=ending.elapsed_s(run.session),
        slot_line=slots.label_line(board), work=str(run.work), ledger_path=str(path), handle=run.login.handle,
        script_path=rt.script_path, verdict=sm.verdict if rounds.needs_verify(run.trig) else "",
        verdict_basis=sm.basis, onset=sm.onset_line,
        window=("%s ~ %s" % (sm.begin, _inspect_window(run, sm)["end"] or "此刻")) if sm.begin else "",
        findings=_findings(sm.gathered.one), unchecked=sm.lines,
        claims=tuple(c["summary"] for c in sm.claims),
        notes=tuple(n for n in (run.target.note, connect.switch_note(run.target, run.opened)) if n),
        asked=asked.phrase([f.values for f in sm.gathered.one.asked.facts]),
        health=_health_lines(run, ledger) if ledger is not None else (),
        memory=mem_round.context_lines(ledger) if ledger is not None else ())


def _inspect(work: pathlib.Path, session: workdir.SessionInfo, trig: Trigger, target: connect.Target,
             limit: float, rt: Runtime) -> str:
    run = _connect(work, session, trig, target, limit, rt)
    board = slots.absorb_login(slots.from_trigger(trig), run.role, run.version)
    sm = _summarize(run, board)
    ledger, path, mem_note = _ledger_of(run, sm)
    if mem_note:                  # 内存分析没做成:记进查不了的部分(不静默);时间不够没跑的记成本次没执行
        skipped = (mem_round.UNCHECKED_NAME,) if call_gaps.TIME_SHORT.search(mem_note) else ()
        sm = dataclasses.replace(sm, names=sm.names + (mem_round.UNCHECKED_NAME,), lines=sm.lines + (mem_note,),
                                 not_run=sm.not_run + skipped)
    board = slots.absorb_items(slots.absorb_facts(board, sm.facts), ledger.items)
    text = receipt.render(_head(run, sm, board, path, rt, ledger), sm.gathered.one.pack, ledger)
    workdir.save_state(work, _state(run, sm, board, path, text, ledger))
    return text


def _state(run: Run, sm: Summary, board: slots.SlotBoard, path: pathlib.Path, text: str,
           ledger: Any) -> Dict[str, Any]:
    return {
        "phase": PHASE_STARTED, "session": run.session.to_dict(), "instance": run.trig.instance,
        "db": run.target.database, "db_note": connect.switch_note(run.target, run.opened) or run.target.note,
        "role": run.role, "version": run.version, "level": run.level.code,
        "level_reason": run.level.reason, "trigger": run.trig.to_dict(), "slots": board.to_dict(),
        "alert_verdict": sm.verdict, "alert_basis": sm.basis, "onset": sm.onset_line, "onset_found": sm.onset_found,
        "unchecked": list(sm.names), call_gaps.NOT_RUN_KEY: list(sm.not_run), call_gaps.ERRORS_KEY: list(sm.lines),
        digest.MISSING_KEY: list(sm.gathered.one.asked.missing),
        "claims": list(sm.claims), "ledger": str(path), "handle": run.login.handle,
        "instance_key": run.opened.instance_key, "deadline_s": run.limit, "check_rounds": 0, "supplements": [],
        "probed": list(sm.gathered.one.probe.called),       # 调过的平台探查项:check 补采时不重复调
        "health_ids": list(health_round.health_ids(ledger)),  # 第 1 轮体检记进台账的编号(日检;没跑为空)
        "started_wall": time.time(), "receipt": text,
    }
