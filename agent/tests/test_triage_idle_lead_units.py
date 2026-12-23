"""事务中空闲按语句归并里主次分明的那一类成为根因候选(v1.7.3,common/triage/idle_txn.py)。

守这几条:
  · 同一次取数里某一类占大头(六成以上、至少 10 个)、近 10 分钟还在新开、新开的也数它最多:首诊候选里有它(对象是那一类
    语句),处置有应用侧止血与根治两条;现成确证组合(proof_combo.ready_proof)照填能过证据门,退回提示写出这个组合;
  · 只记了概况(没带 --dims)时从概况原文里认,概况写法以 gaussdb-health iitgroup.py 现算的为准;
  · 不占大头、没有新开、别的类新开更多、问的是过去的时段、巡检画像全开:都不出;
  · 证据门只在会话数与近 10 分钟新开两条都引用时认这条因果闭环。
"""
import importlib.util
import io
import json
import pathlib
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import iitgroup  # noqa: E402

from common import skillrecord  # noqa: E402
from common.evidence import grounding, save_ledger  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.proof_combo import KIND_IDLE_LEAD, proof_hint_lines, ready_proof  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.skillrecord.base import NOTE_METRICS  # noqa: E402
from common.triage import idle_txn  # noqa: E402
from common.triage import switches as tswitch  # noqa: E402
from common.triage.candidates import action_candidates, candidate_causes  # noqa: E402

_DIAGNOSE = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
AT = "2026-12-18 16:07:07"
UPD = "UPDATE trade.t_order SET status = $1, refund_flag = $2 WHERE order_id = $3"
SEL = "SELECT order_id, status FROM trade.t_order WHERE order_id = $1 FOR UPDATE"
QUERY = "order-svc 的连接越来越多，好多会话挂着不动，帮我看看是怎么回事"
SOURCE = "record:gaussdb-health"


def _session(pid, query, age, idle):
    return {"pid": str(pid), "usename": "ord_user", "state": "idle in transaction",
            "xact_age_s": str(age), "state_age_s": str(idle), "query": query}


def _rows(upd=80, upd_recent=20, sel=12, sel_recent=0):
    """UPDATE 那一类 upd 个(其中 upd_recent 个近 10 分钟开始),SELECT … FOR UPDATE 那一类 sel 个(近 10 分钟 sel_recent 个)。"""
    out = [_session(9000 + i, UPD, 8 + i * 25 if i < upd_recent else 700 + i * 30, 5 + i * 25) for i in range(upd)]
    out += [_session(8000 + i, SEL, 100 if i < sel_recent else 11320 - i * 145, 11310 - i * 145) for i in range(sel)]
    return out


def _items(dims=True, start=1, ts=AT, **kw):
    rows = _rows(**kw)
    payload = {"checked_at": ts, "dims": [iitgroup.build(rows, len(rows)).to_dict()], "findings": []}
    raw = skillrecord.convert("gaussdb-health", payload, dims=[idle_txn.GROUP_DIM] if dims else None)
    return tuple(EvidenceItem("E%d" % (start + n), SOURCE, r["summary"], kind=r["kind"], category=r["category"],
                              metric=r["metric"], value=r["value"], objects=tuple(r["objects"]), ts=r["ts"],
                              confirmed=r["metric"] not in NOTE_METRICS)
                 for n, r in enumerate(raw))


def _ledger(items, query=QUERY):
    return EvidenceLedger("20261218-160707-abcdefabcdef", "inst__coredb", "主库", items=tuple(items), query_text=query,
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _by(items, metric, stmt=UPD):
    return next(it for it in items if it.metric == metric and it.objects and it.objects[0].startswith(stmt[:20]))


def _root(ledger, proof):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "title": idle_txn.LEAD_TITLE, "primary_object": proof.primary_object, "evidence_ids": list(proof.evidence_ids),
        "confirm_check": proof.check.to_dict()}]}).confirmed_root_causes()[0]


# ---------------------------------------------------------------- 认出主次分明的那一类

