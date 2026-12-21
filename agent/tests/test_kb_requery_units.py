"""v1.7.3 rc5:record 记完实测后按新出现的现象词补查知识库(common/triage/kb_requery)。名称、指标都是合成输入。

首诊检索只有原话与首诊特征,决定性的读数(一大批 autonomoustransaction 连接、过滤条件里的自定义函数)常在后面才取到,
对应的本地先例排不上来。守这几条:新现象词才补查;补查前两名里台账没有、本身讲这个现象的先例最多并入两条、
标明由哪些现象补查到;
同一现象不反复补查;补查出错不影响实测记录。
"""
import pathlib
from dataclasses import replace

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import kb_requery, phenomena

QUESTION = "接口大面积超时,应用拿不到数据库连接"
OLD = {"id": "S3-20240102-APP-未提交事务阻塞变更", "title": "未提交事务阻塞变更", "score": 1.6, "conclusion": "已确认"}


def case(n, title):
    return {"id": "S3-2024010%d-APP-%s" % (n, title), "title": title, "score": 1.5, "conclusion": "已确认"}


@pytest.fixture
def ledger():
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="GaussDB Kernel 505.2.1", query_text=QUESTION,
                          kb_hits={"precedents": [OLD], "rules": []},
                          items=(EvidenceItem("E1", "triage.lock_chain", "根会话 state=active 挡住 172 个会话"),))


def add(ledger, *summaries):
    start = len(ledger.items) + 1
    items = tuple(EvidenceItem("E%d" % (start + i), "gaussdb-health", s) for i, s in enumerate(summaries))
    return replace(ledger, items=ledger.items + items), items


@pytest.mark.parametrize("summary,term", [
    ("连接最多的应用 autonomoustransaction = 244 条", "自治事务"),
    ("Filter: ((notice_cat)::text = (mch.f_split_part_n($3, '|'::character varying, 2))::text)", "过滤条件调用自定义函数"),
    ("Top context:SPI Proc(67.23 GB)", "存储过程 SPI Proc"),
    ("复制槽 drs_cdc 不活跃,catalog_xmin 7017966380", "复制槽 catalog_xmin"),
])
def test_evidence_terms(summary, term):
    assert term in phenomena.evidence_terms([EvidenceItem("E1", "x", summary)])


@pytest.mark.parametrize("summary", [
    "Filter: (pg_catalog.lower(name) = 'a')",                 # 系统函数
    "Filter: (dbe_lob.getlength(doc) > 0)",                   # 内置包
    "Index Cond: (n.cust_id = '64776382490')",                # 限定列名不是函数调用
])
def test_builtin_calls_are_not_udf_filters(summary):
    assert "过滤条件调用自定义函数" not in phenomena.evidence_terms([EvidenceItem("E1", "x", summary)])


def test_new_phenomenon_adds_top_ranked_precedents(ledger):
    seen = []
    hits = [case(5, "小表热点页面与自治事务"), OLD, case(6, "热点行争用"), case(7, "排第四")]
    led, added = add(ledger, "连接最多的应用 autonomoustransaction = 244 条")
    updated, found = kb_requery.requery(led, added, kb_dir=pathlib.Path("/kb"),
                                        search=lambda text, *_: seen.append(text) or hits)
    assert seen == [QUESTION + " 自治事务"]
    assert [p["id"] for p in found] == [hits[0]["id"]]          # 前两名里只有第一名是新的;第三名不收
    assert found[0]["via"] == "实测补查:自治事务"
    assert [p["id"] for p in updated.kb_hits["precedents"]] == [OLD["id"], hits[0]["id"]]
    assert updated.kb_hits["rules"] == [] and updated.items == led.items
    note = "\n".join(kb_requery.requery_lines(found))
    assert "现象：自治事务" in note and hits[0]["id"] in note and "kb.py show" in note


def test_same_phenomenon_is_not_requeried(ledger):
    led, first = add(ledger, "autonomoustransaction 244 条")
    led, again = add(led, "autonomoustransaction 仍有 240 条")
    calls = []
    updated, found = kb_requery.requery(led, again, kb_dir=pathlib.Path("/kb"), search=lambda *a: calls.append(a) or [])
    assert (updated, found, calls) == (led, (), [])


def test_no_phenomenon_or_no_kb_means_no_search(ledger):
    led, added = add(ledger, "实例 连接数 901/1000")
    boom = lambda *_: pytest.fail("不该检索")  # noqa: E731
    assert kb_requery.requery(led, added, kb_dir=pathlib.Path("/kb"), search=boom) == (led, ())
    led2, added2 = add(ledger, "autonomoustransaction 244 条")
    assert kb_requery.requery(led2, added2, kb_dir=None, search=boom) == (led2, ())
    hook = kb_requery.record_hook(pathlib.Path("/no/such/kb"))           # 没有知识库:不补查,下一步照给
    updated, lines = hook(led2, added2)
    assert updated == led2 and lines[0] == phenomena.NEXT_STEP_TITLE and "gaussdb-procinfo" in lines[1]


