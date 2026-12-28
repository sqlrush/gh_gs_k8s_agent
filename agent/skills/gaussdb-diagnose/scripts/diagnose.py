#!/usr/bin/env python3
"""gaussdb-diagnose — 通用主诊统一入口脚本(triage / detail / merge-branches / confirm / render / trace / recheck / emergency)。

只读。核心约束:
  - 响应纪律: 以台账 started_at 为起点, 到本类截止线(分析类 150s, 首轮多线索的复合题自动延长到 260s / 搜索类 45s)仍未确证时先按潜在根因收口, 不成立再按 D3 模板收敛;
  - 五道硬门: render 强制过 common.evidence.gate.validate(), 失败最多退回 2 次(exit 2), 第 3 次走 D3 降级模板;
    离本轮收尾不到 30 秒(截止线短的按五分之一)时不再退回、当场收口(先按潜在根因, v1.7.2 rc9);
  - 应急模式: 一次并发完成先留证(<state_dir>/incidents/)与止血三查(阻塞链/Top SQL/近期 DDL);
  - 零连库回放: trace 仅读本地 ConclusionPack, 不触发任何数据库访问。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import time
from dataclasses import replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = pathlib.Path(__file__).resolve()
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common import access, action_risk, cli, config as gconfig, io_util, session as gsession  # noqa: E402
from common.config import ConfigError  # noqa: E402
from common.env_profile import store as ep_store  # noqa: E402
from common.evidence import (  # noqa: E402
    MAX_RETRIES, GateViolation,
    EvidenceItem,
    StructuredJudgment,
    append_items,
    build_critic_checklist,
    build_pack,
    elapsed_since_start,
    from_triage_pack,
    is_past_render_deadline,
    load_latest,
    load_ledger,
    merge_branch_results,
    needs_peer_review,
    prepare_submission,
    render_deadline_s,
    render_degraded_inconclusive,
    render_trace,
    save_ledger,
    save_pack,
    validate,
    update_ledger, with_retry_count,
)
from common.grmp.safe_call import SafeResult, format_unavailable, safe_run  # noqa: E402
from common.evidence.corrections import Correction  # noqa: E402
from common.evidence.submission import DefectCloseOut, waive_repeated_precedents  # noqa: E402
from common.evidence.gate import (  # noqa: E402
    excerpt_items, gap_hint_lines, mechanism_only_hint, proof_gap, proof_hint_lines, ready_proof,
)
from common.evidence import renderer  # noqa: E402
from common.evidence import skillrec  # noqa: E402
from common.evidence.public_answer import render_public_answer  # noqa: E402
from common.wl import missing_hold  # noqa: E402
from common.evidence import magnitude_hint, plan_gap, sqltune_gap  # noqa: E402
from common.evidence import probe_first, upgrade_hold  # noqa: E402
from common.kb import catalog as kbcatalog  # noqa: E402
from common.kb import config as kbconfig  # noqa: E402
from common.memory import store as mem_store  # noqa: E402
from common.triage.candidates import action_candidates, candidate_causes, fact_question  # noqa: E402
from common.triage.assessment import relative_window  # noqa: E402
from common.triage.reltime import absolute_times, future_begin, window_drift  # noqa: E402
from common import emergency as gemergency  # noqa: E402
from common import dbclock  # noqa: E402
from common.triage import compare as tcompare  # noqa: E402
from common.triage import hist_xact, reltime, lock_chain  # noqa: E402
from common.triage import emergency_hot  # noqa: E402
from common.triage import nextrec as tnextrec  # noqa: E402
from common.triage import vacuum_root as tvacuum  # noqa: E402
from common.triage import detail as tdetail  # noqa: E402
from common.triage import pack as tpack  # noqa: E402
from common.triage import summary as tsummary  # noqa: E402
from common.triage import pending as tpending  # noqa: E402
from common.triage import runtime_plan as truntime  # noqa: E402
from common.triage import kb_requery  # noqa: E402
from common.triage import waiter_digest  # noqa: E402
from common.triage import must_check as tmust  # noqa: E402
from common.triage import must_check_run as tmc_run  # noqa: E402
from common.triage import checked_submission as tchecked  # noqa: E402
from common.triage import change_lead as tchange_lead  # noqa: E402
from common.triage import autologin as tautologin  # noqa: E402


def _read_json_input(path_or_dash: str) -> Any:
    if path_or_dash == "-":
        raw = sys.stdin.read()
    else:
        raw = pathlib.Path(path_or_dash).read_text(encoding="utf-8")
    return json.loads(raw)


def _read_judgment_input(path_or_dash, changes):
    text = sys.stdin.read() if path_or_dash == "-" else pathlib.Path(path_or_dash).read_text(encoding="utf-8")
    raw = text.lstrip("\ufeff").strip()
    fenced = re.fullmatch(r"`{3}(?:json)?\s*\n(.*)\n`{3}", raw, flags=re.I | re.S)
    if fenced:
        changes.append(Correction("judgment", "", "", "已移除 JSON 外层代码围栏"))
        raw = fenced[1]
    return json.loads(raw)


def _resolve_runner_and_key(conn_name: Optional[str], *, timeout: Optional[float] = None) -> Tuple[Any, str, Any]:
    runner = access.for_conn(conn_name, timeout=timeout)
    conn = getattr(runner, "conn", None)
    if conn is None:
        try:
            conn = gconfig.resolve(conn_name)
        except ConfigError:
            conn = None
    inst_key = ep_store.instance_key_for(conn) if conn is not None else (gsession.current_handle() or "default")
    profile = ep_store.load_profile(inst_key)
    return runner, inst_key, profile


def _resolve_instance_key_readonly(instance_key: Optional[str], conn_name: Optional[str]) -> str:
    if instance_key:
        return instance_key.strip()
    try:
        conn = gconfig.find(conn_name) if conn_name else None
        if conn is not None:
            return ep_store.instance_key_for(conn)
    except ConfigError:
        pass
    # 与首诊存结论包用同一个键(会话里的连接 → 实例 + 库)。会话已过期时抛 ConfigError,由 main 提示重新登录:
    # 退回别的键只会报「没有历史结论」,把「该重新登录」说成了「没排查过」。
    conn = gsession.current()
    return ep_store.instance_key_for(conn) if conn is not None else "default"


def _load_kb_catalog(kb_arg: Optional[str]) -> Optional[kbcatalog.Catalog]:
    kb_path = kbconfig.resolve_kb_dir(kb_arg)
    if not kb_path.is_dir():
        return None
    try:
        return kbcatalog.load(kb_path)
    except (OSError, ValueError, RuntimeError) as exc:
        print("warn: 加载本地知识库目录失败(%s)" % exc, file=sys.stderr)
        return None


def _db_clock_now(profile: Any):
    """库此刻的钟点(登录建档时测得的偏移推算,不连库);档案里没有偏移时 None(不拿本机时间冒充库时刻)。"""
    if profile is None:
        return None
    try:
        at, basis = dbclock.db_now(profile)
    except (TypeError, ValueError, OverflowError):   # 档案里的偏移形状不对:当作取不到,不拦
        return None
    return at if basis == dbclock.LABEL_DB else None


def _window_on_db_clock(args: argparse.Namespace, profile: Any, db_timezone: str) -> bool:
    """所给时段按库钟核对(1.7.2 rc7,模型常拿容器的 date 换算时段):起点晚于库此刻时报错、返回 False;
    问题原文能换算出时段、而所给时段与它差得多时只提醒。库此刻取不到(档案里没有测得的偏移)时两条都不做。"""
    db_now = _db_clock_now(profile)
    if db_now is None or not (args.begin_time or args.end_time):
        return True
    future = future_begin(args.begin_time or "", db_now)
    if future:
        print("error: %s" % future, file=sys.stderr)
        return False
    drift = window_drift(args.begin_time or "", args.end_time or "", relative_window(args.query or "", db_timezone),
                         db_now)
    if drift:
        print("warn: %s" % drift, file=sys.stderr)
    return True


def _cmd_triage(args: argparse.Namespace) -> int:
    # 首诊自带登录(v1.7.7):点名了目标时先登录;没点名时先按现有会话 / 连接取,取不到(未登录)才按默认实例登录
    explicit = bool(args.alias or args.ip or args.database)
    if explicit and not _autologin(args):
        return 2
    try:
        runner, inst_key, profile = _resolve_runner_and_key(args.conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        if explicit or args.conn or gsession.current_handle():
            print("error: %s" % exc, file=sys.stderr)
            return 2
        if not _autologin(args):
            return 2
        try:
            runner, inst_key, profile = _resolve_runner_and_key(args.conn, timeout=args.timeout)
        except (ConfigError, access.AccessError) as again:
            print("error: %s" % again, file=sys.stderr)
            return 2
    if getattr(args, "query_stdin", False):
        args.query = sys.stdin.read().strip()
    db_timezone = getattr(getattr(profile, "version_layer", None), "db_timezone", "")
    try:   # <N>m-ago、now 这类相对此刻的写法换成数据库所在时区的绝对时间
        args.begin_time, args.end_time = absolute_times(args.begin_time or "", args.end_time or "", db_timezone)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.begin_snap is None and args.end_snap is None and args.end_time:
        args.begin_time, args.end_time = hist_xact.normalize_day(
            args.query or "", args.begin_time, args.end_time, _db_clock_now(profile) or reltime.local_now(db_timezone))
    if not _window_on_db_clock(args, profile, db_timezone):
        return 2
    if not (args.begin_time or args.end_time or args.begin_snap is not None or args.end_snap is not None):
        args.begin_time, args.end_time = relative_window(args.query or "", db_timezone)
    kb_dir = kbconfig.resolve_kb_dir(args.kb)
    tier = "fast" if str(args.tier or "").strip().lower() == "quick" else args.tier
    handle = gsession.current_handle() or ""
    pack = tpack.collect_triage(
        runner,
        query_text=args.query or "",
        intent=args.intent,
        tier=tier,
        env_profile=profile,
        instance_key=inst_key,
        session_handle=handle,
        kb_dir=kb_dir if kb_dir.is_dir() else None,
        begin_snap=args.begin_snap,
        end_snap=args.end_snap,
        base_begin_snap=args.base_begin_snap,
        base_end_snap=args.base_end_snap,
        begin_time=args.begin_time or "",
        end_time=args.end_time or "",
        window_seconds=float(args.window_seconds or 0.0),
        wdr_requested=bool(args.wdr_requested),
        memory_pressure=bool(args.memory_pressure),
        timeout_s=max(1.0, float(args.timeout if args.timeout is not None else 10.0)),
    )
    summary_txt = tsummary.render_triage_summary(pack)
    ledger = from_triage_pack(pack, triage_summary=summary_txt.splitlines()[0] if summary_txt else "",
                              query_text=args.query or "", session_handle=handle)
    ledger_path = save_ledger(ledger).resolve()
    # 首诊内置必查(v1.7.7,common/triage/must_check.py):按问题类型当场跑只读检查,输出插在提交块之前。
    # 摘要、提交块与白名单检索提示在必查之后生成(v1.7.8,common/triage/checked_submission.py):原先先生成,
    # 必查已执行的条目、已凑齐的确证条件都进不了提示和提交块
    checked = _must_checks(args, pack, ledger, ledger_path, handle)
    stdout, submission = tsummary.triage_stdout_parts(
        pack, str(ledger_path), session_handle=handle, script_path=os.path.abspath(__file__))
    # 问写入停了、维护或升级之后、没发版却变了时(v1.7.8,common/triage/change_lead.py):补取变更的命令排在必查之前,
    # 写明用途;给了它就不再在提交块前另给补取参数变化的那条(同一个技能)
    lead = _change_lead(args.query or "", stdout, str(ledger_path), handle)
    after = ""
    if checked is not None:
        stdout = tmc_run.drop_executed(stdout, tmc_run.superseded(checked), lambda argv: tnextrec.command(
            tnextrec.Suggestion(tuple(argv), ""), "python3 " + os.path.abspath(__file__), str(ledger_path), handle),
            tsummary.RECORD_HINT)
        # 首诊已有候选时并入必查模板里新增的根因与处置(v1.7.7):原先整份不用,plan-branch 记下的计划证据进不了提交块
        final_submission = tmc_run.final_submission(submission, checked.seeds, has_candidates=bool(pack.candidate_causes))
        # 首诊没有候选、必查读数让台账有了候选或现成确证组合时,提交块按台账现算(过本地证据门预检)
        after = "" if pack.candidate_causes or not checked.executed else tchecked.submission_after(
            _ledger_after_checks(ledger_path), str(ledger_path), handle, os.path.abspath(__file__), original=submission)
        final_submission = after or final_submission
        stdout = tmc_run.compose(stdout, submission, lead + checked.text, final_submission)
        submission = final_submission
    # 白名单检索提示(v1.7.2):一句短话,放在提交块之前,不计入首诊输出的字节上限(摘要与提交块一字不动);
    # 只在证据不足、且没有核实候选(摘要里没有「已核实证据组」,必查之后台账也没有候选或现成组合)时给;
    # 必查已执行了白名单条目时改说那几条已执行、不要重跑
    hint = ("" if checked is not None else lead) + tchecked.whitelist_hint(wl_search_hint(
        pack.stop_decision.code, args.query or "", str(ledger_path), verified=bool(pack.candidate_causes) or bool(after)),
        checked)
    # 参数变化没取数、问题拿平时作对照时点名补取(v1.7.3 rc8,common/triage/nextrec.py):同样不计入字节上限
    hint += "" if lead else tnextrec.guc_tail(pack, "python3 " + os.path.abspath(__file__), handle, str(ledger_path))
    if args.format == "json":
        print(json.dumps({
            "ledger_file": str(ledger_path),
            "pack": waiter_digest.compact_pack(pack.to_dict()),
            "judgment_template": tsummary.build_judgment_template(pack),
        }, ensure_ascii=False, indent=2))
    else:
        print(with_wl_hint(stdout, submission, hint), end="")
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        clock = {"call": call, "ledger_id": ledger.ledger_id, "deadline_ms": _deadline_ms(ledger, render_deadline_s(ledger)),
                 "require_submission": not fact_question(args.query or "") and pack.stop_decision.code != "STOP_HEALTH_NO_DRILLDOWN",
                 "ledger_file": str(ledger_path), "compound": bool(ledger.compound_leads),
                 "session": gsession.current_handle() or "",
                 # 实例指纹(实例 + 诊断库的键名取哈希,不带地址):一题问到几个实例时,插件按它分清是不是同一实例重跑的首诊
                 "instance": hashlib.sha256(str(inst_key).encode()).hexdigest(),
                 # 首诊回包末尾那段提交块的原文(逐字相同),插件把它附在「还没通过证据门」的提醒里
                 "submission": submission}
        # 单一已确证原因、无需分支和知识库取舍时，可把首诊自己的模板原样交给证据门。
        if (pack.stop_decision.code == "STOP_EXPLAINED" and len(pack.candidate_causes) == 1
                and pack.dispatch_plan and not pack.dispatch_plan.branches
                and not any(pack.kb_hits.values())):
            clock["direct_judgment"] = tsummary.build_judgment_template(pack)
        if (clock["require_submission"] and not pack.candidate_causes and not ledger.compound_leads
                and handle and args.intent == "diagnose" and args.format == "md"):
            from common.wl import settings as wl_settings
            cfg = wl_settings.load()
            done = set(checked.done) if checked is not None else set()
            if not cfg.inspect:
                # 首诊里已经按同一类型查过的(白名单类、同一项补查),插件不再自动补一次
                if (cfg.allowed("search") and pack.stop_decision.code in (WL_HINT_STOP, "STOP_DB_NORMAL")
                        and not done & tmust.LOOKUP_KINDS):
                    clock["catalog_search"] = True
                if pack.stop_decision.code in (WL_HINT_STOP, *_CONTINUE):
                    first = tsummary.first_read(pack)
                    clock["first_read"] = () if first and tuple(first) in checked_argv(checked) else first
        print("GSDB_TRIAGE_CLOCK " + json.dumps(clock, separators=(",", ":")), flush=True)
    return 0


def _autologin(args: argparse.Namespace) -> bool:
    """没有会话(或追问换了实例)时首诊自己登录(common/triage/autologin.py):登录段打在首诊输出最前面。
    登录失败返回 False(原因已写到标准错误);不需要登录时返回 True。"""
    try:
        aliases = gconfig.instance_aliases()
    except ConfigError:
        aliases = []
    current = gsession.current_handle() or ""
    try:
        conn = gsession.current() if current else None
    except ConfigError:
        conn = None
        if not (args.alias or args.ip or args.database):
            return True               # 句柄已过期又没说目标:不猜实例,照旧由取数报「重新登录」
    if not tautologin.needed(args, current, conn, aliases):
        return True
    script = pathlib.Path(__file__).resolve().parents[2] / "gaussdb-login" / "scripts" / "login.py"
    got = tautologin.login(tautologin.target_of(args, conn), str(script), aliases=aliases)
    if not got.handle:
        print(got.error, file=sys.stderr)
        return False
    tautologin.select(got.handle)
    args.session = got.handle
    print(got.banner, end="", file=sys.stdout if args.format == "md" else sys.stderr, flush=True)
    return True


def _change_lead(query: str, shown: str, ledger_path: str, handle: str) -> str:
    """必查之前补取近期变更的两行(以换行结尾);别的问法、record 用不了该技能、回包里已有同一条命令时为空串。"""
    command = tnextrec.command(tnextrec.Suggestion(tchange_lead.ARGV, tchange_lead.PURPOSE),
                               "python3 " + os.path.abspath(__file__), ledger_path, handle)
    lines = tchange_lead.lead_lines(query, command, shown, tnextrec.available_skills())
    return "\n".join(lines) + "\n" if lines else ""


def _ledger_after_checks(ledger_path):
    """必查记过读数之后的台账(必查经 record 加锁写回同一文件);读不了时为 None(提交块照旧)。"""
    try:
        return load_ledger(str(ledger_path))
    except (OSError, ValueError) as exc:
        print("warn: 必查之后的台账读不了(%s)" % exc, file=sys.stderr)
        return None


def checked_argv(checked) -> set:
    """插件不必再提前补跑的 record 参数:首诊必查已执行的,检索给了申请或下一步时再加通用体检(must_check_run.superseded)。"""
    return {tuple(argv) for argv in (tmc_run.superseded(checked) if checked is not None else ())}


# 必查只在要交判断的诊断题、Markdown 回包、已登录时跑;首诊已解释、体检收敛、复合题、巡检不跑
_NO_MUST_CHECK = ("STOP_EXPLAINED", "STOP_HEALTH_NO_DRILLDOWN")
# 停止评估「CONTINUE」在回执里的停止码是空串(budget.STOP_NONE);摘要里才写成 CONTINUE
_CONTINUE = ("", "CONTINUE")


def _must_checks(args, pack, ledger, ledger_path, handle):
    """按问题类型挑出必查并当场执行(common/triage/must_check_run.py);不该跑或挑不出时返回 None。"""
    code = pack.stop_decision.code
    if (args.format != "md" or args.intent != "diagnose" or not handle or ledger.compound_leads
            or ledger.is_inspect or code in _NO_MUST_CHECK or fact_question(args.query or "")
            or os.environ.get("GSDB_MUST_CHECK", "1") == "0"):
        return None
    plan = getattr(pack, "dispatch_plan", None)
    branches = plan.branches if plan is not None and plan.mode == "single" and code in _CONTINUE else ()
    checks = tmust.plan(args.query or "", branches, tnextrec.available_skills())
    if pack.candidate_causes or code not in (WL_HINT_STOP, "STOP_DB_NORMAL"):
        checks = tuple(c for c in checks if not c.lookup)
    if checks and not _lookup_allowed():
        checks = tuple(c for c in checks if not c.lookup)
    if not checks:
        return None
    return _run_must_checks(checks, ledger, str(ledger_path), handle)


def _session_database() -> str:
    """本会话登录的业务库(Connection.database,必查的白名单条目 db_name / datname 参数填它);读不到返回空串。"""
    try:
        conn = gsession.current()
    except ConfigError:
        return ""
    return str(getattr(conn, "database", "") or "") if conn is not None else ""


def _lookup_allowed() -> bool:
    try:
        from common.wl import settings as wl_settings
        cfg = wl_settings.load()
        return not cfg.inspect and cfg.allowed("search") and cfg.allowed("run")
    except Exception:  # noqa: BLE001 —— 开关读不了时不自动检索,首诊照常
        return False


def _run_must_checks(checks, ledger, ledger_path, handle):
    script = os.path.abspath(__file__)
    skills_dir = pathlib.Path(script).parents[2]
    state = {"ledger": ledger}
    enrich = kb_requery.record_hook(kbconfig.resolve_kb_dir(None), entry="python3 " + script, ledger_path=ledger_path,
                                    session_handle=handle, available=tnextrec.available_skills)

    def update(fn):
        updated, _path = update_ledger(ledger_path, state["ledger"], fn)
        state["ledger"] = updated
        return updated

    def collect(argv, budget_s, cap):
        from common.triage import follow_read
        return follow_read.collect(["--", *argv], enabled=False, ledger=state["ledger"], ledger_ref=ledger_path,
                                   budget_s=budget_s, update=update, skills_dir=skills_dir, session=handle, dims=[],
                                   script_path=script, enrich=enrich, timeout_cap=cap)

    def plan_branch(sql_id, cap):
        until = int(time.time() + cap)
        argv = [sys.executable, script, "plan-branch", "--session", handle, "--ledger", ledger_path, sql_id,
                "--branch-deadline", str(until)]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=cap + 5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 3, "plan-branch 没有完成（%s）" % type(exc).__name__
        finally:
            state["ledger"] = load_ledger(ledger_path)
        return proc.returncode, proc.stdout

    runner = tmc_run.Runner(
        collect=collect,
        search=lambda need, cap, draft="": tmc_run.search(str(skills_dir), handle, ledger_path, need, cap, draft=draft),
        plan_branch=plan_branch,
        render_left=lambda: max(0.0, render_deadline_s(state["ledger"]) - elapsed_since_start(state["ledger"])),
        env=os.environ, database=_session_database(), ledger_items=lambda: state["ledger"].items)
    outcome = runner.run(checks)
    if outcome.skipped:
        try:
            update(lambda current: tmc_run.skipped_items(current, outcome.skipped))
        except (OSError, ValueError) as exc:
            print("warn: 必查跳过项没记进台账(%s)" % exc, file=sys.stderr)
    return outcome


# 首诊没有直接解释所报现象时的白名单检索提示(v1.7.2,rc5 R8)。1.7.2 rc7 改成不带整条命令的一句短话(不超过
# WL_HINT_MAX_BYTES 字节),也不计入首诊输出的字节上限:原先连同整条命令约 470 字节,首诊摘要大多已用满上限,
# 放得下才给的写法让它几乎不出现。台账路径就在提示上面一行(「台账文件：…」),检索后怎么做看检索输出的「下一步」。
# 首诊的字节上限(summary.stdout_budget)是给模型看的摘要预算(v1.6.0「≤2 KB 摘要、明细落盘」),下游插件不按它截断
# 工具输出(多候选时上限本就放宽到 MAX_MULTI_BYTES);提示单独受 WL_HINT_MAX_BYTES 约束,摘要与提交块仍守上限
# 措辞与 AGENTS.md「何时用」、白名单 SKILL.md 一致:能写出要读的视图就带草稿,写不出才只给现象原文作 --need
WL_SEARCH_HINT = "白名单：所报现象还没解释时检索一次（search --ledger 上面的台账；能写出视图就带草稿，写不出才用现象原文作 --need）"
WL_HINT_MAX_BYTES = 160
# 只在首诊证据不足、且候选里没有一条带实测支撑的方向时给(1.7.2 rc7 收窄)。去掉字节预算的限制后,原来的条件
# (停止码不是已解释 / 库正常 / 体检收敛)把 CONTINUE(首诊已有核实候选、正在派分支)也算作没解释:技能已经找到
# 方向的普通诊断也会被引去执行白名单条目或提交申请,违背「技能能解决的在技能里解决」。只说现象、技能取不到数据的
# 首诊(证据不足、没有核实候选)照样给
WL_HINT_STOP = "STOP_EVIDENCE_INSUFFICIENT"


def wl_search_hint(stop_code: str, query: str, ledger_path: str, env: Optional[Mapping[str, str]] = None, *,
                   verified: bool = False) -> str:
    """首诊证据不足(WL_HINT_STOP)、候选里没有一条带实测支撑的方向(verified 为假:首诊没列出已核实证据组)、
    不是事实问答、本环境允许白名单检索时给一行提示;否则空串。"""
    if stop_code != WL_HINT_STOP or verified or fact_question(query or "") or not ledger_path:
        return ""
    try:
        from common.wl import settings as wl_settings
        if not wl_settings.load(env).allowed("search"):
            return ""
    except Exception:  # noqa: BLE001 —— 开关模块读不了时不给提示,首诊照常
        return ""
    return WL_SEARCH_HINT + "\n"


def with_wl_hint(stdout: str, submission: str, hint: str) -> str:
    """提示放在末尾提交块之前(提交块仍是最后一段、逐字不变);没有提示时原样返回。"""
    if not hint:
        return stdout
    if submission and stdout.endswith(submission):
        return stdout[:len(stdout) - len(submission)] + hint + submission
    return stdout + ("" if stdout.endswith("\n") else "\n") + hint


def _record_runtime_plan(args) -> int:
    """--pid:仍在执行的会话此刻的运行态计划与索引目录记进台账(explain.py --pid 的输出不进台账,不能当证据)。"""
    cli.apply_session_arg(args)
    try:
        ledger = load_ledger(args.ledger)
        runner, key, _profile = _resolve_runner_and_key(None)   # gs_get_explain 很快；grmp 也设不了语句超时
        if key != ledger.instance_key:
            raise ConfigError("所选会话与诊断台账属于不同实例")
    except (OSError, ValueError, ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    work_mem = str((getattr(_profile, "param_layer", None) or {}).get("work_mem") or "")
    print(truntime.record(runner, args.ledger, ledger, args.pid, work_mem=work_mem), flush=True)
    return 0


def _cmd_plan_branch(args):
    """复用计划技能的只读入口，给主诊同时返回本次计划和对应处置。"""
    script = _HERE.parents[2] / "gaussdb-sqltune" / "scripts" / "sqltune.py"
    command = [sys.executable, str(script), "--ledger", args.ledger, "--format", "brief"]
    command += ["--sql-stdin"] if args.sql_stdin else [str(args.sql_id)]
    if args.session:
        command += ["--session", args.session]
    if args.branch_deadline is not None:
        command += ["--branch-deadline", str(args.branch_deadline)]
    code = _record_runtime_plan(args) if args.pid is not None else subprocess.run(command).returncode
    if code:
        return code
    ledger = load_ledger(args.ledger)
    choices = action_candidates(ledger)
    print(json.dumps({"action_candidates": choices}, ensure_ascii=False))
    # 回包里总带一条照抄即可执行的提交命令和判断样例;没有候选或处置编号时写清怎么交。
    handle = args.session or gsession.current_handle() or ""
    # 首诊还派了计划分支以外的分支(如变更追溯)时,模板标题改为先收齐那几支
    print(tsummary.ledger_submission(ledger, args.ledger, handle, choices, script_path=os.path.abspath(__file__),
                                     pending=tpending.other_branches(ledger)), end="")
    return 0


def _cmd_merge_branches(args: argparse.Namespace) -> int:
    try:
        ledger = _session_ledger(args)
        payload = _read_json_input(args.input)
    except (OSError, ValueError, ConfigError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    branches = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    before = len(ledger.items)
    updated, path = update_ledger(args.ledger, ledger, lambda current: merge_branch_results(current, branches))
    elapsed = elapsed_since_start(updated)
    remain = max(0.0, render_deadline_s(updated) - elapsed)
    truncated = [b.branch_id for b in updated.branches[-len(branches):] if b.truncated]
    out = {
        "ledger_file": str(path),
        "merged_branches": len(branches),
        "action_candidates": action_candidates(updated),
        "added_evidence_count": len(updated.items) - before,
        "total_evidence_count": len(updated.items),
        "truncated_branches": truncated,
        "elapsed_s": round(elapsed, 1),
        "remain_to_deadline_s": round(remain, 1),
        "past_deadline": is_past_render_deadline(updated),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


_SAFE_TABLE_RE = re.compile(r"^[A-Za-z0-9_$]+$")


def _profile_has_standby(profile: Any) -> bool:
    if profile is None:
        return False
    cfg = getattr(profile, "config_layer", None)
    repl = getattr(cfg, "replication", None) if cfg is not None else None
    if isinstance(repl, Mapping):
        if str(repl.get("mode") or "") == "primary_standby":
            return True
        if repl.get("standbys"):
            return True
    return False


def _collection_budget(ledger, timeout):
    requested = max(1.0, float(timeout if timeout is not None else 10.0))
    if ledger is None or ledger.started_at <= 0:
        return requested
    return min(requested, max(0.0, render_deadline_s(ledger) - elapsed_since_start(ledger)))


def _skip_collection(args) -> int:
    message = "已到本次采集截止时间，请根据已有证据形成结论。"
    if getattr(args, "format", "json") == "json":
        print(json.dumps({"ledger_file": args.ledger, "added_evidence": [], "evidence": [], "risks": [],
                          "skipped": [message], "past_deadline": True}, ensure_ascii=False))
    else:
        print(message)
    return 0


def _confirm_jobs(args, runner):
    jobs: Dict[str, Callable[[], SafeResult]] = {}
    if args.pid is not None:
        jobs["clues"] = lambda: safe_run(runner, "lockwait.root_clues", {"pid": int(args.pid), "limit": 15})
        jobs["risk"] = lambda: safe_run(runner, "diag.xact_rollback_risk", {"pid": int(args.pid)})
    clean_tables: List[str] = []
    if args.table:
        for raw_t in args.table.split(","):
            name = raw_t.strip().strip("'\"").split(".")[-1].strip()
            if name and _SAFE_TABLE_RE.match(name):
                clean_tables.append(name)
        if clean_tables:
            names_arg = ",".join(clean_tables)
            jobs["table"] = lambda: safe_run(runner, "diag.table_impact", {"names": names_arg})

    return jobs


def _confirm_findings(args, profile, res_map):
    new_items: List[EvidenceItem] = []
    risks: List[Dict[str, Any]] = []
    cleanup = ""
    if "clues" in res_map and res_map["clues"].ok and res_map["clues"].rows:
        sess_row = res_map["clues"].rows[0]
        cleanup = tvacuum.clue_kind(sess_row)          # 自动清理:没有业务事务可回滚,不记回滚风险(见 vacuum_root)
        new_items.append(EvidenceItem(
            id="", source="confirm.root_clues", kind="measured", category="lockwait",
            metric="root_session", value=int(args.pid), objects=(f"pid={args.pid}",),
            summary="阻塞根会话 pid=%d %s" % (args.pid, " ".join(
                f"{label}={sess_row[key]}{unit}" for key, label, unit in
                (("app_name", "app", ""), ("state", "state", ""), ("dur_sec", "dur", "s"))
                if sess_row.get(key) not in (None, ""))) + tvacuum.clue_note(cleanup),
            confirmed=True,
        ))
    if "risk" in res_map and res_map["risk"].ok and res_map["risk"].rows and not cleanup:
        card = action_risk.assess_terminate_session(res_map["risk"].rows[0])
        risks.append(card.to_dict())
        new_items.append(EvidenceItem(
            id="", source="confirm.xact_rollback_risk", kind="measured", category="risk",
            metric="rollback_observation", value=dict(res_map["risk"].rows[0]), objects=(f"pid={args.pid}",),
            summary=f"会话 pid={args.pid} 的事务与持锁采样。{card.rollback_cost}。{card.lock_level}",
            confirmed=True,
        ))
    if "table" in res_map and res_map["table"].ok and res_map["table"].rows:
        has_standby = _profile_has_standby(profile)
        for row in res_map["table"].rows:
            tname = str(row.get("table_name") or "")
            card = action_risk.assess_table_ddl(args.ddl_action, row, has_standby=has_standby)
            risks.append(card.to_dict())
            new_items.append(EvidenceItem(
                id="", source="confirm.table_impact", kind="measured", category="table",
                metric="table_impact", value=row.get("total_bytes"), objects=(tname,),
                summary="表 %s %s" % (tname, "，".join(
                    f"{label}={row[key]}" for key, label in (("total_bytes", "字节数"),
                    ("n_dead_tup", "死元组"), ("fk_in_cnt", "引用外键数"), ("fk_out_cnt", "引用其他表的外键数"))
                    if row.get(key) not in (None, ""))),
                confirmed=True,
            ))
    return new_items, risks


def _cmd_confirm(args: argparse.Namespace) -> int:
    try:
        ledger = load_ledger(args.ledger, instance_key=args.instance_key)
        timeout_s = _collection_budget(ledger, args.timeout)
        if not timeout_s:
            return _skip_collection(args)
        runner, _key, profile = _resolve_runner_and_key(args.conn, timeout=timeout_s)
    except (OSError, ValueError, ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    jobs = _confirm_jobs(args, runner)
    timeout_s = _collection_budget(ledger, args.timeout)
    if not timeout_s:
        return _skip_collection(args)
    results, _timed = io_util.run_daemon_tasks(
        jobs, max_workers=3, timeout_s=timeout_s,
        on_error=lambda k, exc: SafeResult(script=k, ok=False, error=str(exc)[:200]),
        on_timeout=lambda k, b: SafeResult(script=k, ok=False, skipped_reason="单项超时(%.0fs)" % b),
    )
    new_items, risks = _confirm_findings(args, profile, results)
    updated, path = update_ledger(args.ledger, ledger, lambda current: append_items(current, new_items))
    print(json.dumps({
        "ledger_file": str(path),
        "added_evidence": waiter_digest.compact_section(
            "added_evidence", [it.to_dict() for it in updated.items[-len(new_items):]] if new_items else []),
        "risks": risks,
        "action_candidates": action_candidates(updated),
        "skipped": format_unavailable(list(results.values())),
        "past_deadline": is_past_render_deadline(ledger),
    }, ensure_ascii=False, indent=2))
    return 0


def _session_ledger(args):
    ledger = load_ledger(args.ledger, instance_key=args.instance_key)
    if getattr(args, "session", "") and ep_store.instance_key_for(gconfig.resolve("")) != ledger.instance_key:
        raise ConfigError("所选会话与诊断台账属于不同实例")
    return ledger


def _cmd_render(args: argparse.Namespace) -> int:
    try:
        ledger = _session_ledger(args)
    except (OSError, ValueError, TypeError, ConfigError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if ledger.retry_count > MAX_RETRIES:
        return _degrade(ledger, (), "已用完修正机会")
    corrections = []
    try:
        raw = _read_judgment_input(args.judgment, corrections)
        branches = raw.get("branch_results") if isinstance(raw, Mapping) else None
        if branches is not None:
            if not isinstance(branches, list) or any(not isinstance(b, dict) for b in branches):
                corrections.append(Correction("branch_results", json.dumps(branches, ensure_ascii=False), "",
                                              "未采用格式不完整的分支记录"))
            else:
                ledger, _ = update_ledger(args.ledger, ledger, lambda current: merge_branch_results(current, branches))
    except OSError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except json.JSONDecodeError:
        raw = {"status": "inconclusive"}
        corrections.append(Correction("judgment", "", "inconclusive", "未解析到有效判断，采用缺证说明"))
    profile = ep_store.load_profile(ledger.instance_key)
    cat = _load_kb_catalog(args.kb)
    submission = prepare_submission(ledger, raw, env_profile=profile, catalog=cat, initial_corrections=corrections)
    # 已退回过一次后再交,先例没说清不再单独占一次退回(v1.7.8):记成「关系尚未核清」,其余退回项照旧
    submission = waive_repeated_precedents(ledger, submission, raw, env_profile=profile, catalog=cat,
                                           initial_corrections=corrections)
    judgment, res = submission.judgment, submission.result

    if res.ok:
        past_deadline = _past_deadline(ledger, args.deadline)
        # 潜在根因的「还差什么」点名了检索已确认读不到、还没申请的数据:先提醒申请一次(不出素材、不计修正次数)
        held = "" if past_deadline else missing_hold.hold(args.ledger, ledger, judgment)
        # 「还差什么」点到的数据有可执行的只读入口、剩余时间够再取一轮:先退回补查一次(v1.7.7 P2,不出素材、不计修正次数)
        if not held and not past_deadline:
            held = probe_first.hold(args.ledger, ledger, judgment, _seconds_left(ledger, args.deadline))
        # 放行的是潜在根因、台账里却有现成确证组合(含 v1.7.7 B 的持久状态):先提示升级一次(不出素材、不计修正次数);
        # 排在补查之后:补查取到的读数一并带进升级后的判断。剩的不够再交一次时不拦
        if not held and not past_deadline and _seconds_left(ledger, args.deadline) >= _retry_window_s(ledger, args.deadline):
            held = upgrade_hold.hold(args.ledger, ledger, judgment)
        if held:
            print(held, end="")
            return 3
        if (not args.peer_reviewed) and (not past_deadline) and needs_peer_review(judgment, force=args.peer_review):
            checklist = build_critic_checklist(ledger, judgment, force=args.peer_review)
            print(checklist.render_markdown(), file=sys.stderr, end="")
            return 3
        return _emit_writing(ledger, submission, cat)

    # 收口回调:已知缺陷归因证据未齐时先去掉归因再核对(v1.7.3),其余同 potential_fallback
    fallback = DefectCloseOut(ledger, submission, env_profile=profile, catalog=cat)
    if ledger.is_inspect:     # 巡检档:修正机会用完 / 采集时间已到时先按台账预填的提交块收尾,诊断档不经过
        from common.inspect import close_out as inspect_close
        fallback = inspect_close.chained(ledger, fallback, env_profile=profile, catalog=cat)
    return _return_judgment(args, ledger, res.violations, fallback=fallback, catalog=cat,
                            cited=renderer.cited_ids(judgment), status=judgment.status,
                            primary=renderer.primary_objects(judgment),
                            hints=magnitude_hint.magnitude_hints(judgment, ledger))


def _emit_writing(ledger, submission, cat):
    """证据门通过:输出写作素材、存结论包,并给运行时回执。缺口里能补查的写明「可用 … 补查」(v1.7.7 P2)。"""
    submission = replace(submission, judgment=probe_first.annotate(submission.judgment, ledger, ledger.ledger_id))
    md, sections = renderer.render_writing_views(ledger, submission, catalog=cat)
    pack = build_pack(ledger, md, judgment=submission.judgment, degraded=False, corrections=submission.corrections)
    save_pack(pack)
    mem_store.record_conclusion(ledger.instance_key, pack)
    print(md, end="", flush=True)
    if os.environ.get("GSDB_RENDER_CALL"):     # 回执只给素材摘要、环境与后备正文,不再抄素材原文(v1.7.8)
        _print_render_receipt("GSDB_RENDER_WRITING ", pack, **renderer.writing_receipt(sections, ledger, submission))
    return 0


def _print_render_receipt(prefix, conclusion, **data):
    """使用运行时识别的完整行前缀，后接此次回执的 JSON。"""
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        receipt = {"call": call, "ledger_id": conclusion.ledger_id, "pack_id": conclusion.pack_id, **data}
        print(prefix + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")), flush=True)


# 收口后打在素材之后的写作提示(v1.7.8):原来「本次采证已收口」「确证四条件未齐，已按潜在根因（最多 3 个）收口：<原因>。」
# 排在素材前面,外部核对按固定前缀才认得出素材(原因写成「剩下的时间不够再修正一次」时认不出),模型还把「收口」
# 「修正机会」照抄进正文。现在素材在前、提示在后,只说不必再提交、要讲清还差哪些证据,不带内部流程词与原因。
DEGRADED_FOOTER = "请现在按以上已知事实和缺口写给用户，不必再提交；用户补充了下一步所需信息后再开新一轮。"
POTENTIAL_CLOSE_NOTE = "以上判断还缺确证读数，已按可能性整理成潜在根因（最多 3 个），不必再提交；写给用户时逐个说清还差哪些证据。"


def _degrade(ledger, violations, reason, cited=(), primary=()):
    """按「还不能确定根因」收口。cited:最后一次提交所引的实测编号,降级输出附上其中前几条的摘要;
    primary:最后一次提交的根因对象,这些对象的读数先当线索(v1.7.3 rc9)。"""
    md = render_degraded_inconclusive(ledger, violations, reason=reason, cited=cited, primary=primary)
    pack = build_pack(ledger, md, degraded=True, degrade_reason=reason)
    save_pack(pack)
    mem_store.record_conclusion(ledger.instance_key, pack)
    print(md, end="", flush=True)
    print(DEGRADED_FOOTER, file=sys.stderr)
    _print_render_receipt("GSDB_RENDER_FINAL ", pack, markdown=md)
    return 0


def _deadline_ms(ledger, limit):
    now = time.time()
    started = min(now, ledger.started_at) if ledger.started_at > 0 else now
    return int((started + min(float(limit), render_deadline_s(ledger))) * 1000)


# 退回后模型改一次、再提交一次至少要留的时间(v1.7.2 rc9):模型接口慢的时候这一来一回实测 10–35 秒。
# 剩的不够时不再退回,由 _close_out 当场收口(已确证凑不齐四条件的按潜在根因),
# 免得改好的判断赶在截止之后才到、被插件按截止时的「还不能确定根因」备选包收口,已取到的读数和处置全丢。
# 截止线短的问题(搜索类 45 秒)按截止线的五分之一算,不让一次退回都给不出来。
RETRY_MIN_WINDOW_S = 30.0
RETRY_MIN_WINDOW_SHARE = 0.2
TURN_UNTIL_ENV = "GSDB_RENDER_UNTIL_MS"   # 插件传来的本轮收尾时刻(毫秒,以提问时刻封顶,见 turn-closing.js turnCap)


def _turn_until_s(ledger, limit) -> Optional[float]:
    """插件传来的本轮收尾时刻(秒);没有或不是正整数毫秒时为 None。调用方 --deadline 只收紧、不放宽,顺延也不越过它。
    单实例时它从提问时刻算,不晚于台账截止线;一题多实例时插件按复合档顺延,会晚于各份台账的单题截止线(v1.7.3 rc8)。"""
    raw = os.environ.get(TURN_UNTIL_ENV, "").strip()
    if not raw.isdigit():
        return None
    now = time.time()
    started = min(now, ledger.started_at) if ledger.started_at > 0 else now
    return min(int(raw) / 1000.0, started + float(limit))


def _past_deadline(ledger, limit, now: Optional[float] = None) -> bool:
    """是否已过截止:台账截止线与插件收尾时刻取晚的那个 —— 单实例照旧按台账(不比原先更早收口),
    多实例顺延时按插件。过了插件时刻、还没到台账截止线时,剩余时间已是负数,照样当场收口,不会拖过插件时刻。"""
    now = time.time() if now is None else now
    ledger_at = _deadline_ms(ledger, limit) / 1000.0
    until = _turn_until_s(ledger, limit)
    return now >= (ledger_at if until is None else max(ledger_at, until))


def _seconds_left(ledger, limit, now: Optional[float] = None) -> float:
    """离本轮收尾还剩几秒:有插件收尾时刻时以它为准(单实例时它不晚于台账截止线,与原先取早的结果相同;
    多实例顺延时晚于台账),没有时按台账截止线。"""
    now = time.time() if now is None else now
    until = _turn_until_s(ledger, limit)
    return (_deadline_ms(ledger, limit) / 1000.0 if until is None else until) - now


def _retry_window_s(ledger, limit) -> float:
    return min(RETRY_MIN_WINDOW_S, RETRY_MIN_WINDOW_SHARE * min(float(limit), render_deadline_s(ledger)))


def _close_out(ledger, violations, reason, fallback, cat, cited=(), primary=()):
    """最后一次机会:已确证根因凑不齐四条件但各有实测支撑时按潜在根因收口(v1.6.1),否则按「还不能确定根因」。"""
    accepted = fallback() if fallback else None
    if accepted is not None:
        # 巡检档按台账预填的提交块收尾时,回调带着自己的说法(common/inspect/close_out.py);诊断档用 POTENTIAL_CLOSE_NOTE。
        # 用提交所绑定的那份台账渲染(退回计数加过一次后台账对象已换,渲染器会核对两者是同一份);提示打在素材之后(v1.7.8)
        code = _emit_writing(accepted.ledger or ledger, accepted, cat)
        note = getattr(fallback, "close_note", "") or POTENTIAL_CLOSE_NOTE
        print(note % reason if "%s" in note else note, file=sys.stderr, flush=True)
        return code
    return _degrade(ledger, violations, reason, cited, primary)


# 只剩一次修正机会时的说明(1.7.2 rc7):原先只写「还剩 1 次修正机会」,模型以为这次不过还能再改交 potential。
# 收口的先后与 _close_out 一致:交的是已确证根因时先按潜在根因(potential_fallback)再核对一次,仍不过才按「还不能确定根因」
LAST_RETRY_NOTE = ("下一次提交是最后一次：再不过就不再退回、直接收口 —— 交的是已确证根因时，先改按潜在根因（最多 3 个）"
                   "再核对一次，过了按潜在根因收口，仍不过才收口为「还不能确定根因」。拿不到能把对象和症状连起来的实测时，"
                   "这次就主动改交 status=potential：按可能性列 1–3 个潜在根因，每个点名对象、引本次实测编号，"
                   "并在 missing 写明还差什么证据；处置照常挂 root_cause_id。")
# 台账里有现成确证组合时最后一次的说明(v1.7.2 rc9):照组合按已确证提交,不再劝改交潜在根因(收口时 _close_out 照旧兜底)
LAST_RETRY_PROOF_NOTE = ("下一次提交是最后一次：再不过就不再退回、直接收口。台账里已有按证据门核对过的现成确证组合（见下一段），"
                         "这次照它按已确证提交，不要改交潜在根因；处置照常挂 root_cause_id。")
# 还差一条、退回提示点名了下一步时最后一次的说明(v1.7.2 rc9):排在下一步之后,先照做取数、取到按已确证提交;
# 改交潜在根因写成条件句(照做后仍取不到才改交),免得排在前面把模型劝去降级
LAST_RETRY_GAP_NOTE = ("下一次提交是最后一次：再不过就不再退回、直接收口。先照上面的下一步把缺的那条读数取到，取到后按已确证提交；"
                       "只有照做后仍取不到能把对象和症状连起来的实测时，才改交 status=potential：按可能性列 1–3 个潜在根因，"
                       "每个点名对象、引本次实测编号，并在 missing 写明还差什么证据；处置照常挂 root_cause_id。")
GAP_POTENTIAL_HINT = ("照上面的下一步仍取不到能确证的证据时，才改交 status=potential：按可能性列 1–3 个潜在根因，"
                      "每个点名对象、引本次实测编号，并在 missing 写明还差什么证据；处置照常挂 root_cause_id。")
POTENTIAL_HINT = ("白名单脚本取不到能确证的证据时，可改交 status=potential：按可能性列 1–3 个潜在根因，"
                  "每个点名对象、引本次实测编号，并在 missing 写明还差什么证据；处置照常挂 root_cause_id。")
UNSUPPORTED_OBJECT = "gate2.unsupported_object"      # 点名的对象所引实测没涉及(grounding_claims);潜在根因照改即可,不用换状态
RETRY_TEMPLATE_HINT = "也可以直接照抄下面这份按本次台账现算的判断模板重新提交（编号照抄；有 db_mechanism 的可按实测改写）："


def _retry_template(args, ledger, roots, choices) -> List[str]:
    """退回提示里附一份按本次台账现算、照抄即可提交的判断模板(与 plan-branch 回包同一条生成路径)。
    分支回包里的模板没传回主诊时,退回提示原先只有编号,只好手写确证条件。有已核实候选和处置编号才附;
    此时直接提交,不再要求先收齐别的分支(pending 为空)。生成失败就不附,退回本身不变。"""
    if not (roots and choices):
        return []
    try:
        handle = getattr(args, "session", "") or gsession.current_handle() or ""
        block = tsummary.ledger_submission(ledger, args.ledger, handle, choices,
                                           script_path=os.path.abspath(__file__), pending=())
    except Exception:  # noqa: BLE001  模板只是辅助:任何失败都只记日志、不附模板
        logging.getLogger(__name__).debug("退回提示的照抄模板生成失败", exc_info=True)
        return []
    return [RETRY_TEMPLATE_HINT, *block.rstrip("\n").splitlines()]


def _potential_hint(ledger, violations, remaining: int, proven: bool = False, submitted: str = "",
                    gap: bool = False) -> List[str]:
    """退回提示里关于改交 potential 的那句。只剩一次机会时(巡检台账除外:它按预填的提交块收尾)写明下一次是最后一次、
    不过就收口(有现成组合时改说照组合提交,v1.7.2 rc9);否则只在实测引用没过(gate2)、台账里没有现成确证组合(proven,见 gate.ready_proof)、
    且不是「交了潜在根因、又因点名的对象没依据被退回」(submitted,v1.7.2 rc8:这时还提示改交 potential 会来回循环;
    交了潜在根因、因别的 gate2 规则被退回时照旧提示,与之前一致)时提示可改交 potential。
    退回提示点名了下一步(gap,v1.7.2 rc9)时这句排在下一步之后,写成「照做后仍取不到才改交」的条件句。"""
    if remaining == 1 and not ledger.is_inspect:
        return [LAST_RETRY_PROOF_NOTE if proven else LAST_RETRY_GAP_NOTE if gap else LAST_RETRY_NOTE]
    looping = submitted == "potential" and any(v.rule == UNSUPPORTED_OBJECT for v in violations)
    if any(v.rule.startswith("gate2.") for v in violations) and not proven and not looping:
        return [GAP_POTENTIAL_HINT if gap else POTENTIAL_HINT]
    return []


def _return_judgment(args, ledger, violations, *, fallback=None, catalog=None, cited=(), status="", primary=(),
                     hints=()):
    if _past_deadline(ledger, args.deadline):
        return _close_out(ledger, violations, "采集时间已到", fallback, catalog, cited, primary)
    if _seconds_left(ledger, args.deadline) < _retry_window_s(ledger, args.deadline):
        return _close_out(ledger, violations, "剩下的时间不够再修正一次", fallback, catalog, cited, primary)
    attempts = MAX_RETRIES + 1
    bumped, _ = update_ledger(args.ledger, ledger, lambda current: with_retry_count(
        current, min(attempts, current.retry_count + 1)))
    if bumped.retry_count >= attempts:
        return _close_out(bumped, violations, "已用完修正机会", fallback, catalog, cited, primary)
    lines = ["证据门校验未通过（第 %d 次退回，还剩 %d 次修正机会）：" % (
        bumped.retry_count, attempts - bumped.retry_count)]
    for v in violations:
        lines.append("- [%s] %s: %s" % (v.rule, v.field, v.message))
    if mechanism_only_hint(violations):   # 只退回机制表述:写明处置可原样保留,免得把写对的处置一起丢掉
        lines.append(mechanism_only_hint(violations))
    lines.extend(hints)               # 量级只引了文字状态行时点名同一次取数的计数读数(v1.7.3 rc9)
    proof = ready_proof(bumped)       # 台账里有现成确证组合时照填(v1.7.2 rc7 分项读数,rc9 加上限用满)
    gap = None if proof else proof_gap(bumped)     # 还差一条时点名下一步(v1.7.2 rc9)
    if not proof and gap is None:   # 根因是语句时点名先跑调优;落在索引 / 约束状态上时点名先取现象语句的计划(v1.7.3 rc9)
        left, window = _seconds_left(bumped, args.deadline), _retry_window_s(bumped, args.deadline)
        gap = (sqltune_gap.gap(bumped, primary, left, window)
               or plan_gap.gap(bumped, primary, cited, violations, left, window))
    hint = _potential_hint(bumped, violations, attempts - bumped.retry_count, proven=bool(proof), submitted=status,
                           gap=bool(gap))
    # 有缺口时先给下一步、再给改交潜在根因的条件句;否则照旧先说明、再给现成组合(v1.7.2 rc9)
    lines.extend([*gap_hint_lines(gap), *hint] if gap else [*hint, *proof_hint_lines(proof)])
    roots = candidate_causes(bumped.items, query_text=bumped.query_text, eval_window=bumped.eval_window,
                             topics=bumped.topics)
    choices = action_candidates(bumped)
    lines.append("可选根因编号：" + ("、".join(r["candidate_id"] for r in roots) or "当前没有已核实的候选"))
    lines.append("可选处置编号：" + ("；".join(
        "%s（%s，%s）" % (c["candidate_id"], c["cause_candidate_id"], c["action"]["kind"])
        for c in choices) or "当前没有可选处置，需要人工判断"))
    lines.extend(_retry_template(args, bumped, roots, choices))
    lines.append("按退回项核对适用规定和本次证据。再次提交时，可直接选上列编号。台账原文：")
    for item in excerpt_items(bumped.items, proof or gap):   # 现成组合 / 缺口用到的、白名单读数排在前面
        lines.append(f"[{item.id}] {item.summary[:210]}")
        if sum(len(line) for line in lines) >= 1350:
            break
    repair = "\n".join(lines)
    print(repair, file=sys.stderr, flush=True)
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        reason = "首诊采集时间已到"
        # 备选包(截止前没等到下一次提交时由插件交给用户):先按收口回调去掉没过核对的部分(v1.7.8 close_salvage),
        # 过了就用这份判断的成稿;不过才用已核验的缺证结论(common/evidence/deferred.py 两种都只发布已核验的)。
        snapshot = _backup_pack(bumped, violations, reason, fallback, cited, primary)
        # 每个工具调用单独命名，避免同秒内的其他有效结论与备选包共用物理文件。
        from dataclasses import replace
        snapshot = replace(snapshot, pack_id=snapshot.pack_id + "-" + call)
        _print_render_receipt("GSDB_RENDER_RETRY ", snapshot, pack=snapshot.to_dict(),
                              deadline_ms=_deadline_ms(bumped, args.deadline), repair=repair)
    return 2


def _backup_pack(ledger, violations, reason, fallback, cited=(), primary=()):
    """退回时给插件的备选包(v1.7.8):诊断档先试收口回调(潜在根因 / 先例尚未核清 / 去掉没过核对的部分),
    过了交这份判断的成稿(render_public_answer,与写作失败时的兜底同一出口);巡检档、有伪造类退回项、都不过时
    照旧交缺证结论。"""
    accepted = None
    forged = any(str(v.rule).startswith("gate5.") for v in violations)   # 引了不存在的实测 / 候选:整份不再可信
    if fallback is not None and not ledger.is_inspect and not forged:
        try:
            accepted = fallback()
        except Exception:  # noqa: BLE001  备选包只是兜底:挽救失败照旧交缺证结论,退回本身不受影响
            logging.getLogger(__name__).debug("备选包的收口挽救失败", exc_info=True)
    if accepted is not None and accepted.result.ok:
        md = render_public_answer(accepted)
        if md.strip():
            return build_pack(accepted.ledger or ledger, md, judgment=accepted.judgment, degraded=False,
                              corrections=accepted.corrections)
    md = render_degraded_inconclusive(ledger, violations, reason=reason, cited=cited, primary=primary)
    return build_pack(ledger, md, degraded=True, degrade_reason=reason)


def _cmd_trace(args: argparse.Namespace) -> int:
    inst_key = _resolve_instance_key_readonly(args.instance_key, args.conn)
    pack = load_latest(inst_key)
    if pack is None:
        print("暂无该实例(%s)的历史诊断结论包，无法回放排查过程。" % inst_key)
        return 1
    print(render_trace(pack), end="")
    return 0


def _cmd_recheck(args: argparse.Namespace) -> int:
    try:
        runner, inst_key, _profile = _resolve_runner_and_key(args.conn)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    key = getattr(args, "instance_key", None) or inst_key
    if key != inst_key:
        print("error: 上次结论实例与当前登录不一致，不能据此复查。", file=sys.stderr)
        return 2
    if args.cmd == "timing":
        print(tcompare.last_hour_timing(runner, _db_clock_now(_profile)))
        return 0
    if args.cmd == "lock-count" or getattr(args, "lockwait", False):
        res = safe_run(runner, "lockwait.chain")
        if not res.ok:
            print("未取得锁阻塞关系：" + (res.reason or "无法读取"), file=sys.stderr)
            return 1
        print(lock_chain.live_count(res.rows, recheck=args.cmd == "recheck"))
        return 0
    pack = load_latest(key)
    if pack is None:
        print("未找到实例 %s 的上次诊断结论包，请先执行完整首诊。" % key)
        return 1

    targets = pack.recheck_targets
    kinds = {t.kind for t in targets} or {"lockwait"}
    lines = ["## 处置复查（参照结论 %s ｜ %s）" % (pack.pack_id, pack.created_at)]
    recovered = True

    if "lockwait" in kinds:
        res = safe_run(runner, "lockwait.chain")
        if not res.ok:
            recovered = False
            lines.append("- 锁等待复查失败：%s" % (res.reason or "unavailable"))
        else:
            cnt = len(res.rows)
            if cnt > 0:
                recovered = False
                lines.append("- 锁等待：**未完全恢复**（当前仍有 %d 条阻塞边）" % cnt)
            else:
                lines.append("- 锁等待：**已恢复**（当前无阻塞等待边）")

    if "topsql" in kinds:
        res = safe_run(runner, "topsql.top_sql", {"order": "total_elapse_time DESC", "limit": 5})
        if not res.ok:
            recovered = False
            lines.append("- Top SQL 复查失败：%s" % (res.reason or "unavailable"))
        else:
            sql_targets = {t.target for t in targets if t.kind == "topsql" and t.target}
            cur_ids = {str(r.get("unique_sql_id") or "") for r in res.rows}
            still_top = sql_targets & cur_ids
            if still_top:
                recovered = False
                lines.append("- Top SQL：**未完全恢复**（目标 SQL %s 仍在 Top 5）" % ",".join(sorted(still_top)))
            else:
                lines.append("- Top SQL：**已恢复**（原热点 SQL 已退出 Top 5）")

    lines.insert(1, "- **复查结论**：%s" % ("已恢复" if recovered else "未完全恢复，请继续跟进"))
    print("\n".join(lines))
    return 0


def _persist_incident(inst_key: str, payload: Mapping[str, Any]) -> pathlib.Path:
    ts = dbclock.file_stamp(inst_key)   # 按这台实例的库钟点;档案里没有偏移时退回本机时间
    safe_key = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in inst_key).strip("-") or "default"
    path = gconfig.state_dir() / "incidents" / ("%s-%s.json" % (ts, safe_key))
    return io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _cmd_record(args: argparse.Namespace) -> int:
    """record:子进程执行白名单只读技能,实测记进台账。技能连的必须是台账所属的实例,否则不执行、台账不变。"""
    try:
        ledger = load_ledger(args.ledger, instance_key=args.instance_key)
        _runner, key, _profile = _resolve_runner_and_key(None)
        if key != ledger.instance_key:
            raise ConfigError("所选会话与诊断台账属于不同实例")
    except (OSError, ValueError, ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    budget = _collection_budget(ledger, args.timeout if args.timeout is not None else skillrec.MAX_TIMEOUT_S + 10)
    session = args.session or gsession.current_handle() or ""
    # 新现象的下一步附可照抄的 record 命令(v1.7.3 rc8,common/triage/kb_requery.proc_command_lines)
    enrich = kb_requery.record_hook(kbconfig.resolve_kb_dir(None), entry="python3 " + os.path.abspath(__file__),
                                    ledger_path=str(args.ledger), session_handle=session,
                                    available=tnextrec.available_skills)
    from common.triage import follow_read
    return follow_read.collect(
        args.skill_argv, enabled=getattr(args, "follow_evidence", False), ledger=ledger, ledger_ref=args.ledger, budget_s=budget,
        update=lambda fn: update_ledger(args.ledger, ledger, fn),
        skills_dir=pathlib.Path(os.path.abspath(__file__)).parents[2],
        session=session,
        dims=[d.strip() for d in args.dims.split(",") if d.strip()], script_path=os.path.abspath(__file__),
        enrich=enrich, timeout_cap=args.timeout)


COMPARE_ARGS = "error: 给出 --cur-begin、--cur-end、--base-begin、--base-end 四个快照编号，或只用 --last-hour 按最近完整小时对比昨天同期"


def _compare_snaps(args: argparse.Namespace):
    """给了的四个快照编号;用 --last-hour 时为 None。写法不对时打印原因并返回 False。"""
    snaps = (args.cur_begin, args.cur_end, args.base_begin, args.base_end)
    given = [v is not None for v in snaps]
    if getattr(args, "last_hour", False) == any(given) or (any(given) and not all(given)):
        print(COMPARE_ARGS, file=sys.stderr)
        return False
    if not any(given):
        return None
    if args.cur_end <= args.cur_begin or args.base_end <= args.base_begin:
        print("error: 快照编号必须满足 cur_end > cur_begin 且 base_end > base_begin", file=sys.stderr)
        return False
    return snaps


def _cmd_compare(args: argparse.Namespace) -> int:
    snaps = _compare_snaps(args)
    if snaps is False:
        return 2
    try:
        ledger = load_ledger(args.ledger, instance_key=args.instance_key) if args.ledger else None
        timeout = _collection_budget(ledger, args.timeout)
        if not timeout:
            return _skip_collection(args)
        runner, _key, _profile = _resolve_runner_and_key(args.conn, timeout=timeout)
        if (ledger and ledger.instance_key != _key) or (args.instance_key and args.instance_key != _key):
            raise ValueError("对比实例与当前登录不一致，请核实后再查。")
    except (OSError, ValueError, ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    timeout = _collection_budget(ledger, args.timeout)
    if not timeout:
        return _skip_collection(args)
    note = ""
    if snaps is None:          # --last-hour:与首问 timing 同口径定两段(common/triage/compare.py last_hour_compare_window)
        try:
            window, note = tcompare.last_hour_compare_window(runner, _db_clock_now(_profile))
        except ValueError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        snaps = (*window.cur, *window.prior)
    report = tcompare.collect_compare(
        runner,
        cur_begin=int(snaps[0]), cur_end=int(snaps[1]),
        base_begin=int(snaps[2]), base_end=int(snaps[3]),
        timeout_s=timeout,
    )
    if ledger is not None:
        try:
            update_ledger(args.ledger, ledger, lambda current: append_items(current, report.evidence))
        except (OSError, ValueError) as exc:
            print("warn: 追加台账失败(%s)" % exc, file=sys.stderr)
    if args.format == "json":
        print(json.dumps({**report.to_dict(), **({"window_note": note} if note else {})}, ensure_ascii=False, indent=2))
    else:
        print((note + "\n" if note else "") + tcompare.render_compare_markdown(report), end="")
    return 0


def _cmd_emergency(args: argparse.Namespace) -> int:
    try:
        runner, inst_key, profile = _resolve_runner_and_key(args.conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    t0 = time.monotonic()
    timeout_s = max(1.0, float(args.timeout if args.timeout is not None else 10.0))
    jobs = {
        "snapshot": lambda: safe_run(runner, "emergency.snapshot_capture", {"limit": gemergency.SNAPSHOT_LIMIT}),
        "lockwait": lambda: safe_run(runner, "lockwait.chain"),
        "topsql": lambda: safe_run(runner, "topsql.top_sql", {"order": "total_elapse_time DESC",
                                                              "limit": emergency_hot.TOP_LIMIT}),
        "ddl": lambda: safe_run(runner, "change.recent_ddl", {"hours": 4, "limit": 10}),
    }
    results, _timed = io_util.run_daemon_tasks(
        jobs,
        max_workers=4,
        timeout_s=timeout_s,
        on_error=lambda k, exc: SafeResult(script=k, ok=False, error=str(exc)[:200]),
        on_timeout=lambda k, b: SafeResult(script=k, ok=False, skipped_reason="单项超时(%.0fs)" % b),
    )

    snap = results["snapshot"]
    incident_payload = {
        "captured_at": dbclock.now_text(inst_key),
        "instance_key": inst_key,
        "env_summary": getattr(profile, "summary_line", "") if profile else inst_key,
        "snapshot_status": "ok" if snap.ok else (snap.reason or "failed"),
        "snapshot_rows": list(snap.rows),
        "lockwait_rows": list(results["lockwait"].rows),
        "topsql_rows": list(results["topsql"].rows),
        "recent_ddl_rows": list(results["ddl"].rows),
    }
    inc_path = _persist_incident(inst_key, incident_payload)
    # 停在提交上等同步备的另一拨(v1.7.2,common/emergency.py commit_report):这一拨明显时才补取一次复制状态,
    # 时限用快报剩下的时间;平时不多调用、不加行,最后一句照旧
    commit = gemergency.commit_report(runner, snap, results["lockwait"], profile, timeout_s - (time.monotonic() - t0))
    elapsed = time.monotonic() - t0

    skipped = format_unavailable(list(results.values()))
    lines = [
        "## 应急止血快报（耗时 %.1fs）" % elapsed,
        "- **留证文件**：`%s`（%s）" % (inc_path, ("保全活跃/等锁会话 %d 条" % len(snap.rows)) if snap.ok else "会话采样未取到"),
    ]
    lines.extend(gemergency.blocker_lines(results["lockwait"], snap))
    lines.extend(commit.lines)
    lines.extend(gemergency.snapshot_lines(snap))
    # 此刻热点从会话采样里算;累计榜第一去掉事务控制后只作背景(v1.6.2,common/triage/emergency_hot.py)
    lines.extend(emergency_hot.hot_lines(snap.rows if snap.ok else (), results["topsql"].rows))
    if results["ddl"].rows:
        lines.append("- **近 4h 近期 DDL**：命中 %d 条变更，请核对是否与止血对象重合" % len(results["ddl"].rows))
    if skipped:
        lines.append("- **单项降级**：%s" % "；".join(skipped[:2]))
    lines.append(commit.closing)
    print("\n".join(lines))
    return 0


RENDER_USAGE = """\
判断 JSON 经单引号输入块从标准输入传入（--judgment=-），判断之后单独一行写结束标记 JSON：
  python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py render --session <句柄> --ledger <首诊台账> --judgment=- <<'JSON'
  {"status":"confirmed","root_causes":[{"candidate_id":"E2","db_mechanism":"<沿用候选的实测因果>"}],"actions":[{"root_cause_id":"RC1","candidate_id":"A-E2-APP"}]}
  JSON
