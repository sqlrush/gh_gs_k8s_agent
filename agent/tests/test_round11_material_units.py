from dataclasses import replace
from types import SimpleNamespace

from common.evidence import brief_prose, action_writing
from common.evidence.ledger import EvidenceLedger
from common.inspect import attention, closing
from common.triage import kb_terms, nextrec, summary
from test_triage_nextrec_units import _window_pack


def test_distinguish_failure_of_collection_and_uncertain_cause():
    rc = SimpleNamespace(title="连接计划变化", missing="尚未核实参数生效范围；统计、参数和数据分布不变时，下次执行仍可能选到同类计划")
    judgment = SimpleNamespace(status="potential", confirmed_root_causes=lambda: [rc])
    ledger = EvidenceLedger("L", "db", "", inspect={"sparse": True})
    def recheck(unchecked):
        result = closing.with_gaps(dict(unchecked=unchecked), ledger, SimpleNamespace(judgment=judgment))
        assert rc.missing.split("；")[0] in "".join(result["unchecked"])
        return attention.from_state(judgment, result)
    only = recheck([])
    assert len(only) == 1 and "参数生效范围" in only[0] and "下次执行" not in only[0] and "权限" not in only[0]
    both = recheck(["mgmt"])
    assert len(both) == 2 and "管控平台" in both[1] and "参数生效范围" not in both[1]
    rc.missing = "未查到批次完成时刻；下一次执行的绑定值尚缺"
    assert "下一次执行的绑定值尚缺" in recheck([])[0]


def test_inspection_preserves_actual_statement_without_editing_tags():
    statement = "ANALYZE m.test2"
    notes = brief_prose.naturalize(["  " + action_writing.STATEMENT_GIVEN % f"`{statement}`"])
    assert all("具体语句=" not in s and "正文用代码块" not in s for s in notes)
    assert statement in "".join(notes) and "人工执行" in "".join(notes)


def test_targeted_current_scope_read_and_kb_guidance(tmp_path, monkeypatch):
    monkeypatch.setattr(nextrec, "available_skills", lambda: ("gaussdb-memanalyze", "gaussdb-changes", "gaussdb-health"))
    q = "内存不足重启后报表中间表 m.test2 里的记录全没了"
    p = replace(_window_pack(tmp_path), query_text=q, evidence=(), eval_window={})
    plan = summary.record_suggestions(p)
    assert plan[0].skill == "gaussdb-changes" and "gaussdb-memanalyze" not in [s.skill for s in plan]
    assert summary.first_read(p) == ()
    txt = summary.render_triage_summary(p)
    assert all(x in txt for x in ["relpersistence", "先例", "创建"])
    assert len(txt.encode()) <= summary.MAX_SUMMARY_BYTES
    assert not nextrec.suggestions(q, {}, ("gaussdb-memanalyze",))
    assert summary.first_read(replace(p, query_text="报表运行很慢，动态内存用量过高"))[0] == "gaussdb-memanalyze"


def test_lock_search_feature_is_specific_to_the_observed_application():
    def signals(name):
        return kb_terms._lock_features(SimpleNamespace(root_sessions=[{"app_name": name, "state": "active"}], has_cycle=False))[0]
    assert "自治事务" in signals("AutonomousTransaction")
    assert "自治事务" not in signals("monitor-autonomoustransaction")
