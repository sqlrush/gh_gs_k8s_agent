"""首诊必查的白名单条目要库名参数时填本会话的业务库(v1.7.7 第 14 轮 WL-08)。

现场:h-v177-quality14-legacy/H-WL-08__wmqmDxE(备库回放冲突)。检索命中此前按申请登记的直接可用条目 #8021
(ext.pg_stat_database_conflicts_64816b,必填参数 db_name),must_check_run._fill 只跳过 dbName、不认 db_name,
判成「没有参数填得上的直接可用条目」,同一行又照抄检索的 next「#8021 ……先执行它」,自相矛盾;模型多吃一轮才执行。

改法(通用机制):直接可用条目的必填参数 db_name / datname 填本会话登录的业务库(Connection.database,库名须是
普通标识符);没有业务库时照旧判填不上。

夹具(tests/fixtures/v177/wl_lookup/wmqmDxE_found.json):按现场台账 wl_found(编号、名称、判定、how 里的参数)
与首诊回包里逐字的 next 拼出的检索结果切片。
"""
import io
import json
import pathlib
import subprocess
from dataclasses import replace

from common.triage import must_check
from common.triage import must_check_run as tmc_run
from test_triage_detail_units import Runner, diagnose_cli

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "wl_lookup" / "wmqmDxE_found.json"
QUERY = ("db-standby2(coredb 库)上 report-svc 跑的报表这几天老是跑到一半被取消，报错是 canceling statement due to "
         "conflict with recovery。我们主库每天夜里有个作业会 TRUNCATE 一张中间表，是不是它搞的？帮我确认一下到底是什么原因，该怎么处理。")
RUN = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "db_name=coredb")
CONTRADICTION = (tmc_run.NO_ENTRY, "先执行它")


def _found():
    return json.loads(FIX.read_text(encoding="utf-8"))


def _runner(database, calls):
    def collect(argv, budget_s, cap):
        calls.append(tuple(argv))
        print("已记入台账 3 条（E6–E8），来源 gaussdb-whitelist run：\n- [E7] datname=coredb 的 confl_snapshot = 17\n", end="")
        return 0
    return tmc_run.Runner(collect=collect, search=lambda need, cap: _found(), plan_branch=lambda sid, cap: (0, ""),
                          render_left=lambda: 150.0, env={}, database=database)


def _lookup():
    checks = [c for c in must_check.plan(QUERY) if c.lookup]
    assert checks, "现场这题挑出了检索类必查"
    return checks


def test_db_name_is_filled_with_the_session_business_database():
    calls = []
    outcome = _runner("coredb", calls).run(_lookup())
    assert calls == [RUN] and outcome.executed == (RUN,)
    assert "执行 #8021" in outcome.text and not all(c in outcome.text for c in CONTRADICTION), outcome.text
    assert not outcome.skipped and set(outcome.done) & must_check.LOOKUP_KINDS


def test_datname_is_filled_too_and_odd_or_missing_databases_are_not():
    entry = {"candidates": [{"id": "77", "verdict": "direct",
                             "summary": {"params": [{"name": "datname", "required": True}]}}]}
    assert tmc_run.pick_entry(entry, "", "coredb") == ("gaussdb-whitelist", "run", "--id", "77", "--param", "datname=coredb")
    assert tmc_run.pick_entry(entry, "") is None
    assert tmc_run.pick_entry(entry, "", "core db;x") is None


def test_triage_runs_the_registered_entry_with_the_business_database(tmp_path, monkeypatch, capsys):
    from common import session
    from common.config import Connection
    from common.triage import follow_read

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-1")
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="coredb", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_a, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    collect = cli.tpack.collect_triage
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *a, **kw: (lambda pack: replace(
        pack, stop_decision=replace(pack.stop_decision, code="STOP_EVIDENCE_INSUFFICIENT")))(collect(*a, **kw)))
    real_search = tmc_run.search
    reply = subprocess.CompletedProcess([], 0, stdout=json.dumps(_found(), ensure_ascii=False), stderr="")
    drafts = []

    def search(skills, sess, ledger, need, timeout, run=None, draft=""):
        drafts.append(draft)
        return real_search(skills, sess, ledger, need, timeout, run=lambda *a, **k: reply, draft=draft)
    monkeypatch.setattr(cli.tmc_run, "search", search)
    ran = []

    def fake_collect(argv, **kw):
        ran.append(tuple(argv))
        print("已记入台账 1 条（E6），来源 gaussdb-whitelist run：\n- [E6] datname=coredb 的 confl_snapshot = 17\n", end="")
        return 0
    monkeypatch.setattr(follow_read, "collect", fake_collect)
    monkeypatch.setattr("sys.stdin", io.StringIO(QUERY))
    assert cli.main(["triage", "--session", handle, "--query-stdin"]) == 0
    body = capsys.readouterr().out.rpartition("GSDB_TRIAGE_CLOCK ")[0]
    assert ran == [("--", *RUN)], ran
    assert drafts == [""], "只有权限类带草稿检索"
    assert "$ record -- " + " ".join(RUN) in body, body
    assert not all(c in body for c in CONTRADICTION), body
