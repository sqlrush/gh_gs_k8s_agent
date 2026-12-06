#!/usr/bin/env python3
"""gaussdb-diagnose — 通用主诊统一入口脚本(triage / detail / merge-branches / confirm / render / trace / recheck / emergency)。

只读。核心约束:
  - 60 秒纪律: 以台账 started_at 为起点, 45s 渲染截止线仍未确证则直接按 D3 模板收敛;
  - 五道硬门: render 强制过 common.evidence.gate.validate(), 失败最多退回 2 次(exit 2), 第 3 次走 D3 降级模板;
  - 应急模式: 一次并发完成先留证(<state_dir>/incidents/)与止血三查(阻塞链/Top SQL/近期 DDL);
  - 零连库回放: trace 仅读本地 ConclusionPack, 不触发任何数据库访问。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import re
import subprocess
import sys
import time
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
    DEFAULT_RENDER_DEADLINE_S,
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
    render_degraded_inconclusive,
    render_trace,
    save_ledger,
    save_pack,
    validate,
    update_ledger, with_retry_count,
)
from common.grmp.safe_call import SafeResult, format_unavailable, safe_run  # noqa: E402
from common.evidence.corrections import Correction  # noqa: E402
from common.evidence import renderer  # noqa: E402
from common.evidence.public_answer import render_public_answer  # noqa: E402
from common.kb import catalog as kbcatalog  # noqa: E402
from common.kb import config as kbconfig  # noqa: E402
from common.memory import store as mem_store  # noqa: E402
from common.triage.candidates import action_candidates, candidate_causes, fact_question  # noqa: E402
from common.triage.assessment import relative_window  # noqa: E402
from common.triage import compare as tcompare  # noqa: E402
from common.triage import detail as tdetail  # noqa: E402
from common.triage import pack as tpack  # noqa: E402
from common.triage import summary as tsummary  # noqa: E402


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
    handle = gsession.current_handle()
    if handle:
        try:
            sess = gsession.load(handle)
            if sess is not None:
                c = gconfig.find(sess.conn_name)
                if c is not None:
                    return ep_store.instance_key_for(c)
        except (OSError, ValueError, ConfigError) as exc:
            print("warn: 读取只读会话句柄失败(%s)" % exc, file=sys.stderr)
    return handle or "default"


def _load_kb_catalog(kb_arg: Optional[str]) -> Optional[kbcatalog.Catalog]:
    kb_path = kbconfig.resolve_kb_dir(kb_arg)
    if not kb_path.is_dir():
        return None
    try:
        return kbcatalog.load(kb_path)
    except (OSError, ValueError, RuntimeError) as exc:
        print("warn: 加载本地知识库目录失败(%s)" % exc, file=sys.stderr)
        return None


def _cmd_triage(args: argparse.Namespace) -> int:
    try:
        runner, inst_key, profile = _resolve_runner_and_key(args.conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if getattr(args, "query_stdin", False):
        args.query = sys.stdin.read().strip()
    if not (args.begin_time or args.end_time or args.begin_snap is not None or args.end_snap is not None):
        args.begin_time, args.end_time = relative_window(
            args.query or "", getattr(getattr(profile, "version_layer", None), "db_timezone", ""))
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
    ledger_path = save_ledger(ledger)
    if args.format == "json":
        print(json.dumps({
            "ledger_file": str(ledger_path),
            "pack": pack.to_dict(),
            "judgment_template": tsummary.build_judgment_template(pack),
        }, ensure_ascii=False, indent=2))
    else:
        print(
            tsummary.render_triage_stdout(
                pack, str(ledger_path), session_handle=handle, script_path=os.path.abspath(__file__),
            ),
            end="",
        )
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        clock = {"call": call, "ledger_id": ledger.ledger_id, "deadline_ms": _deadline_ms(ledger, DEFAULT_RENDER_DEADLINE_S),
                 "require_submission": not fact_question(args.query or "") and pack.stop_decision.code != "STOP_HEALTH_NO_DRILLDOWN",
                 "ledger_file": str(ledger_path.resolve()),
                 "session": gsession.current_handle() or ""}
        # 单一已确证原因、无需分支和知识库取舍时，可把首诊自己的模板原样交给证据门。
        if (pack.stop_decision.code == "STOP_EXPLAINED" and len(pack.candidate_causes) == 1
                and pack.dispatch_plan and not pack.dispatch_plan.branches
                and not any(pack.kb_hits.values())):
            clock["direct_judgment"] = tsummary.build_judgment_template(pack)
        print("GSDB_TRIAGE_CLOCK " + json.dumps(clock, separators=(",", ":")), flush=True)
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
    result = subprocess.run(command)
    if result.returncode:
        return result.returncode
    ledger = load_ledger(args.ledger)
    print(json.dumps({"action_candidates": action_candidates(ledger)}, ensure_ascii=False))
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
    remain = max(0.0, DEFAULT_RENDER_DEADLINE_S - elapsed)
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
    return min(requested, max(0.0, DEFAULT_RENDER_DEADLINE_S - elapsed_since_start(ledger)))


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
    if "clues" in res_map and res_map["clues"].ok and res_map["clues"].rows:
        sess_row = res_map["clues"].rows[0]
        new_items.append(EvidenceItem(
            id="", source="confirm.root_clues", kind="measured", category="lockwait",
            metric="root_session", value=int(args.pid), objects=(f"pid={args.pid}",),
            summary="阻塞根会话 pid=%d %s" % (args.pid, " ".join(
                f"{label}={sess_row[key]}{unit}" for key, label, unit in
                (("app_name", "app", ""), ("state", "state", ""), ("dur_sec", "dur", "s"))
                if sess_row.get(key) not in (None, ""))),
            confirmed=True,
        ))
    if "risk" in res_map and res_map["risk"].ok and res_map["risk"].rows:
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
        "added_evidence": [it.to_dict() for it in updated.items[-len(new_items):]] if new_items else [],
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
    judgment, res = submission.judgment, submission.result

    if res.ok:
        past_deadline = is_past_render_deadline(ledger, deadline_s=float(args.deadline))
        if (not args.peer_reviewed) and (not past_deadline) and needs_peer_review(judgment, force=args.peer_review):
            checklist = build_critic_checklist(ledger, judgment, force=args.peer_review)
            print(checklist.render_markdown(), file=sys.stderr, end="")
            return 3
        md, sections = renderer.render_writing_views(ledger, submission, catalog=cat)
        pack = build_pack(ledger, md, judgment=judgment, degraded=False, corrections=submission.corrections)
        save_pack(pack)
        mem_store.record_conclusion(ledger.instance_key, pack)
        print(md, end="", flush=True)
        if os.environ.get("GSDB_RENDER_CALL"):
            _print_render_receipt("GSDB_RENDER_WRITING ", pack, sections=sections,
                                  environment=renderer.ledger_environment(ledger), fallback=render_public_answer(submission))
        return 0

    return _return_judgment(args, ledger, res.violations)


def _print_render_receipt(prefix, conclusion, **data):
    """使用运行时识别的完整行前缀，后接此次回执的 JSON。"""
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        receipt = {"call": call, "ledger_id": conclusion.ledger_id, "pack_id": conclusion.pack_id, **data}
        print(prefix + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")), flush=True)


def _degrade(ledger, violations, reason):
    md = render_degraded_inconclusive(ledger, violations, reason=reason)
    pack = build_pack(ledger, md, degraded=True, degrade_reason=reason)
    save_pack(pack)
    mem_store.record_conclusion(ledger.instance_key, pack)
    print(md, end="", flush=True)
    print("本次采证已收口，请现在根据以上已知事实和缺口写给用户。用户补充了下一步所需信息后再开新一轮。", file=sys.stderr)
    _print_render_receipt("GSDB_RENDER_FINAL ", pack, markdown=md)
    return 0


def _deadline_ms(ledger, limit):
    now = time.time()
    started = min(now, ledger.started_at) if ledger.started_at > 0 else now
    return int((started + min(float(limit), DEFAULT_RENDER_DEADLINE_S)) * 1000)


def _return_judgment(args, ledger, violations):
    if is_past_render_deadline(ledger, deadline_s=float(args.deadline)):
        return _degrade(ledger, violations, "采集时间已到")
    attempts = MAX_RETRIES + 1
    bumped, _ = update_ledger(args.ledger, ledger, lambda current: with_retry_count(
        current, min(attempts, current.retry_count + 1)))
    if bumped.retry_count >= attempts:
        return _degrade(bumped, violations, "已用完修正机会")
    lines = ["证据门校验未通过（第 %d 次退回，还剩 %d 次修正机会）：" % (
        bumped.retry_count, attempts - bumped.retry_count)]
    for v in violations:
        lines.append("- [%s] %s: %s" % (v.rule, v.field, v.message))
    roots = candidate_causes(bumped.items, query_text=bumped.query_text, eval_window=bumped.eval_window)
    choices = action_candidates(bumped)
    lines.append("可选根因编号：" + ("、".join(r["candidate_id"] for r in roots) or "当前没有已核实的候选"))
    lines.append("可选处置编号：" + ("；".join(
        "%s（%s，%s）" % (c["candidate_id"], c["cause_candidate_id"], c["action"]["kind"])
        for c in choices) or "当前没有可选处置，需要人工判断"))
    lines.append("按退回项核对适用规定和本次证据。再次提交时，可直接选上列编号。台账原文：")
    for item in bumped.items:
        if item.kind == "measured" and item.confirmed:
            lines.append(f"[{item.id}] {item.summary[:210]}")
        if sum(len(line) for line in lines) >= 1350:
            break
    repair = "\n".join(lines)
    print(repair, file=sys.stderr, flush=True)
    call = os.environ.get("GSDB_RENDER_CALL")
    if call:
        reason = "首诊采集时间已到"
        md = render_degraded_inconclusive(bumped, violations, reason=reason)
        snapshot = build_pack(bumped, md, degraded=True, degrade_reason=reason)
        # 每个工具调用单独命名，避免同秒内的其他有效结论与备选包共用物理文件。
        from dataclasses import replace
        snapshot = replace(snapshot, pack_id=snapshot.pack_id + "-" + call)
        _print_render_receipt("GSDB_RENDER_RETRY ", snapshot, pack=snapshot.to_dict(),
                              deadline_ms=_deadline_ms(bumped, args.deadline), repair=repair)
    return 2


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
    key = args.instance_key or inst_key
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
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_key = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in inst_key).strip("-") or "default"
    path = gconfig.state_dir() / "incidents" / ("%s-%s.json" % (ts, safe_key))
    return io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _cmd_compare(args: argparse.Namespace) -> int:
    if args.cur_end <= args.cur_begin or args.base_end <= args.base_begin:
        print("error: 快照编号必须满足 cur_end > cur_begin 且 base_end > base_begin", file=sys.stderr)
        return 2
    try:
        ledger = load_ledger(args.ledger, instance_key=args.instance_key) if args.ledger else None
        timeout = _collection_budget(ledger, args.timeout)
        if not timeout:
            return _skip_collection(args)
        runner, _key, _profile = _resolve_runner_and_key(args.conn, timeout=timeout)
    except (OSError, ValueError, ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    timeout = _collection_budget(ledger, args.timeout)
    if not timeout:
        return _skip_collection(args)
    report = tcompare.collect_compare(
        runner,
        cur_begin=int(args.cur_begin), cur_end=int(args.cur_end),
        base_begin=int(args.base_begin), base_end=int(args.base_end),
        timeout_s=timeout,
    )
    if ledger is not None:
        try:
            update_ledger(args.ledger, ledger, lambda current: append_items(current, report.evidence))
        except (OSError, ValueError) as exc:
            print("warn: 追加台账失败(%s)" % exc, file=sys.stderr)
    if args.format == "json":
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(tcompare.render_compare_markdown(report), end="")
    return 0


def _emergency_blocker_lines(chain, snapshot):
    locks = tpack.analyze_lock_chain(chain.rows)
    sessions = {str(row.get("sessionid")): row for row in snapshot.rows if row.get("sessionid")}
    if not locks.root_sessions:
        finding = "未取得阻塞链" if not chain.ok else ("查到环形等待" if locks.has_cycle else "当前未检测到阻塞链")
        return ["- **阻塞源头**：" + finding, "- 保留本次快照，请应用负责人核对受影响请求的日志。"]
    root = locks.root_sessions[0]
    sid = root["sessionid"]
    row = sessions.get(sid, {})
    pid = row.get("pid")
    who = "pid=%s" % pid if pid else "sessionid=%s（未采到对应 PID）" % sid
    details = "，".join(str(row[k]) for k in ("app_name", "state") if row.get(k))
    label = "下游受阻最多的根会话" if len(locks.root_sessions) > 1 else "根会话"
    lines = ["- **阻塞源头**：%s %s%s（下游受阻 %d 个）%s" %
             (label, who, "，" + details if details else "", root["waiters"], "，sessionid=%s" % sid if pid else "")]
    lines.append("- 本次快照证实会话之间的阻塞关系，具体冲突行未采到。")
    if str(row.get("state", "")).lower() == "idle in transaction":
        lines.append("- **止血（需人工执行）**：持锁事务空闲。应用负责人先核对业务结果，由原连接安全提交或回滚。")
    else:
        lines.append("- **止血（需人工执行）**：应用负责人先核对该根会话的业务、事务状态和影响，决定能否由原连接结束事务。")
    lines.append("- 应用侧无法处理时，DBA 须复核同一 PID 和 sessionid 仍在阻塞、评估回滚代价并取得针对该会话的授权，才可人工断开。处理后复查等待链是否消退和受影响请求是否恢复。")
    return lines


def _cmd_emergency(args: argparse.Namespace) -> int:
    try:
        runner, inst_key, profile = _resolve_runner_and_key(args.conn, timeout=args.timeout)
    except (ConfigError, access.AccessError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    t0 = time.monotonic()
    timeout_s = max(1.0, float(args.timeout if args.timeout is not None else 10.0))
    jobs = {
        "snapshot": lambda: safe_run(runner, "emergency.snapshot_capture", {"limit": 50}),
        "lockwait": lambda: safe_run(runner, "lockwait.chain"),
        "topsql": lambda: safe_run(runner, "topsql.top_sql", {"order": "total_elapse_time DESC", "limit": 5}),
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
        "captured_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "instance_key": inst_key,
        "env_summary": getattr(profile, "summary_line", "") if profile else inst_key,
        "snapshot_status": "ok" if snap.ok else (snap.reason or "failed"),
        "snapshot_rows": list(snap.rows),
        "lockwait_rows": list(results["lockwait"].rows),
        "topsql_rows": list(results["topsql"].rows),
        "recent_ddl_rows": list(results["ddl"].rows),
    }
    inc_path = _persist_incident(inst_key, incident_payload)
    elapsed = time.monotonic() - t0

    skipped = format_unavailable(list(results.values()))
    lines = [
        "## 应急止血快报（耗时 %.1fs）" % elapsed,
        "- **留证文件**：`%s`（%s）" % (inc_path, ("保全活跃/等锁会话 %d 条" % len(snap.rows)) if snap.ok else "会话采样未取到"),
    ]
    lines.extend(_emergency_blocker_lines(results["lockwait"], snap))
    if results["topsql"].rows:
        top0 = results["topsql"].rows[0]
        total_val = top0.get("total_sec") if top0.get("total_sec") not in (None, "") else top0.get("total_elapse_time", "-")
        lines.append("- **头号热点 SQL**：sql_id=%s（总耗时=%s）" % (
            top0.get("unique_sql_id", "-"), total_val,
        ))
    if results["ddl"].rows:
        lines.append("- **近 4h 近期 DDL**：命中 %d 条变更，请核对是否与止血对象重合" % len(results["ddl"].rows))
    if skipped:
        lines.append("- **单项降级**：%s" % "；".join(skipped[:2]))
    lines.append("应急快查结束，按以上留证和止血条件直接答复。")
    print("\n".join(lines))
    return 0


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

    p_rd = sub.add_parser("render", help="过五道硬校验证据门并输出自然语言写作素材")
    cli.add_session_arg(p_rd)
    p_rd.add_argument("--ledger", required=True)
    p_rd.add_argument("--instance-key", default=None)
    p_rd.add_argument("--judgment", default="-", help="StructuredJudgment JSON 文件路径或 '-'")
    p_rd.add_argument("--kb", default=None)
    p_rd.add_argument("--deadline", type=float, default=DEFAULT_RENDER_DEADLINE_S,
                      help="可缩短渲染时限；最长为首诊开始后 45 秒")
    p_rd.add_argument("--peer-review", action="store_true", help="显式触发同行复核反证自检")
    p_rd.add_argument("--peer-reviewed", action="store_true", help="已完成同行复核自检,放行终稿渲染")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="GaussDB 主诊统一入口(只读)")
    # 子命令的空默认值不应覆盖写在子命令前的显式会话。
    ap.add_argument("-c", "--conn", default=None, help="连接名(登录之后可省略)")
    ap.add_argument("--session", dest="global_session", default="", metavar="句柄", help=cli.HELP)
    cli.add_branch_deadline(ap)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tri = sub.add_parser("triage", help="执行首诊包并发采集并初始化证据台账")
    _add_conn_args(p_tri)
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
    p_tri.add_argument("--begin-time", default="")
    p_tri.add_argument("--end-time", default="")
    p_tri.add_argument("--window-seconds", type=float, default=0.0, help="观测窗口时长(秒,用于基线速率比对)")
    p_tri.add_argument("--wdr-requested", action="store_true", help="用户显式要求深度 WDR 分析")
    p_tri.add_argument("--memory-pressure", action="store_true", help="用户反馈内存冲高/OOM")
    p_tri.add_argument("--timeout", type=float, default=None)
    p_tri.add_argument("--format", choices=("md", "json"), default="md")

    _add_judgment_parsers(sub)

    p_cmp = sub.add_parser("compare", help="深挖:故障时段与基线时段四维对比")
    _add_conn_args(p_cmp)
    p_cmp.add_argument("--cur-begin", type=int, required=True)
    p_cmp.add_argument("--cur-end", type=int, required=True)
    p_cmp.add_argument("--base-begin", type=int, required=True)
    p_cmp.add_argument("--base-end", type=int, required=True)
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
        "compare": _cmd_compare,
        "emergency": _cmd_emergency,
    }
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
