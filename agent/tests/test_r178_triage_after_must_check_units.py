"""首诊的提交块与白名单检索提示在必查之后生成(v1.7.8,diagnose.py triage → common/triage/checked_submission.py)。

1.7.7 先生成摘要、提交块和检索提示,再跑必查:
  · 必查当场执行了白名单条目(#8021 备库回放冲突分类、#56 库级连接上限),回包里照样写「白名单：所报现象还没解释时
    检索一次」,模型再检索又被引去执行同一条目;
  · 必查读数已凑齐确证条件(confl_snapshot=412 配统计重置时刻、全局索引 indisusable=f、事务中空闲按语句归并占大头),
    提交块仍是 inconclusive / db_normal,还写着「本次还没有可选的根因和处置编号」。
命令按 SKILL.md 的原样写法(diagnose.py triage --session <句柄> --query …)执行;必查换成假的 _run_must_checks:
把现场台账必查之后的条目写回本轮台账(tests/fixtures/v177/r15_wl/*_after_must_check.json),回包用现场原文的样式。
"""
import json
import pathlib
from dataclasses import replace

from common.evidence.ledger import EvidenceLedger, load_ledger, update_ledger
from common.evidence.submission import prepare_submission
from common.triage import must_check_run as tmc_run
from common.triage import summary as tsummary
from test_triage_detail_units import Runner, diagnose_cli

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"
NO_CANDIDATE = "本次还没有可选的根因和处置编号"


def _fixture(name):
    return EvidenceLedger.from_dict(json.loads((FIX / ("%s_after_must_check.json" % name)).read_text(encoding="utf-8")))


def _run_text(argv, span, rows):
    head = "白名单检索「x」：执行 #%s。\n" % argv[3] if argv[0] == "gaussdb-whitelist" else ""
    return (tmc_run.HEAD + "\n" + head + "$ record -- " + " ".join(argv) + "\n"
            + "已记入台账 %d 条（%s），来源 %s：\n" % (len(rows), span, argv[0]) + "".join(rows))


def _triage(tmp_path, monkeypatch, capsys, name, argv, span, *, code="STOP_EVIDENCE_INSUFFICIENT"):
    from common import session
    from common.config import Connection

    fx = _fixture(name)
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
        pack, stop_decision=replace(pack.stop_decision, code=code)))(collect(*a, **kw)))
    first, last = (span.split("–") + [span])[:2]
    rows = ["- [%s] %s\n" % (it.id, it.summary[:160]) for it in fx.items
            if int(first[1:]) <= int(it.id[1:]) <= int(last[1:])]

    def fake_run(checks, ledger, ledger_path, handle_):
        # 现场读数的时刻是库钟点,测试里没有实例档案的库钟偏移:首诊开始时刻置 0,读数都按本轮的算
        update_ledger(str(ledger_path), load_ledger(str(ledger_path)), lambda cur: replace(
            cur, items=fx.items, eval_window=fx.eval_window, query_text=fx.query_text, started_at=0.0))
        return tmc_run.Outcome(_run_text(argv, span, rows), ("x",), executed=(tuple(argv),))
    monkeypatch.setattr(cli, "_run_must_checks", fake_run)
    assert cli.main(["triage", "--session", handle, "--query", fx.query_text]) == 0
    out = capsys.readouterr().out
    body, _, clock = out.rpartition("GSDB_TRIAGE_CLOCK ")
    clock = json.loads(clock)
    assert body.endswith(clock["submission"]), body[-800:]
    return cli, body, clock


def _judgment(submission):
    lines = submission.rstrip("\n").split("\n")
    return json.loads(lines[-2])


def test_ready_breakdown_proof_from_the_must_check_becomes_a_confirmed_submission(tmp_path, monkeypatch, capsys):
    argv = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "db_name=coredb")
    cli, body, clock = _triage(tmp_path, monkeypatch, capsys, "wl08_xjqdemx", argv, "E6–E11")
    judgment = _judgment(clock["submission"])
    assert judgment["status"] == "confirmed", clock["submission"]
    root, = judgment["root_causes"]
    assert root["primary_object"] == "datname=coredb" and "E9" in root["evidence_ids"], root
    assert root["confirm_check"]["time_match_ids"] == ["E5"] and "412" in root["db_mechanism"], root
    assert NO_CANDIDATE not in body, body[-1500:]
    ledger = load_ledger(clock["ledger_file"])
    checked = prepare_submission(ledger, judgment).result
    assert all(v.rule.startswith("gate4.") for v in checked.violations), checked.violations


def test_executed_whitelist_entry_is_marked_done_instead_of_asking_for_another_search(tmp_path, monkeypatch, capsys):
    argv = ("gaussdb-whitelist", "run", "--id", "56")
    cli, body, clock = _triage(tmp_path, monkeypatch, capsys, "wl12_anpdpqh", argv, "E8–E12")
    assert cli.WL_SEARCH_HINT not in body, body[-1500:]
    assert "#56 已执行（E8–E12），不要重跑" in body, body[-1500:]
    tail = body[:len(body) - len(clock["submission"])]
    assert tail.rstrip("\n").endswith("不要重跑；还缺别的数据时再检索一次，--need 只写还缺的那一项"), tail[-400:]
    assert _judgment(clock["submission"])["status"] == "inconclusive", "台账没有候选也没有组合:提交块照旧"
    assert NO_CANDIDATE in clock["submission"]


def test_persistent_state_read_by_the_must_check_replaces_the_db_normal_template(tmp_path, monkeypatch, capsys):
    argv = ("gaussdb-whitelist", "run", "--id", "8021", "--param", "schema_name=acct", "--param", "table_name=t_trade")
    _cli, body, clock = _triage(tmp_path, monkeypatch, capsys, "wlc02gold_5xkq4s2", argv, "E7–E8",
                                code="STOP_DB_NORMAL")
    judgment = _judgment(clock["submission"])
    assert judgment["status"] == "confirmed" and judgment["root_causes"][0]["primary_object"] == "acct.t_trade", judgment
    assert "indisusable=f" in judgment["root_causes"][0]["db_mechanism"], judgment


def test_candidate_from_the_must_check_gets_the_ledger_submission_with_its_action(tmp_path, monkeypatch, capsys):
    argv = ("gaussdb-health", "--include", "overview,conn,xact")
    _cli, body, clock = _triage(tmp_path, monkeypatch, capsys, "wl03l0_qksfzy8", argv, "E9–E31")
    judgment = _judgment(clock["submission"])
    assert judgment["status"] == "confirmed" and judgment["root_causes"][0]["candidate_id"] == "E24", judgment
    assert judgment["actions"] == [{"root_cause_id": "RC1", "candidate_id": "A-E24-APP"}], judgment
    assert NO_CANDIDATE not in body and "可选根因编号：E24" in clock["submission"], clock["submission"]


def test_the_original_title_is_kept_when_the_triage_asked_for_a_step_first():
    from common.triage import checked_submission as tchecked

    original = tsummary.submission_block({"status": "inconclusive"}, "/L.json", "h1",
                                         title=tsummary.CONN_SHORT_TITLE, script_path="/d.py")
    block = tchecked.submission_after(_fixture("wl08_xjqdemx"), "/L.json", "h1", "/d.py", original=original)
    assert tsummary.CONN_SHORT_TITLE + "：" in block and tsummary.SUBMIT_TITLE + "：" not in block, block
    assert tchecked.submission_after(_fixture("wl12_anpdpqh"), "/L.json", "h1", "/d.py", original=original) == ""
    assert tchecked.submission_after(None, "/L.json") == ""