def test_the_dominant_still_opening_statement_is_the_lead():
    items = _items()
    (lead,) = idle_txn.leads(items)
    assert lead.target.startswith("UPDATE trade.t_order") and (lead.sessions, lead.total, lead.recent_n) == (80, 92, 20)
    assert lead.count is _by(items, idle_txn.COUNT_METRIC) and lead.recent is _by(items, idle_txn.RECENT_METRIC)
    assert lead.head is not None and lead.head.metric == idle_txn.HEAD_METRIC and lead.share_pct == 87.0


def test_the_headline_alone_is_read_the_same_way_as_gaussdb_health_writes_it():
    """只记了概况:概况原文是 iitgroup.build 现算的标题,认出的那一类、个数、新开数与逐行读数一致。"""
    (head,) = _items(dims=False)
    assert head.metric == idle_txn.HEAD_METRIC
    groups = idle_txn.head_groups(head)
    assert [(n, r) for _s, n, r in groups] == [(80, 20), (12, 0)] and idle_txn.fetched_of(head) == 92
    (lead,) = idle_txn.leads([head])
    assert lead.count is lead.recent is head and lead.ids == (head.id,)
    assert lead.target == iitgroup.brief(iitgroup.shape(UPD))


def test_no_lead_when_the_statement_is_not_dominant_or_not_opening():
    assert idle_txn.leads(_items(upd=30, upd_recent=10, sel=25)) == (), "不到六成"
    assert idle_txn.leads(_items(upd=8, upd_recent=4, sel=1)) == (), "不到 10 个"
    assert idle_txn.leads(_items(upd_recent=0)) == (), "近 10 分钟没有新开"
    assert idle_txn.leads(_items(upd=80, upd_recent=3, sel=20, sel_recent=5)) == (), "别的类新开得更多"
    assert idle_txn.leads(_items(dims=False, upd_recent=0)) == (), "只有概况时同样要求还在新开"


def test_the_later_run_comes_first():
    early = _items(start=1, ts="2026-12-18 16:00:00")
    late = _items(start=20, ts="2026-12-18 16:07:07")
    leads = idle_txn.leads(early + late)
    assert [lead.count.ts for lead in leads] == ["2026-12-18 16:07:07", "2026-12-18 16:00:00"]


# ---------------------------------------------------------------- 候选、处置与证据门

def test_the_lead_is_a_candidate_with_its_own_proof_and_two_application_side_actions():
    items = _items()
    count, recent = _by(items, idle_txn.COUNT_METRIC), _by(items, idle_txn.RECENT_METRIC)
    (cand,) = candidate_causes(items, query_text=QUERY, eval_window={"mode": "now"})
    assert cand["candidate_id"] == count.id and cand["title"] == idle_txn.LEAD_TITLE
    assert cand["primary_object"].startswith("UPDATE trade.t_order")
    assert cand["confirm_check"]["time_match_ids"] == [recent.id]
    assert cand["confirm_check"]["chain_closed_ids"] == [count.id, recent.id]
    actions = action_candidates(_ledger(items))
    assert [a["candidate_id"] for a in actions] == ["A-%s-APP" % count.id, "A-%s-APP-XACT" % count.id]


def test_no_candidate_for_a_past_window_or_a_full_inspection_profile():
    items = _items()
    assert candidate_causes(items, query_text="昨天下午 3 点 order-svc 的会话挂着不动是怎么回事",
                            eval_window={"mode": "window", "begin": "2026-12-17 15:00:00",
                                         "end": "2026-12-17 16:00:00"}) == []
    assert candidate_causes(items, query_text=QUERY, topics=tswitch.ALL_TOPICS) == []
    assert candidate_causes(items, query_text=QUERY, topics={tswitch.TOPIC_CONN})


