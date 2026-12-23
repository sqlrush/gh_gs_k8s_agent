from dataclasses import replace

from common.triage import summary
from test_triage_nextrec_units import _window_pack


def dual(key="S3-221-APP-" + "很长很长的历史交易" * 14):
    return {"precedents": [{"id": key, "conclusion": "待验证" * 200, "distinguishing_evidence": "核对事务起点",
                             "anti_patterns": ["不要照搬"]}],
            "graph_paths": [{"symptom": "等待", "cause": "事务", "cases": ["case:" + key]}]}


def test_dual_hit_preserves_measured_fact(tmp_path):
    pack = _window_pack(tmp_path)
    ev = replace(pack.evidence[0], confirmed=True, summary="本次实测 39 MB")
    text = summary.render_triage_summary(replace(pack, kb_hits=dual(), evidence=(ev,)), ledger_path="/tmp/e.json")
    assert len(text.encode()) <= 2048 and "查明细" in text and ev.summary in text
    assert "图谱待核" in text and "原文" in text and "核对事务起点" in text
    assert text.count("S3-221") == 1


def test_colliding_ids_are_not_abbreviated():
    from common.triage.kb_brief import brief_candidates
    hits = dual()
    hits["precedents"].append({"id": "S3-221-其他"})
    brief, = brief_candidates(hits, [])
    assert "先例第1条" in brief and "S3-221" not in brief
    assert not brief_candidates(hits, (), byte_limit=8)
    assert not brief_candidates({}, ())
    hits.pop("precedents")
    assert "图谱待核" in brief_candidates(hits, ())[0]
    assert "原文+" not in brief_candidates(hits, ())[0]


def test_lexical_expansion_limited_to_original_symptom():
    from common.kb.text import symptom_tokens
    assert "snapshot" in symptom_tokens("导入的时候报快照太老")
    assert "nowait" in symptom_tokens("写明不等待却卡住了")
    assert not symptom_tokens("连接数")
    assert not symptom_tokens("ALTER TABLE 新建表")
