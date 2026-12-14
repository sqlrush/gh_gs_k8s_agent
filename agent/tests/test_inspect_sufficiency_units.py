"""第 4 轮充分性检查:缺槽、库外证据时间不在窗口内、单一来源、补采轮次与收尾提示、record 命令写法。"""
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.inspect import slots, sufficiency as suf
from common.inspect.slots import MEASURED, SlotBoard

WINDOW = {"begin": "2026-12-11 09:30:00", "end": "2026-12-11 10:00:00"}


def _ledger(*items, window=WINDOW):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x", "window": window})


def _api(eid, ts):
    return EvidenceItem(id=eid, source="api:api.tpops.alarm.records", summary="告警", category="inspect",
                        metric="phenomenon", ts=ts)


def _sql(eid, ts="2026-12-11 09:50:00"):
    return EvidenceItem(id=eid, source="triage.cpu_rank", summary="CPU 排行", ts=ts)


def _full(board=SlotBoard(), names=slots.SLOTS):
    for name in names:
        board = board.mark(name, MEASURED, "实测")
    return board


def test_core_slots_missing_means_insufficient():
    board = _full(names=("object",))
    report = suf.assess(_ledger(), board, remaining_s=100)
    assert not report.sufficient and report.missing == ("time", "phenomenon")
    assert not report.wrap_up and not report.has_candidates


def test_core_slots_enough_without_candidates():
    report = suf.assess(_ledger(), _full(names=suf.CORE_SLOTS), remaining_s=100)
    assert report.sufficient


def test_candidates_need_problem_slots_and_two_kinds():
    cand = [{"candidate_id": "C1", "title": "锁等待", "evidence_ids": ["E1"]}]
    report = suf.assess(_ledger(_sql("E1")), _full(names=suf.CORE_SLOTS), candidates=cand, remaining_s=100)
    assert report.missing == ("scope", "change")                     # 因果证据槽由候选补上
    assert report.board.get("cause").state == MEASURED
    assert report.single_source and "只有库内 SQL一类来源" in report.single_source[0]
    both = suf.assess(_ledger(_sql("E1"), _api("E2", "2026-12-11 09:40:00")), _full(),
                      candidates=[{**cand[0], "evidence_ids": ["E1", "E2"]}], remaining_s=100)
    assert both.sufficient and both.api_ids == ("E2",)


def test_api_evidence_outside_window_is_flagged():
    ledger = _ledger(_api("E1", "2026-12-11 08:00:00"), _api("E2", "2026-12-11 09:27:00"),
                     _api("E3", "2026-12-11 10:20:00"), _sql("E4", "2026-12-10 00:00:00"))
    report = suf.assess(ledger, _full(), remaining_s=100)
    assert report.outside == ("E1（2026-12-11 08:00:00）", "E3（2026-12-11 10:20:00）")   # 两端各放宽 5 分钟
    assert not report.sufficient
    assert suf.assess(_ledger(_api("E1", "2020-01-01 00:00:00"), window={}), _full()).outside == ()


def test_wrap_up_after_rounds_or_deadline():
    board = _full(names=("object",))
    assert suf.assess(_ledger(), board, rounds_used=2, remaining_s=100).wrap_up
    assert suf.assess(_ledger(), board, rounds_used=1, remaining_s=0).wrap_up
    text = suf.render(suf.assess(_ledger(), board, rounds_used=2, remaining_s=100), ["`x`"])
    assert "不再取证" in text and "`x`" not in text


def test_record_commands_are_copyable():
    cmds = suf.record_commands(("scope", "time"), script_path="/s/inspect.py", ledger_path="/e/k/L1.json",
                               handle="h1", begin="2026-12-11 09:30:00")
    assert cmds[0] == ("`python3 /s/inspect.py record --ledger /e/k/L1.json --session h1"
                       " --why '补范围槽' -- gaussdb-lockwait`")
    assert any("gaussdb-topsql --from '2026-12-11 09:30:00'" in c for c in cmds)
    assert any("--why '补时间槽' -- gaussdb-waitevent" in c for c in cmds)
    assert len(cmds) == len(set(cmds))


def test_render_lists_gaps_and_next_step():
    report = suf.assess(_ledger(), _full(names=("object",)), rounds_used=1, remaining_s=100)
    text = suf.render(report, ["`cmd-a`"], supplemented=("变化：api.tasks 取到 2 条",))
    assert "第 1/2 轮" in text and "结论：不足" in text and "缺的槽：时间、现象" in text
    assert "程序已补采（库外）：变化：api.tasks 取到 2 条" in text and "  `cmd-a`" in text
    ok = suf.render(suf.assess(_ledger(), _full(), remaining_s=100), [])
    assert "结论：充分" in ok and "提交判断" in ok


def test_daily_without_a_health_check_is_not_sufficient():
    from common.evidence.ledger import EvidenceItem, EvidenceLedger
    from common.inspect import slots, sufficiency as sf
    bare = EvidenceLedger(ledger_id="L-s", instance_key="k", env_summary="e", inspect={"window": {}})
    board = slots.SlotBoard.from_dict({})
    report = sf.assess(bare, board, remaining_s=100, need_health=True)
    assert report.health_missing and not report.sufficient
    assert sf.HEALTH_MISSING_LINE in sf.render(report, [])
    health = EvidenceItem(id="E9", source="record:gaussdb-health", category="Overview", metric="概况", value="命中率 99%",
                          ts="2026-03-01 10:00:00", objects=("实例",), summary="Overview 概况：命中率 99%")
    covered = EvidenceLedger(ledger_id="L-s", instance_key="k", env_summary="e", inspect={"window": {}},
                             items=(health,))
    assert not sf.assess(covered, board, remaining_s=100, need_health=True).health_missing
    assert not sf.assess(bare, board, remaining_s=100).health_missing                  # 不是日检不要求
    assert "程序已补跑整体体检（库内）：E9–E9 共 1 条" in sf.render(report, [], health_done="E9–E9 共 1 条")