def test_the_ready_combination_passes_the_gate_and_the_hint_names_it():
    ledger = _ledger(_items())
    proof = ready_proof(ledger)
    assert proof is not None and proof.kind == KIND_IDLE_LEAD
    assert list(grounding.proof_errors(_root(ledger, proof), ledger)) == []
    (hint,) = proof_hint_lines(proof)
    count, recent = _by(ledger.items, idle_txn.COUNT_METRIC), _by(ledger.items, idle_txn.RECENT_METRIC)
    assert "[%s]" % count.id in hint and "[%s]" % recent.id in hint and "80 个" in hint and "87.0%" in hint
    assert "confirm_check 照这个组合填" in hint


def test_the_headline_only_combination_also_passes():
    ledger = _ledger(_items(dims=False))
    proof = ready_proof(ledger)
    assert proof is not None and proof.evidence_ids == ("E1",)
    assert list(grounding.proof_errors(_root(ledger, proof), ledger)) == []


def test_the_chain_needs_both_the_count_and_the_recent_opens():
    ledger = _ledger(_items())
    count = _by(ledger.items, idle_txn.COUNT_METRIC)
    proof = ready_proof(ledger)
    alone = replace(proof.check, chain_closed_ids=(count.id,))
    root = _root(ledger, replace(proof, check=alone))
    assert ("confirm_check.chain_closed_ids", grounding._chain_missing(ledger)) in list(grounding.proof_errors(root, ledger))
    assert not idle_txn.closes(count, [count], ledger.items)


def test_no_combination_without_a_lead():
    assert ready_proof(_ledger(_items(upd_recent=0))) is None


# ---------------------------------------------------------------- 退回提示与照候选提交(diagnose.py render)

def _render(tmp_path, monkeypatch, capsys, judgment):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")   # 首诊开始之后取的数才算本次的
    path = save_ledger(replace(_ledger(_items(ts=now)), started_at=time.time() - 60))
    spec = importlib.util.spec_from_file_location("diagnose_idle_lead", _DIAGNOSE)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    rc = cli.main(["render", "--ledger", str(path), "--judgment", "-"])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_the_rejection_offers_the_candidate_and_the_ready_combination(tmp_path, monkeypatch, capsys):
    """rc10:按应用自写的根因被退回时,退回提示里「可选根因编号」原先是空的;现在有这一类的候选和照填能过的组合。"""
    items = _items()
    count = _by(items, idle_txn.COUNT_METRIC)
    judgment = {"status": "confirmed", "actions": [], "root_causes": [{
        "title": "order-svc 事务未提交", "primary_object": "order-svc", "evidence_ids": [count.id],
        "confirm_check": {"exists_ids": [count.id], "time_match_ids": [count.id], "magnitude_ids": [count.id],
                          "chain_closed_ids": [count.id]}}]}
    rc, _out, err = _render(tmp_path, monkeypatch, capsys, judgment)
    assert rc != 0 and "可选根因编号：%s" % count.id in err
    assert "A-%s-APP" % count.id in err
    (hint,) = proof_hint_lines(ready_proof(_ledger(items)))
    assert hint in err


def test_submitting_the_candidate_with_its_actions_passes_the_gate(tmp_path, monkeypatch, capsys):
    cid = _by(_items(), idle_txn.COUNT_METRIC).id
    judgment = {"status": "confirmed", "root_causes": [{"candidate_id": cid}],
                "actions": [{"root_cause_id": "RC1", "candidate_id": "A-%s-APP" % cid},
                            {"root_cause_id": "RC1", "candidate_id": "A-%s-APP-XACT" % cid}]}
    rc, out, _err = _render(tmp_path, monkeypatch, capsys, judgment)
    assert rc == 0 and "证据门校验通过" in out and idle_txn.LEAD_TITLE in out


def test_closing_keeps_both_statement_groups_without_parameter_values():
    from common.evidence.renderer import render_degraded_inconclusive
    text = render_degraded_inconclusive(_ledger(_items(upd=74, sel=17)))
    assert "74 个" in text and "17 个" in text and "refund_flag" in text and "FOR UPDATE" in text
    assert "人工" in text and "$1" not in text and "WHERE order_id" not in text
    assert "refund_flag" not in render_degraded_inconclusive(_ledger(_items(), "上个月哪天慢"))