def test_at_most_two_new_precedents(ledger):
    hits = [case(5, "自治事务耗尽连接"), case(6, "存储过程吃内存"), case(7, "自治事务另一案")]
    led, added = add(ledger, "autonomoustransaction 244 条;SPI Proc 60 GB")
    _, found = kb_requery.requery(led, added, kb_dir=pathlib.Path("/kb"), search=lambda *_: hits)
    assert len(found) == kb_requery.MAX_NEW_PRECEDENTS == 2


def test_off_topic_high_rank_precedent_is_not_merged(ledger):
    """补查第二名讲的是别的事(集中建连),只在对照项里提到自治事务:不并入,免得多一条要逐条说明的先例。"""
    burst = dict(case(6, "外部缓存故障引发集中建连"),
                 distinguishing_evidence="连接冲高前应用节点集中新建连接。\n- 与「自治事务耗尽连接」区分:那一案是自治事务另占连接。")
    hot = dict(case(5, "小表热点页面耗尽连接池"), distinguishing_evidence="本案慢 SQL 都在自治事务里,每次调用另占一个本地连接。")
    led, added = add(ledger, "autonomoustransaction 244 条")
    _, found = kb_requery.requery(led, added, kb_dir=pathlib.Path("/kb"), search=lambda *_: [hot, burst])
    assert [p["id"] for p in found] == [hot["id"]]


# ---------------------------------------------------------------- 挂进 record

ROW = {"source": "gaussdb-health", "category": "conn", "metric": "连接最多的应用", "value": 244,
       "objects": ["autonomoustransaction"], "summary": "连接最多的应用 autonomoustransaction = 244 条", "severity": 1}


class _Proc:
    def __init__(self, stdout):
        self.stdout, self.returncode, self.stderr = stdout, 0, ""


def _record(monkeypatch, ledger, enrich):
    monkeypatch.setattr(skillrecord, "supported", lambda: ["gaussdb-health"])
    monkeypatch.setattr(skillrecord, "convert", lambda skill, payload, **kw: [ROW])
    state, out, err = {"ledger": ledger}, [], []

    def update(fn):
        state["ledger"] = fn(state["ledger"])

    rc = skillrec.cli(["--", "gaussdb-health"], ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0, update=update,
                      skills_dir=pathlib.Path("/skills"), session="s1", run=lambda cmd, **kw: _Proc('{"ok": 1}'),
                      out=out.append, err=err.append, enrich=enrich)
    return rc, state["ledger"], "\n".join(out), "\n".join(err)


def test_record_merges_requeried_precedents(monkeypatch, ledger):
    new = case(5, "小表热点页面与自治事务")

    def enrich(led, added):
        updated, found = kb_requery.requery(led, added, kb_dir=pathlib.Path("/kb"), search=lambda *_: [new])
        return updated, kb_requery.requery_lines(found)

    rc, saved, out, err = _record(monkeypatch, ledger, enrich)
    assert rc == 0 and not err
    assert [p["id"] for p in saved.kb_hits["precedents"]] == [OLD["id"], new["id"]]
    assert "已记入台账 1 条" in out and "新增可对照的先例：" + new["id"] in out


def test_requery_failure_keeps_the_record(monkeypatch, ledger):
    def enrich(led, added):
        raise RuntimeError("索引损坏")

    rc, saved, out, err = _record(monkeypatch, ledger, enrich)
    assert rc == 0 and len(saved.items) == 2 and saved.kb_hits == ledger.kb_hits
    assert "已记入台账 1 条" in out and "实测已照常记入台账" in err


@pytest.mark.parametrize("summary,needle", [
    ("连接最多的应用 autonomoustransaction = 244 条", "CALL / SELECT <模式.过程>"),
    ("会话 stm_job@JobWorker 内存 74.10 GB", "下一轮作业还会再跑"),
    ("Filter: ((n.cat)::text = (app.f_split(n.x, '|', 2))::text)", "VOLATILE"),
])
def test_next_step_for_new_phenomenon(ledger, summary, needle):
    led, added = add(ledger, summary)
    lines = phenomena.next_step_lines(phenomena.fresh_terms(led, added))
    assert lines[0] == phenomena.NEXT_STEP_TITLE and any(needle in line for line in lines)
    again, more = add(led, summary)
    assert phenomena.next_step_lines(phenomena.fresh_terms(again, more)) == []      # 同一现象只提一次
