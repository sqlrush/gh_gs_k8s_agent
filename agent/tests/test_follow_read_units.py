"""同一个 record 在时间和取证范围都允许时补查唯一相关对象。"""
from dataclasses import replace

from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import follow_read

TOP, TUNE, PROC, MEM = ("gaussdb-"+s for s in ("topsql", "sqltune", "procinfo", "memanalyze"))
AVAILABLE = (TOP, TUNE, PROC, MEM)
LEDGER = EvidenceLedger("L", "inst", "", query_text="CPU 在上涨，原因是什么")


def ev(skill, metric, value, name="7", **kw):
    return EvidenceItem("E1", "record:"+skill, kw.pop("summary", "读数"), objects=(name,),
                        metric=metric, value=value, **kw)


HOT = (ev(TOP, "cpu_sec", 80), ev(TOP, "calls", 17),
       ev(TOP, "cpu_sec", 30, "19"), ev(TOP, "calls", 600, "19"))
FUNCTION = ev(TUNE, "易变性", "未知", "biz.compute", category="计划条件里的自定义函数")
JOB = ev(MEM+" snapshot", "已用", "8 GB", "123.45", category="L3 会话",
         summary="此刻，L3 会话：123.45 的 已用 = 8 GB（用户=app，应用=JobWorker，状态=active，SQL=call biz.daily(1)）")


def test_only_one_measured_target_can_be_followed():
    choose = follow_read.choose
    assert choose(HOT, (), AVAILABLE) == (TUNE, "7")
    assert not choose(HOT[:2], (), AVAILABLE)
    assert not choose(HOT+(ev(TOP, "cpu_sec", 80, "19"),), (), AVAILABLE)
    assert not choose(HOT, (ev(TUNE, "x", 1),), AVAILABLE)
    assert not choose(HOT, (), (PROC,))
    assert choose([FUNCTION], (), AVAILABLE) == (PROC, "biz.compute")
    assert choose([JOB], (), AVAILABLE) == (PROC, "biz.daily")
    assert not choose([JOB], (ev(PROC, "x", 2, "biz.daily"),), AVAILABLE)
    embedded = JOB.summary.replace("应用=JobWorker", "应用=client，状态=active，SQL=select '应用=JobWorker")
    assert not choose([replace(JOB, summary=embedded)], (), AVAILABLE)
    assert not choose([JOB, replace(JOB, objects=("678",), summary=JOB.summary.replace("daily", "daily_b"))], (), AVAILABLE)
    for bad in (replace(FUNCTION, confirmed=False), replace(FUNCTION, objects=("x.r;ls",)),
                replace(FUNCTION, objects=("pg_catalog.func",)), replace(FUNCTION, source="other"),
                replace(JOB, summary=JOB.summary.replace("active", "idle")),
                replace(JOB, summary=JOB.summary.replace("call", "select 'call")),
                replace(JOB, kind="inferred"), replace(JOB, metric="峰值")):
        assert not choose([bad], (), AVAILABLE)


def test_l3_rows_from_same_snapshot_and_graceful_missing_dimension():
    def convert(skill, payload, *, dims):
        assert skill == MEM and dims == ["L3 会话"]
        if not payload:
            raise ValueError("未返回会话")
        return ["expanded"]
    assert skillrec._with_pointed(MEM, {"mode":"snapshot"}, convert, []) == (["expanded"], ("L3 会话",))
    assert skillrec._with_pointed(MEM, {}, convert, []) == ([], ())
    assert skillrec._with_pointed(MEM, {"mode":"history"}, convert, []) == ([], ())


def test_bounded_follow_keeps_first_result_and_uses_same_session(monkeypatch, capsys):
    seen = []
    def execute(argv, **ctx):
        seen.append((tuple(argv), ctx["session"], ctx["ledger_ref"], ctx["budget_s"]))
        if argv[0] == PROC:
            return 3
        batch = HOT if argv[0] == TOP else (FUNCTION,)
        ctx["enrich"](replace(ctx["ledger"], items=ctx["ledger"].items+batch), batch)
        return 0
    monkeypatch.setattr(skillrec, "cli", execute)
    monkeypatch.setattr(follow_read.nextrec, "available_skills", lambda: AVAILABLE)
    def run(ledger=LEDGER, budget=49, enabled=True):
        seen.clear()
        return follow_read.collect((TOP, "--from", "x", "--to", "y"), enabled=enabled,
                                   ledger=ledger, ledger_ref="L", session="sess", budget_s=budget,
                                   timeout_cap=None, enrich=lambda l, a: (l, []))
    assert run() == 0 and [c[0][0] for c in seen] == [TOP, TUNE, PROC]
    assert all(c[1:3] == ("sess", "L") and c[3] <= 49 for c in seen)
    assert "保留" in capsys.readouterr().out
    assert run(budget=120) == 0 and max(step[3] for step in seen) <= 70
    assert run(budget=13) == 0 and len(seen)==1
    assert run(enabled=False) == 0 and len(seen)==1
    for ledger in (replace(LEDGER, inspect={"inspect": True}), replace(LEDGER, compound_leads=("lock",)),
                   replace(LEDGER, query_text="只看当前数据，不要再调用工具")):
        assert run(ledger) == 0 and len(seen)==1

def test_dominant_active_job_requires_comparable_current_readings():
    def smaller(value):
        return replace(JOB, objects=("456",), value=value,
                       summary=JOB.summary.replace("daily", "small").replace("8 GB", value))
    for value in ("256 MB", "2 GB", "4096 KB"):
        assert follow_read.choose([smaller(value), JOB], (), AVAILABLE) == (PROC, "biz.daily")
    for value in ("3 GB", "未知", "8", "0 GB"):
        assert not follow_read.choose([smaller(value), JOB], (), AVAILABLE)
    assert not follow_read.choose([FUNCTION, JOB], (), AVAILABLE)


def test_compare_only_requested_day_within_one_budget(monkeypatch):
    change = replace(FUNCTION, source="triage.changes", summary="近 24 小时：GUC 参数变化未取数")
    ledger = replace(LEDGER, query_text="CPU 比昨天同一时间高，怎么处理", items=(change,))
    seen = []
    def execute(argv, **ctx):
        seen.append(tuple(argv))
        batch = HOT if argv[0] == TOP else (FUNCTION,)
        ctx["enrich"](replace(ledger, items=ledger.items+batch), batch)
        return 0
    monkeypatch.setattr(skillrec, "cli", execute)
    monkeypatch.setattr(follow_read.nextrec, "available_skills", lambda: AVAILABLE+("gaussdb-changes",))
    def run(current, start="2026-01-01 08:00"):
        seen.clear()
        follow_read.collect((TOP, "--from", start, "--to", "2026-01-01 10:00"), enabled=True,
                            ledger=current, ledger_ref="L", session="s", budget_s=50, timeout_cap=60,
                            enrich=lambda current, added: (current, []))
    run(ledger)
    assert seen[1:] == [(TUNE,"7"), (PROC,"biz.compute"), ("gaussdb-changes",),
                        (TOP,"--from","2025-12-31 08:00","--to","2025-12-31 10:00")]
    run(replace(ledger, items=()))
    assert len(seen) == 4 and ("gaussdb-changes",) not in seen
    run(ledger, "2026-01-01 08:00; x")
    assert len(seen) == 3
    run(replace(ledger,query_text="只看今天 CPU，不要查昨天同一时间"))
    assert len(seen) == 1