首诊摘要和 plan-branch 回包末尾就是照抄即可执行的同款命令，台账路径与编号已填好。

status 取值：
  confirmed     已确证。root_causes[].candidate_id 取首诊或 plan-branch 列出的候选编号；
                actions[].candidate_id 取同一根因下的处置编号（root_cause_id 依次为 RC1、RC2），没有可选编号时 actions 交 []。
  potential     有实测但确证不了，1–3 个按可能性排序。有候选时写 candidate_id，
                没有候选时写 title、primary_object、evidence_ids（本次实测编号）；每个都写 missing（还差什么证据）。
  inconclusive  缺证。填 inconclusive 的 confirmed_so_far、missing_evidence、next_step，不挂 P0/P1。
  db_normal     数据库侧正常。填 db_normal 的 summary、key_metrics、handoff_direction。
facts（可选，各状态通用）：本轮用其他技能核实、台账里没有的关键事实，写成
  ["<技能或命令>：<观察到的数值和对象，如会话 pid、语句号、表名>"]，原样进写作素材；只写事实，不写建议和因果。
  facts 不进证据门，不能替代证据或当根因依据；技能实测优先用 record 记进台账，拿到证据编号再引用。
候选与处置编号也可用 detail --section candidate_causes / action_candidates 查看。
"""


def _add_conn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("-c", "--conn", default=None, help="连接名(登录之后可省略)")
    cli.add_session_arg(p)


def _add_judgment_parsers(sub):
    tdetail.add_parser(sub)
    p_plan = sub.add_parser("plan-branch", help="取得查询计划及本次诊断的可选处置")
    cli.add_session_arg(p_plan)
    p_plan.add_argument("--ledger", required=True)
    source = p_plan.add_mutually_exclusive_group(required=True)
    source.add_argument("--sql-stdin", action="store_true")
    source.add_argument("sql_id", nargs="?", type=int)
    source.add_argument("--pid", type=int, help="仍在执行的会话：取它此刻的运行态计划和索引目录记进台账")

    p_mb = sub.add_parser("merge-branches", help="合并子代理分支查证结果(每支 ≤1 KB)")
    cli.add_session_arg(p_mb)
    p_mb.add_argument("--ledger", required=True, help="台账路径或 ledger_id")
    p_mb.add_argument("--instance-key", default=None)
    p_mb.add_argument("--input", default="-", help="分支结果 JSON 文件路径或 '-' 读标准输入")

    p_cf = sub.add_parser("confirm", help="定向确证检查与处置风险量化")
    _add_conn_args(p_cf)
    p_cf.add_argument("--ledger", required=True)
    p_cf.add_argument("--instance-key", default=None)
    p_cf.add_argument("--pid", type=int, default=None, help="阻塞根会话 pid")
    p_cf.add_argument("--table", default="", help="逗号分隔表名")
    p_cf.add_argument("--ddl-action", default="create_index_concurrently", help="待评估 DDL 动作名")
    p_cf.add_argument("--timeout", type=float, default=None)

    # render / record 绑定本轮台账:插件按完整选项名认 --ledger(docker/toolscope.py),不认缩写,这里也不收缩写,
    # 否则 `--ledger A --led B` 实际用 B,插件核对的却是 A
    p_rd = sub.add_parser("render", help="过五道硬校验证据门并输出自然语言写作素材", allow_abbrev=False,
                          formatter_class=argparse.RawDescriptionHelpFormatter, epilog=RENDER_USAGE)
    cli.add_session_arg(p_rd)
    p_rd.add_argument("--ledger", required=True)
    p_rd.add_argument("--instance-key", default=None)
    p_rd.add_argument("--judgment", default="-", help="StructuredJudgment JSON 文件路径或 '-'")
    p_rd.add_argument("--kb", default=None)
    p_rd.add_argument("--deadline", type=float, default=float("inf"),
                      help="可缩短渲染时限；最长为首诊开始后的本类截止线（分析类 150 秒、复合题 260 秒、搜索类 45 秒）")
    p_rd.add_argument("--peer-review", action="store_true", help="显式触发同行复核反证自检")
    p_rd.add_argument("--peer-reviewed", action="store_true", help="已完成同行复核自检,放行终稿渲染")

    p_rec = sub.add_parser("record", help="执行白名单只读技能并把实测记进台账(模型只交命令,数字取自技能输出)",
                           allow_abbrev=False)
    cli.add_session_arg(p_rec)
    p_rec.add_argument("--ledger", required=True, help="台账路径或 ledger_id")
    p_rec.add_argument("--instance-key", default=None)
    p_rec.add_argument("--dims", default="", help="要逐行记明细的维度,逗号分隔;默认只记各维度概况与发现")
    p_rec.add_argument("--follow-evidence", action="store_true",
                       help="单目标实时内存或时段 CPU 取证后，限时补查唯一相关的计划或过程定义")
    p_rec.add_argument("--timeout", type=float, default=None)
    p_rec.add_argument("skill_argv", nargs=argparse.REMAINDER, help="-- <技能名> <技能参数…>")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="GaussDB 主诊统一入口(只读)")
    # 子命令的空默认值不应覆盖写在子命令前的显式会话。
    ap.add_argument("-c", "--conn", default=None, help="连接名(登录之后可省略)")
    ap.add_argument("--session", dest="global_session", default="", metavar="句柄", help=cli.HELP)
    cli.add_branch_deadline(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tri = sub.add_parser("triage", help="执行首诊包并发采集并初始化证据台账")
    _add_conn_args(p_tri)
    # 首诊自带登录(v1.7.7):没有会话时按别名 / 实例 IP 与库名登录;别名没登记或没说目标时按默认实例登录
    p_tri.add_argument("--alias", default="", help="没有会话时按部署登记的实例别名登录（gaussdb-login 的 --alias）")
    p_tri.add_argument("--ip", default="", help="没有会话时按实例 IP 登录，要同时给 --database")
    p_tri.add_argument("--database", default="", help="要诊断的库名（配合 --alias 或 --ip）")
    request = p_tri.add_mutually_exclusive_group()
    request.add_argument("--query", default="", help="用户故障现象描述(用于知识库前置检索)")
    request.add_argument("--query-stdin", action="store_true", help="从标准输入原样读取现象与所附查询")
    p_tri.add_argument("--intent", default="diagnose", help="意图: diagnose/health/emergency/sql")
    p_tri.add_argument("--tier", default="standard", help="深度档位: fast/quick/standard/deep")
    p_tri.add_argument("--kb", default=None, help="知识库目录覆盖")
    p_tri.add_argument("--begin-snap", type=int, default=None)
    p_tri.add_argument("--end-snap", type=int, default=None)
    p_tri.add_argument("--base-begin-snap", type=int, default=None)
    p_tri.add_argument("--base-end-snap", type=int, default=None)
    p_tri.add_argument("--begin-time", default="",
                       help="所问时段起点（数据库所在时区）；可写 <N>m-ago / <N>h-ago 这类相对此刻的写法，或者不给，由首诊从问题原文里换算")
    p_tri.add_argument("--end-time", default="",
                       help="所问时段终点（数据库所在时区）；可写 <N>m-ago、now，或者不给，由首诊从问题原文里换算")
    p_tri.add_argument("--window-seconds", type=float, default=0.0, help="观测窗口时长(秒,用于基线速率比对)")
    p_tri.add_argument("--wdr-requested", action="store_true", help="用户显式要求深度 WDR 分析")
    p_tri.add_argument("--memory-pressure", action="store_true", help="用户反馈内存冲高/OOM")
    p_tri.add_argument("--timeout", type=float, default=None)
    p_tri.add_argument("--format", choices=("md", "json"), default="md")

    _add_judgment_parsers(sub)

    p_cmp = sub.add_parser("compare", help="深挖:故障时段与基线时段四维对比")
    _add_conn_args(p_cmp)
    p_cmp.add_argument("--cur-begin", type=int, default=None)
    p_cmp.add_argument("--cur-end", type=int, default=None)
    p_cmp.add_argument("--base-begin", type=int, default=None)
    p_cmp.add_argument("--base-end", type=int, default=None)
    # 只凭会话定窗口(v1.7.8):追问昨天同期、首问 timing 没取到读数时用,本时段与 timing 同口径
    p_cmp.add_argument("--last-hour", action="store_true",
                       help="不给快照编号:本时段取库钟上一个完整小时(与 timing 同口径),基线取昨天同一时段")
    p_cmp.add_argument("--ledger", default=None, help="可选:将对比证据追加至既有台账")
    p_cmp.add_argument("--instance-key", default=None)
    p_cmp.add_argument("--timeout", type=float, default=None)
    p_cmp.add_argument("--format", choices=("md", "json"), default="md")

    p_tr = sub.add_parser("trace", help="零连库回放上一次排查过程")
    _add_conn_args(p_tr)
    p_tr.add_argument("--instance-key", default=None)

    p_rc = sub.add_parser("recheck", help="只查上次结论对应的 1-2 项原指标验证是否恢复")
    _add_conn_args(p_rc)
    p_rc.add_argument("--instance-key", default=None)

    p_rc.add_argument("--lockwait", action="store_true", help="直接重读本会话的锁阻塞关系，无需上次结论包")
    _add_conn_args(sub.add_parser("lock-count", help="统计当前锁阻塞关系并列出直接阻塞会话"))
    _add_conn_args(sub.add_parser("timing", help="数据库上一个完整小时的总耗时和锁等待"))

    p_em = sub.add_parser("emergency", help="应急模式:并发完成先留证与止血三查")
    _add_conn_args(p_em)
    p_em.add_argument("--timeout", type=float, default=None)

    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    args.session = args.session or args.global_session
    if args.cmd != "plan-branch":
        cli.apply_session_arg(args)
    dispatch = {
        "triage": _cmd_triage,
        "detail": tdetail.show,
        "plan-branch": _cmd_plan_branch,
        "merge-branches": _cmd_merge_branches,
        "confirm": _cmd_confirm,
        "render": _cmd_render,
        "trace": _cmd_trace,
        "recheck": _cmd_recheck,
        "lock-count": _cmd_recheck,
        "timing": _cmd_recheck,
        "compare": _cmd_compare,
        "record": _cmd_record,
        "emergency": _cmd_emergency,
    }
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError, ConfigError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
