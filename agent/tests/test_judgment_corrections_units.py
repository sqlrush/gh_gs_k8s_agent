"""从提交到写作素材、落盘检查实测作用域和自动校正。"""
import io
import json
import importlib.util
from dataclasses import replace
from pathlib import Path

import pytest

from common.evidence import (ConclusionPack, EvidenceItem, EvidenceLedger, build_pack, prepare_submission,
                             render_writing_brief)
from common.evidence.renderer import render_writing_views


@pytest.fixture
def ledger():
    return EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
        items=(
            EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                         objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
            EvidenceItem("E2", "env.profile", "锁等待超时上限 lockwait_timeout=1800s", metric="lockwait_timeout_seconds", value=1800),
            EvidenceItem("E3", "confirm.xact_rollback_risk", "根会话采样 pid=139871，持有 2 个锁",
                         objects=("pid=139871",), category="risk"),
            EvidenceItem("E4", "confirm.xact_rollback_risk", "根会话采样 pid=178882，持有 8 个锁",
                         objects=("pid=178882", "app.orders"), category="risk"),
            EvidenceItem("E5", "采集", "app.archive 的等待方语句已运行 800 秒",
                         objects=("app.archive",), ts="09:14", metric="query_age_seconds", value=800),
        ))


def judgment():
    return {"status": "confirmed", "root_causes": [{
        "id": "RC1", "primary_object": "app.orders", "title": "app.orders 持锁阻塞写入",
        "app_view": "写入排队", "db_mechanism": "根会话持锁阻塞更新",
        "evidence_ids": ["E1"], "confirm_check": {k: ["E1"] for k in (
            "exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}}],
        "actions": [{"root_cause_id": "RC1", "text": "请应用负责人回收连接", "evidence_ids": ["E1", "E3"]}]}


def material(ledger, raw, **kwargs):
    result = prepare_submission(ledger, raw, **kwargs)
    assert result.result.ok, result.result.violations
    brief = render_writing_brief(ledger, result)
    positive, _, excluded = brief.partition("### 正文禁提")       # 没有可禁提的条目时整段不出(r2)
    return result, positive, excluded


def test_claims_come_from_the_cited_rows_and_changes_survive_round_trip(ledger):
    raw = judgment()
    rc = raw["root_causes"][0]
    rc.update(impact="锁等待 800 秒", evidence_points=["等待方语句运行约 21 秒"])
    raw["data_interpretation"] = "调度器昨天启动了灾备切换；锁等待超时上限 lockwait_timeout=1800s"
    raw["actions"][0].update(risk_reason="业务已全量切换到异地，操作只需 3 秒")
    result, positive, excluded = material(ledger, raw)
    for fact in ("21.3s", "库级配置 lockwait_timeout = 1800 秒", "采样 pid=139871", "需人工执行"):
        assert fact in positive
    for wrong in ("锁等待 800 秒", "约 21 秒", "灾备切换", "全量切换到异地", "3 秒"):
        assert wrong not in positive and wrong in excluded
    assert not result.judgment.actions[0].why and not result.judgment.actions[0].verify
    assert result.judgment.actions[0].text == raw["actions"][0]["text"]
    pack = build_pack(ledger, positive, judgment=result.judgment, corrections=result.corrections)
    assert ConclusionPack.from_dict(pack.to_dict()).corrections == pack.corrections
    assert not ConclusionPack.from_dict({}).corrections
    assert ledger.retry_count == 0


@pytest.mark.parametrize("defect", ["另一会话", "假证据", "假根因", "猜测", "不相关的根因", "自动执行", "系统操作", "参数"])
def test_material_never_corrects_a_hard_error_into_acceptance(ledger, defect, assert_discarded_action):
    raw = judgment()
    action = raw["actions"][0]
    if defect == "另一会话":
        action["evidence_ids"] = ["E1", "E4"]
    elif defect == "假证据":
        action["evidence_ids"] = ["E1", "E19"]
    elif defect == "假根因":
        action["root_cause_id"] = "RC7"
    elif defect == "猜测":
        raw["root_causes"][0]["title"] = "可能是应用连接池阻塞"
    elif defect == "不相关的根因":
        raw["root_causes"][0]["title"] = "app.archive 超时导致写入排队"
    elif defect == "自动执行":
        action["manual"] = False
    elif defect == "系统操作":
        action["verify"] = "SELECT pg_cancel_backend(139871)"
    else:
        action["verify"] = "SET enable_seqscan = off;"
    sub = prepare_submission(ledger, raw)
    if defect == "另一会话":
        assert_discarded_action(sub, action["text"])
    else:
        assert not sub.result.ok


def test_candidate_expands_only_the_selected_group(ledger):
    raw = {"status": "confirmed", "root_causes": [{"candidate_id": "E1", "db_mechanism": "持锁阻塞更新"}],
           "actions": [{"root_cause_id": "RC1", "text": "回收对应连接"}]}
    result, positive, _ = material(ledger, raw)
    root = result.judgment.confirmed_root_causes()[0]
    assert root.confirm_check.chain_closed_ids == ("E1",) and "21.3s" in positive
    raw["root_causes"][0]["candidate_id"] = "E5"
    assert not prepare_submission(ledger, raw).result.ok


def test_statement_age_without_a_matched_edge_is_not_used_as_lock_wait(ledger):
    direct = replace(ledger.items[0], summary="09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，"
                     "等待方语句最长已运行 23.4s")
    ledger = replace(ledger, items=(direct,) + ledger.items[1:])
    raw = judgment()
    age_as_wait = "同一个更新已等锁 23.4 秒"
    colloquial = "已经在等这把行锁 23.4 秒"
    raw["root_causes"][0]["evidence_points"] = [age_as_wait, colloquial]
    result, positive, excluded = material(ledger, raw)
    assert "等待方语句最长已运行 23.4s" in positive
    for s in (age_as_wait, colloquial):
        assert s not in positive and s in excluded
        assert any(c.original == s and c.evidence_ids == ("E1",) for c in result.corrections)


def test_writer_finishes_on_the_measured_clocks_and_keeps_action_ownership(ledger):
    observed = replace(ledger.items[0], summary="09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，"
                       "事务已持续 35.1s，等待方语句最长已运行 33.1s")
    raw = judgment()
    raw["root_causes"][0]["db_mechanism"] = "更新被阻塞约 36 秒"
    action = raw["actions"][0]
    action["text"] = "由 DBA 断开根阻塞会话"
    raw["actions"].append({"root_cause_id": "RC1", "priority": "P1", "text":
        "修正应用事务边界，检查异常分支；由运维评估设置 idle_in_transaction_session_timeout。"})
    assert not prepare_submission(ledger, raw).result.ok
    action.update(kind="结束会话", target="pid=139871", executor="DBA", approval="需要且已取得")
    raw["actions"][1].update(kind="应用侧处理", executor="应用侧", text="修正应用事务边界，检查异常分支。")
    for measured_wait in ("", "，锁等待耗时 4 秒"):
        direct = replace(observed, summary=observed.summary + measured_wait)
        sample = replace(ledger, items=(direct,) + ledger.items[1:])
        result, positive, excluded = material(sample, raw)
        first, second = result.judgment.actions
        assert first.executor == "DBA" and second.executor == "应用侧"
        assert first.owner == second.owner == "" and second.text == raw["actions"][1]["text"]
        assert "idle_in_transaction_session_timeout" not in positive and "36 秒" not in positive
        source = positive + excluded.partition("### 写作要求")[-1]
        assert "事务已持续 35.1s，等待方语句最长已运行 33.1s" in source and "36 秒" not in source
        assert "没有测得实际等锁时长" not in source and ("锁等待耗时 4 秒" in source) == bool(measured_wait)


def test_measured_lock_and_separate_query_objects_use_their_own_causal_chains(ledger):
    queried = replace(ledger, query_text="下单更新卡住，另一条报表查询很慢：select * from app.invoices")
    no_act = prepare_submission(queried, {"root_causes": [{"candidate_id": "E1"}]})
    assert no_act.result.ok
    assert no_act.judgment.confirmed_root_causes()[0].confirm_check.chain_closed_ids == ("E1",)
    result = prepare_submission(queried, {"root_causes": [{"candidate_id": "E1"}],
                                          "actions": [{"root_cause_id": "RC1", "text": "回收对应连接"}]})
    assert result.result.ok, result.result.violations
    assert result.judgment.confirmed_root_causes()[0].confirm_check.chain_closed_ids == ("E1",)
    unrelated = replace(queried, query_text="仅排查更新 app.invoices 卡住的原因")
    assert not prepare_submission(unrelated, judgment()).result.ok


def test_historical_claim_cannot_use_a_current_lock_as_the_only_causal_link(ledger):
    for historical in (replace(ledger, query_text="昨晚下单卡住的原因是什么"),
                       replace(ledger, eval_window={"mode": "window", "begin": "20", "end": "21"})):
        result = prepare_submission(historical, judgment())
        assert any(v.rule == "gate2.causal_support" for v in result.result.violations)


def test_resolution_target_does_not_turn_a_prediction_into_a_measurement(ledger):
    raw = judgment()
    raw["actions"][0]["verify"] = "回收后等锁会话数回到 0，下单更新耗时估计能降到 1 毫秒以内"
    result, positive, excluded = material(ledger, raw)
    assert result.judgment.actions[0].verify == ""
    assert "等待会话数回到 0" not in positive and "回收后等锁会话数回到 0" in excluded
    assert "1 毫秒" not in positive and "1 毫秒" in excluded
    assert any(c.field == "actions[0].verify" and "1 毫秒" in c.original for c in result.corrections)


def test_only_an_independent_speculative_aside_is_removed_from_a_verified_action(ledger):
    raw = judgment()
    aside = "疑似提交/回滚路径被外部调用或连接池卡住"
    raw["actions"][0]["text"] = f"联系应用方确认 pid=139871 挂起的原因（{aside}），让应用尽快提交或回滚释放 app.orders 上的锁。"
    result, good, excluded = material(ledger, raw)
    assert aside not in good and aside in excluded
    assert "让应用尽快提交或回滚" in good
    assert "释放 app.orders 上的锁" not in good and "释放 app.orders 上的锁" in excluded
    assert any(c.field == "actions[0].text" and c.original == aside and not c.replacement
               and c.evidence_ids == ("E1", "E3") for c in result.corrections)


@pytest.mark.parametrize("text", [
    "疑似连接池挂起，需回收 app.orders 的持锁连接。",
    "请处理（疑似阻塞源）的会话。",
    "联系应用核对 pid=139871（疑似是阻塞源），再回收连接。",
    "若根会话 pid=139871（疑似连接池挂起），让应用提交或回滚。",
    "核对 pid=139871 的状态（疑似连接池挂起），若属实就回收持锁连接。",
    "核对 pid=139871（疑似没有写入，可以安全回滚），请应用回滚事务。",
    "核对 pid=139871（疑似另一根因是外部接口超时），请应用回滚事务。",
    "核对 pid=139871（疑似是连接池卡住）后重启整个连接池。",
    "联系 pid=139871 对应应用核对原因（疑似故障需执行 SELECT pg_cancel_backend(139871)），再回收连接。",
    "联系 pid=139871 对应应用核对原因（疑似故障，建议 SET enable_seqscan = off），再回收连接。",
])
def test_hypothetical_target_condition_risk_or_operation_still_returns_the_submission(ledger, text, assert_discarded_action):
    raw = judgment()
    raw["actions"][0]["text"] = text
    sub = prepare_submission(ledger, raw)
    if "pg_cancel_backend" in text or "enable_seqscan" in text:
        assert not sub.result.ok
    else:
        assert_discarded_action(sub, text)


def test_action_risk_must_be_independent_of_an_incidental_guess(ledger, assert_discarded_action):
    raw = judgment()
    raw["actions"][0].update(text="核对 pid=139871 的事务（疑似连接池挂起），请应用回滚持锁事务。",
                             risk_reason="基于上述假设可以安全回滚。")
    assert_discarded_action(prepare_submission(ledger, raw), raw["actions"][0]["text"])


def test_partial_change_history_preserves_the_gap_and_the_same_object_risk(ledger, assert_discarded_action):
    risk = replace(ledger.items[2], metric="rollback_observation", value={"pid": 139871, "write_locks": 5},
                   summary="根会话采样 pid=139871，持有 5 个写锁")
    changes = EvidenceItem("E6", "triage.changes", "近 24 小时：DDL 0 项 ｜ 统计/回收更新 0 表 ｜ GUC 参数变化未取数",
                           metric="observed_changes", category="change")
    sample = replace(ledger, items=ledger.items[:2] + (risk,) + ledger.items[3:] + (changes,),
                     query_text="更新卡住，核对锁链与近 24 小时变更")
    raw = judgment()
    raw["investigation_trace"] = {"excluded": [
        {"hypothesis":"配置变更", "evidence_id":"E6", "reason":"已排除配置变化"},
        {"hypothesis":"近期变更", "evidence_id":"E6", "reason":"已排除所有变更"},
        {"hypothesis":"窗口内 DDL", "evidence_id":"E6", "reason":"实测 DDL 0 项"}]}
    result, good, negative = material(sample, raw)
    assert "pid=139871，持有 5 个写锁" in good and "pid=178882" not in good
    assert "近 24 小时：DDL 0 项" in good and "GUC 参数变化未取数" in good and "仍待核对" in good
    trace = result.judgment.investigation_trace
    assert [ex.hypothesis for ex in trace.excluded] == ["窗口内 DDL"]
    assert all(f"已排除{claim}" not in good for claim in ("配置变化","所有变更"))
    assert all(any(c.field == f"investigation_trace.excluded[{i}]" and c.evidence_ids == ("E6",) for c in result.corrections)
               for i in (0, 1))
    raw["actions"][0]["evidence_ids"] = ["E1", "E4"]
    assert_discarded_action(prepare_submission(sample, raw), raw["actions"][0]["text"])


def test_a_ddl_on_the_same_table_has_no_causal_timeline_link_by_itself(ledger):
    event = {"source":"change.recent_ddl", "objects":["app.orders"], "ts":"09:11", "summary":"DDL 变更: app.orders"}
    sample = replace(ledger, timeline=(event,))
    _, good, negative = material(sample, judgment())
    assert "09:11 DDL 变更" not in good and "09:11 DDL 变更" in negative


def test_missing_session_and_cross_instance_do_not_read_or_mutate_judgment(tmp_path, monkeypatch, capsys, ledger):
    from common import session
    from common.config import ConfigError
    from common.evidence import load_ledger
    script = Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("test_session_corrections", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(session, "_selected", None)
    # CLI 会给子进程设置句柄。空串代表未选择，且允许夹具在变量原本不存在时也恢复环境。
    monkeypatch.setenv(session.ENV_HANDLE, "")
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(ledger.to_dict()))
    monkeypatch.setattr(cli.gconfig, "resolve", lambda _: (_ for _ in ()).throw(ConfigError("会话不存在")))
    for sub, before in (("render", True), ("merge-branches", False)):
        args = [sub, "--ledger", str(path)]
        switch = ["--session", "synthetic"]
        assert cli.main(switch + args if before else args + switch) == 2
        assert "会话不存在" in capsys.readouterr().err
    monkeypatch.setattr(cli.gconfig, "resolve", lambda _: None)
    monkeypatch.setattr(cli.ep_store, "instance_key_for", lambda _: "other")
    monkeypatch.setattr("sys.stdin", io.StringIO("[{}]"))
    assert cli.main(["merge-branches", "--ledger", str(path), "--session", "synthetic"]) == 2
    assert "不同实例" in capsys.readouterr().err and load_ledger(str(path)).items == ledger.items


def test_only_submitted_actions_and_traced_facts_reach_the_writer(ledger):
    raw = judgment()
    act = raw["actions"][0]
    original = "请应用负责人回收对应的持锁连接。"
    made_up = "仓库吞吐已经降到每秒 8765 笔。"
    act.update(text=original + made_up, why="已迁移到异地机房", verify="只需 1 毫秒即可恢复",
               risk_reason="已获停机审批", kb_conditions=["这次可免除备份"])
    sub, positive, excluded = material(ledger, raw)
    selected = sub.judgment.actions[0]
    assert selected.text == original and selected.kb_conditions == ()
    assert not any((selected.why, selected.verify, selected.risk_reason, selected.owner, selected.target))
    assert "动作要点=" + original.rstrip("。") in positive and original not in excluded
    for value in (made_up, act["why"], act["verify"], act["risk_reason"], *act["kb_conditions"]):
        assert value not in positive and value in excluded
    assert all(not note.replacement for note in sub.corrections if note.field.startswith("actions[0]."))


def test_current_reference_controls_which_conditions_reach_the_writer(ledger):
    from common.kb.catalog import Catalog, Entry

    current = Entry("RB-LOCK-01", "runbook", "应用侧回收连接", "", "runbooks/lock.md",
                    meta={"sections": {"处置前提": "先核对持锁对象"}})
    ledger = replace(ledger, kb_hits={"runbooks": [{"id": current.id, "type": "runbook",
                     "action_conditions": ["先取得停机窗口"]}]})
    raw = judgment()
    raw["actions"][0].update(kb_ref_id=current.id, kb_conditions=["先取得停机窗口", "先核对持锁对象"])
    sub, positive, excluded = material(ledger, raw, catalog=Catalog((current,), ()))
    assert sub.judgment.actions[0].kb_conditions == ("先核对持锁对象",)
    assert "先取得停机窗口" not in positive and "先取得停机窗口" in excluded
    assert "手册适用原文（RB-LOCK-01）：先核对持锁对象" in render_writing_views(ledger, sub)[1][0]


@pytest.mark.parametrize("has_detail", [False, True])
def test_writer_sections_preserve_only_the_selected_lock_facts(ledger, has_detail):
    chain = replace(ledger.items[0], summary="持锁方 pid=139871 的事务已持续 22.9s，等待方语句最长已运行 20.9s，阻塞 app.orders")
    detail = EvidenceItem("E6", "lockwait.details", "app.orders 锁模式为 ExclusiveLock，等待方实际等锁时长 3.7 秒",
                          category="lockwait", objects=("app.orders", "139871"), metric="wait_seconds", value=3.7)
    unrelated = {"ts": "08:09", "source": "change.ddl", "summary": "同表的另一项维护耗时 871 秒", "objects": ["app.orders"]}
    sample = replace(ledger, items=(chain, *ledger.items[1:], detail), timeline=(unrelated,))
    raw = judgment()
    ids = ["E1", "E2"] + (["E6"] if has_detail else [])
    raw["root_causes"][0]["evidence_ids"] = ids
    raw["actions"][0].update(text="请应用负责人回收对应的持锁连接", why="回收后所有业务已恢复")
    submission = prepare_submission(sample, raw)
    assert submission.result.ok
    full, sections = render_writing_views(sample, submission)
    assert full == render_writing_brief(sample, submission) and all(sections)
    assert full.index(sections[0]) < full.index("### 正文禁提") < full.index(sections[1])
    trusted = "\n".join(sections)
    assert "回收后所有业务已恢复" in full and "维护耗时 871 秒" in full
    assert all(x not in trusted for x in ("回收后所有业务已恢复", "维护耗时 871 秒", "### 正文禁提", "行锁"))
    assert all(x in trusted for x in ("事务已持续 22.9s", "等待方语句最长已运行 20.9s", "库级配置 lockwait_timeout = 1800 秒", "回收对应的持锁连接"))
    assert ("ExclusiveLock" in trusted and "3.7 秒" in trusted) == has_detail
    assert "基本都在等锁" not in trusted and "没有测得实际等锁时长" not in trusted
    assert render_writing_views(replace(sample, ledger_id="other"), submission)[1] == []


def test_kb_rule_and_rationale_share_the_two_writing_views(ledger):
    from common.kb.catalog import Catalog, Entry

    text = "应由应用侧优先回收连接"
    reason = "连接池需同步清除失效连接。"
    current = Entry("GS-POOL-001", "norm", "连接回收", "", "rules/pool.yaml", meta={"rule": text, "rationale": reason})
    elsewhere = Entry("GS-POOL-002", "norm", "其他版本的回收策略", "", "rules/other.yaml",
                      meta={"rule": "其他版本门槛为 761 秒", "versions": ["5.0.*"]})
    sample = replace(ledger, kb_hits={"rules": [{"id": current.id, "title": current.title,
                                                "rule": "旧投影要求停发结算批次"}]})
    raw = judgment()
    raw["actions"][0].update(kind="应用侧处理", executor="应用侧")
    raw["kb_adoption"] = {"adopted_rule_ids": [current.id, elsewhere.id]}
    submission = prepare_submission(sample, raw, catalog=Catalog((current, elsewhere), ()))
    assert submission.result.ok
    full, sections = render_writing_views(sample, submission)
    assert all(value in sections[0] and value in full for value in (text, reason))
    assert "旧投影要求停发结算批次" not in "\n".join(sections)
    assert "761 秒" not in sections[0] and elsewhere.id not in sections[0]


@pytest.mark.parametrize("selected", [False, True])
def test_case_history_does_not_supply_the_application_path_of_this_request(ledger, selected):
    from common.kb.catalog import Catalog, Entry

    path = "业务事务在等待库存回调时超时"
    outcome = "当时连接池仍复用了已关闭的连接，触发重试。"
    case = Entry("S2-20260101-DEMO-连接占用", "case", "写入阻塞", "", "cases/demo.md",
                 meta={"conclusion": "已确认", "sections": {"现场": "app.orders 写入阻塞",
                       "判断": path, "最终验证": outcome, "区分证据": "工作线程仍有心跳"}})
    trace = EvidenceItem("E6", "branch:应用链路", f"app.orders 同一笔事务的链路实测：{path}。",
                         objects=("app.orders", "139871"))
    sample = replace(ledger, items=(*ledger.items, trace))
    raw = judgment()
    raw["kb_adoption"] = {"precedent_matched": True, "precedent_id": case.id}
    if selected:
        raw["root_causes"][0]["evidence_ids"].append(trace.id)
    sub = prepare_submission(sample, raw, catalog=Catalog((case,), ()))
    assert sub.result.ok, sub.result.violations
    full, parts = render_writing_views(sample, sub)
    trusted = "\n".join(parts)
    assert path in full and (path in trusted) == selected
    assert "工作线程仍有心跳" in full and "工作线程仍有心跳" not in trusted
    assert any("共同" in line and "app.orders" in line for line in parts[0].splitlines())
    assert any("旧案" in line and outcome in line for line in parts[0].splitlines())
    assert case.id in trusted


@pytest.mark.parametrize("metric", ["lockwait_timeout", "statement_timeout"])
def test_configuration_values_keep_the_connection_that_sampled_them(ledger, metric):
    chain = replace(ledger.items[0], summary=ledger.items[0].summary + "，等待会话 pid=615",
                    objects=(*ledger.items[0].objects, "pid=615"))
    profile = replace(ledger.items[1], metric=metric + "_seconds", objects=(metric,),
                      summary=f"建档时 {metric} 为 1800 秒，这是配置上限")
    direct = EvidenceItem("E6", "branch:会话参数", f"等待会话 pid=615 的 {metric} 生效值为 15 秒",
                          category="configuration", metric=metric + "_seconds", value=15, objects=("pid=615", metric))
    sample = replace(ledger, items=(chain, profile, *ledger.items[2:], direct))
    for has_session_reading in (False, True):
        raw = judgment()
        raw["data_interpretation"] = profile.summary
        ids = ["E1", "E2"] + (["E6"] if has_session_reading else [])
        raw["root_causes"][0]["evidence_ids"] = raw["actions"][0]["evidence_ids"] = ids
        sub = prepare_submission(sample, raw)
        assert sub.result.ok, sub.result.violations
        _, parts = render_writing_views(sample, sub)
        profile_lines = [line for line in parts[0].splitlines() if "1800" in line]
        assert len(profile_lines) == 1 and f"库级配置 {metric} = 1800 秒（个别会话可能单独设置）" in profile_lines[0]
        assert "建档连接" not in "\n".join(parts) and profile.summary not in "\n".join(parts)
        assert (direct.summary in parts[0]) == has_session_reading


def test_render_requires_the_same_validated_ledger_even_when_an_audit_is_supplied(ledger):
    raw = judgment()
    sub, _, _ = material(ledger, raw)
    other = replace(ledger, instance_key="other", items=())
    assert "写作素材" not in render_writing_brief(other, sub)
    raw["actions"][0].update(root_cause_id="RC9")
    from common.evidence import StructuredJudgment
    direct = render_writing_brief(ledger, StructuredJudgment.from_dict(raw), corrections=())
    assert "写作素材" not in direct and raw["actions"][0]["text"] not in direct


@pytest.mark.parametrize("status, section", [("inconclusive", "inconclusive"), ("db_normal", "db_normal"),
                                            ("healthy", None)])
def test_absent_optional_sections_do_not_assign_work_or_make_predictions(ledger, status, section):
    sample = replace(ledger, items=())
    sub, positive, _ = material(sample, {"status": status})
    if section:
        assert getattr(sub.judgment, section) is None
    assert "请补充故障发生时" not in positive and "应用日志" not in positive
    assert "连接池" not in positive and "### 建议要素" not in positive


def test_old_pack_without_corrections_round_trips_and_new_anchors_use_measured_metrics(ledger):
    raw = judgment()
    raw["followups"] = [{"kind": "lockwait", "target": "139871", "baseline_metric": "吞吐",
                         "baseline_value": 8765}]
    sub, positive, _ = material(ledger, raw)
    pack = build_pack(ledger, positive, judgment=sub.judgment, corrections=sub.corrections)
    assert all(t.baseline_value != 8765 for t in pack.recheck_targets)
    old = pack.to_dict()
    old["corrections"] = None
    for a in old["judgment"]["actions"]:
        for field in ("kind", "approval", "executor"):
            a.pop(field, None)
    reread = ConclusionPack.from_dict(old)
    assert not reread.corrections and reread.judgment.actions[0].approval == "未知"
    assert reread.rendered_markdown == old["rendered_markdown"]


def test_support_must_cover_each_confirmed_health_action(ledger):
    raw = {"status": "issues_found", "health_issues": [
        {"title": "持锁阻塞", "action": "复查 pid=139871", "evidence_ids": ["E1"]}]}
    material(ledger, raw)
    raw["health_issues"][0]["action"] = "重新收集统计信息"
    sub = prepare_submission(ledger, raw)
    assert not sub.result.ok and any(v.rule == "gate3.empty_text" for v in sub.result.violations)
    raw["actions"] = [{"kind": "建索引", "text": "在 app.orders 创建索引", "evidence_ids": ["E1"]}]
    assert not prepare_submission(ledger, raw).result.ok


@pytest.mark.parametrize("extra", ["并重建应用缓存", "并向物流商下发发货单", "同时将批次拆开并退款"])
def test_a_grounded_first_step_does_not_authorize_an_extra_operation(ledger, extra, assert_discarded_action):
    raw = judgment()
    raw["actions"][0]["text"] = "请应用负责人回收持锁连接" + extra
    sub = prepare_submission(ledger, raw)
    assert_discarded_action(sub, extra)


@pytest.mark.parametrize("text", [
    "重新收集 app.orders 的统计信息来解除行锁。",
    "检查持锁会话所在机架的接线端子。",
    "请在低峰时人工调整兑付批次大小。",
])
def test_incident_evidence_does_not_support_unrelated_remedies(ledger, text, assert_discarded_action):
    raw = judgment()
    raw["actions"][0]["text"] = text
    result = prepare_submission(ledger, raw)
    assert_discarded_action(result, text)


def test_inconclusive_step_can_use_the_actual_collection_gap_without_inventing_a_remedy(ledger):
    sample = replace(ledger, items=(), skipped_items=("缺少昨晚的数据库日志",))
    submitted = {"status": "inconclusive", "inconclusive": {
        "missing_evidence": "缺少昨晚的数据库日志", "next_step": "请调取昨晚的数据库日志。"}}
    _, positive, _ = material(sample, submitted)
    assert "请调取昨晚的数据库日志。" in positive
    assert "故障发生时同一对象" not in positive


def test_supported_method_survives_an_unverified_benefit_without_being_rewritten():
    from common.evidence.corrections import action_step
    row = EvidenceItem("E1", "sqltune.plan", "app.payments 的统计信息陈旧，执行计划采用全表扫描",
                       objects=("app.payments",), category="plan")
    original = "对 app.payments 执行 ANALYZE 收集统计信息"
    assert action_step(original + "以恢复索引扫描", [row], ()) == original


def test_unrecognized_explicit_status_cannot_promote_a_candidate_to_confirmed(ledger):
    raw = judgment()
    raw["status"] = "还在核对"
    sub = prepare_submission(ledger, raw)
    assert sub.judgment.status == "inconclusive"
    assert "已确证核心根因" not in render_writing_brief(ledger, sub)


@pytest.mark.parametrize(("priority", "unused"), [("P0", "P1"), ("P1", "P0")])
def test_writing_view_keeps_the_chosen_actor_approval_and_priority_together(ledger, priority, unused):
    raw = judgment()
    raw["actions"][0].update(priority=priority, kind="应用侧处理", executor="应用侧", target="pid=139871", approval="不需要")
    result = prepare_submission(ledger, raw)
    assert result.result.ok
    _, (facts, instructions) = render_writing_views(ledger, result)
    block = facts.split("  目标对象=pid=139871\n  审批=不需要审批", 1)
    assert len(block) == 2 and "实施方式=由应用方人工执行" in block[1].split("\n- ", 1)[0], "执行方并进同一条的整句(rc8)"
    assert priority in instructions and unused not in instructions
    assert "审批和执行人照建议要素逐项配对写" in instructions          # (v1.7.2 rc9)改成写法上的要求
    assert "每项审批只适用于" not in instructions                        # 旧的陈述句曾被改写后照搬进正文


def test_writing_separates_idle_duration_and_trend_from_a_point_in_time(ledger):
    selected = prepare_submission(ledger, judgment())
    assert selected.result.ok
    _, (_, instructions) = render_writing_views(ledger, selected)
    assert "持锁方已空闲" not in instructions and "反复发生" not in instructions
    assert "没采到等待方语句" in instructions and "基本都在等锁" not in instructions


def test_approved_facts_and_public_fallback_have_different_readers(ledger):
    from common.evidence.public_answer import render_public_answer

    lock = replace(ledger.items[0], objects=("139871", "order-api", "app.orders"), value=1,
                   summary="阻塞根会话 139871(order-api, state=idle in transaction，事务已持续 24.2s，对象 app.orders)"
                           " 挡住 1 个等待会话（等待方语句最长已运行 22.2s），等待方 billing-job")
    coverage = EvidenceItem("E6", "triage.changes", "近 24 小时：DDL 5 项 ｜ 统计/回收更新 2 表 ｜ GUC 参数变化未取数",
                            metric="observed_changes", category="change")
    sample = replace(ledger, items=(lock, coverage), eval_window={"begin":"now", "end":"now"},
                     env_summary="演示库｜openGauss 5.0.3，PG 兼容，主库", query_text="上线后更新为什么卡住？")
    result = prepare_submission(sample, {"root_causes":[{"candidate_id":lock.id}]})
    assert result.result.ok
    full, (facts, writing) = render_writing_views(sample, result)
    fallback = render_public_answer(result)
    for value in ("openGauss 5.0.3", "PG 兼容", "主库", "当前采样", "order-api", "139871", "24.2s", "22.2s",
                  "billing-job", "P0", "P1"):
        assert value in facts and value in fallback
    assert all(s in facts for s in ("DDL 5 项", "统计/回收更新 2 表", "GUC 参数变化未取数"))
    assert all(s in fallback for s in ("5 项 DDL", "2 张表更新了统计信息或做过回收", "尚未取得 GUC 参数变化的记录"))
    assert "用自己的话讲" in writing and "审批=执行前要经审批" in facts and "没采到等待方语句" in writing
    assert "审批通过后" in fallback and "人工" in fallback and "复查" in fallback
    assert all(text not in fallback for text in (facts, "这项建议仍待审批", "由应用侧人工执行。", " ｜ ", "动作要点="))
    assert all(text not in facts for text in (sample.env_summary, coverage.summary, fallback, "已被驳回"))
    assert coverage.summary not in full.partition("### 正文禁提")[2]


@pytest.mark.parametrize(("asked", "plan_kind", "plan_text", "observed"), [
    ("select amount from app.orders", "估算", "Sort  (cost=5..8)\n -> Seq Scan on orders  (cost=1..4)", "估算计划列有排序、顺序扫描"),
    ("select amount from app.orders", "实际", "Seq Scan on orders  (cost=1..4) (actual time=1..2)", "实际执行计划列有顺序扫描"),
    ("select amount from app.orders where id=32", "估算", "Seq Scan on orders  (cost=1..4)", ""),
    ("select amount from app.orders", "估算", "Index Scan on orders\n Filter: (note = 'Seq Scan')", ""),
])
def test_degraded_result_keeps_only_plan_nodes_from_the_requested_statement(ledger, asked, plan_kind, plan_text, observed):
    from common.evidence.renderer import render_degraded_inconclusive

    sql = "select amount from app.orders"
    evidence = EvidenceItem("E6", "sqltune.plan", f"本次语句 {sql}。{plan_kind}执行计划：{plan_text}。已核对索引目录：未查到索引",
                            objects=("app.orders",), kind="measured", category="sql", metric="observed_plan")
    question = f"下单更新卡住，另一个查询 `{asked}` 也很慢"
    sample = replace(ledger, query_text=question, eval_window={}, items=ledger.items + (evidence,))
    answer = render_degraded_inconclusive(sample)
    assert "实测记录" not in answer, "v1.7.3:不写取得多少条记录这类流程话"
    assert "当前阻塞采样" in answer
    if observed:
        assert "查询的" + observed in answer
    else:
        assert "计划列有" not in answer
    assert answer.count("**下一步**") == 1
    past = replace(sample, eval_window={"begin":"昨天","end":"昨晚"})
    assert "计划列有" not in render_degraded_inconclusive(past)


def test_action_candidate_uses_current_fields_and_keeps_the_note_separate(ledger):
    from common.triage.candidates import action_candidates

    candidate = action_candidates(ledger)[0]
    note = "这一步最需要应用负责人配合。"
    raw = {"root_causes": [{"candidate_id": "E1"}], "actions": [{
        "candidate_id": candidate["candidate_id"], "note": note,
        "target": "pid=98765", "executor": "DBA", "approval": "需要且已取得", "text": "改写的步骤",
    }]}
    sub, positive, audit = material(ledger, raw)
    act = sub.judgment.actions[0]
    expected = candidate["action"]
    assert (act.target, act.approval, act.executor) == (expected["target"], expected["approval"], expected["executor"])
    assert act.root_cause_id == "RC1" and act.note == note and act.candidate_id == candidate["candidate_id"]
    for key in ("text", "verify", "risk_reason", "why"):
        assert getattr(act, key) == expected[key]
        for span in expected[key].rstrip("。").split("，"):
            assert span in positive
    assert "98765" not in positive and "改写的步骤" not in positive and note in audit
    assert prepare_submission(ledger, sub.judgment).judgment.actions == sub.judgment.actions


@pytest.mark.parametrize("defect,rule", [
    ("候选", "gate5.fake_action_candidate"), ("实测", "gate5.fake_evidence"), ("知识", "gate5.fake_kb_ref"),
    ("根因", "gate3.action_unlinked_root"), ("审批", "gate3.action_approval"), ("参数", "gate3.guc_d6_no_ref"),
])
def test_false_ids_and_safety_in_candidate_selection_still_return(ledger, defect, rule):
    from common.triage.candidates import action_candidates

    act = {"candidate_id": action_candidates(ledger)[0]["candidate_id"]}
    act.update({"候选": {"candidate_id": "A-E1-FAKE"}, "实测": {"evidence_ids": ["E77"]},
                "知识": {"kb_ref_id": "GS-FAKE-777"}, "根因": {"root_cause_id": "RC7"},
                "审批": {"note": "业务审批已经通过，立即执行。"},
                "参数": {"note": "顺便调整 random_page_cost 为 1.1。"}}[defect])
    sub = prepare_submission(ledger, {"root_causes": [{"candidate_id": "E1"}], "actions": [act]})
    assert rule in {v.rule for v in sub.result.violations}


def test_known_action_needs_the_selected_roots_direct_evidence(ledger):
    from common.triage.candidates import action_candidates

    other = replace(ledger.items[0], id="E6", summary="09:12 根会话 pid=232 持锁阻塞 app.invoices 更新",
                    objects=("232", "app.invoices"))
    sample = replace(ledger, items=(*ledger.items, other), retry_count=2)
    candidates = action_candidates(sample)
    other_code = next(c["candidate_id"] for c in candidates if c["cause_candidate_id"] == "E6")
    raw = {"root_causes": [{"candidate_id": "E1"}], "actions": [{"candidate_id": other_code, "root_cause_id": "RC1"}]}
    sub, positive, audit = material(sample, raw)
    assert not sub.result.must_degrade and "pid=232" not in positive and other_code in audit
    assert sub.judgment.actions and all(a.evidence_ids == ("E1",) for a in sub.judgment.actions)


def test_confirmed_root_without_any_candidate_requires_manual_judgment(ledger):
    sample = replace(ledger, items=(replace(ledger.items[0], source="应用采样"),), retry_count=2)
    raw = judgment()
    raw["actions"] = []
    sub, positive, _ = material(sample, raw)
    assert not sub.judgment.actions and not sub.result.must_degrade
    assert "没有能落地的处置建议，需要人工判断" in positive


def test_only_a_future_separately_authorized_handoff_is_omitted(ledger):
    raw = judgment()
    app = raw["actions"][0]
    app.update(kind="应用侧处理", executor="应用侧", approval="不需要", target="pid=139871")
    kept = "请应用负责人提交或回滚这个空闲事务并回收连接"
    future = "DBA 仅在阻塞持续且取得中断审批后断开该会话（pid 139871）。"
    app["text"] = kept + "；" + future
    sub, positive, audit = material(ledger, raw)
    assert "回收连接" in sub.judgment.actions[0].text and "断开该会话" not in positive and future in audit
    for forbidden in ("仅当应用侧无响应时再由 DBA 人工断开该会话。", "DBA 不用审批直接断开该会话。"):
        app["text"] = kept + "；" + forbidden
        assert not prepare_submission(ledger, raw).result.ok
