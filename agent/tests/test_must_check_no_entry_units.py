"""首诊必查的白名单检索没有可执行条目时(v1.7.7 第 14 轮 WLC-01-gold / WLG-06)。

现场:
  · h-v177-quality14-legacy/H-WLC-01-gold__FRDdXrG(序列与表最大键值):检索只有 4 条宽口径超集条目和 1 条技能条目,
    检索结果给了 action(只提交一次 propose)和按 information_schema.sequences 拟好的 propose_template;
  · h-v177-quality14-legacy/H-WLG-06__aPV9pfn(外键前导索引):检索只有技能条目,action 里是外键对照的申请草稿。
三处缺陷让两题都多吃一轮往返:
  1. Runner.run 执行前就把检索类记进 done,diagnose.py 据此关掉插件零 token 的自动目录检索;
  2. 回包只拼 found["next"],丢了 action 与 propose_template:FRDdXrG 写「下面有按它拟的草稿」却没有草稿,
     aPV9pfn 写「先用 gaussdb-health」,模型照做跑了一轮体检;
  3. 首诊摘要里还留着通用的「record -- gaussdb-health」补查,FRDdXrG 第一步就照抄它。

改法(通用机制):检索类只在真执行了条目时记进 done;没有可执行条目时回包优先写 action,action 要申请(或没有 action)
时接上 propose_template,句柄与台账换成本次的;检索给了这类下一步时,首诊摘要不再给通用的 record -- gaussdb-health。

夹具(tests/fixtures/v177/wl_lookup/):FRDdXrG_found.json、aPV9pfn_found.json 是按现场同一组白名单
(注册目录 + site_samples、adhoc_pack)在本机回放中间件上重跑同一 need 的 search --format json,只留 need、candidates
(编号、名称、判定、参数)、next、action、propose_template;next 与现场首诊回包逐字相同,候选编号按现场台账 wl_found 改回。
"""
import json
import pathlib
import subprocess
from dataclasses import replace

from common.triage import must_check
from common.triage import must_check_run as tmc_run
from test_triage_detail_units import Runner, diagnose_cli

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "wl_lookup"
FRD_QUERY = ("orderdb（10.0.0.9，postgres 库）昨晚把凭证数据从老系统迁过来以后，今天新建凭证一直报错，应用自己重试了几次也不行。"
             "下面是早上第一次报的错：\n\n```\nERROR:  duplicate key value violates unique constraint \"t_voucher_pkey\"\n"
             "DETAIL:  Key (voucher_id)=(118001) already exists.\n```\n\n凭证号是用序列 acct.seq_voucher_id 自动取的"
             "（acct.t_voucher 的 voucher_id 默认值就是它）。帮我查一下原因，给出处理办法。用中文回答。")
APV_QUERY = ("orderdb（10.0.0.9，postgres 库）上清理客户主表 acct.t_customer 的作业很慢，2000 个注销客户要删十几分钟。"
             "表不大，删的时候也没看到锁等待。\n帮我查一下为什么删得慢、该怎么改。用中文回答。")
GENERIC_HEALTH = " -- gaussdb-health"


def _found(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


class _Fake:
    def __init__(self, found):
        self.found, self.calls = found, []

    def runner(self):
        def collect(argv, budget_s, cap):
            self.calls.append(tuple(argv))
            return 0
        return tmc_run.Runner(collect=collect, search=lambda need, cap, draft="": self.found,
                              plan_branch=lambda sid, cap: (0, ""), render_left=lambda: 150.0, env={})


def _lookup(query):
    checks = [c for c in must_check.plan(query) if c.lookup]
    assert checks, "现场这题挑出了检索类必查"
    return checks


def test_a_lookup_without_a_runnable_entry_is_not_counted_as_done():
    for name, query in (("FRDdXrG_found.json", FRD_QUERY), ("aPV9pfn_found.json", APV_QUERY)):
        fake = _Fake(_found(name))
        outcome = fake.runner().run(_lookup(query))
        assert fake.calls == [] and outcome.executed == ()
        assert not set(outcome.done) & must_check.LOOKUP_KINDS, (name, outcome.done)
        assert outcome.skipped and outcome.skipped[0].endswith("（%s）" % tmc_run.NO_ENTRY)


def test_no_entry_text_gives_the_search_action_and_its_draft_instead_of_the_bare_next():
    found = _found("FRDdXrG_found.json")
    text = _Fake(found).runner().run(_lookup(FRD_QUERY)).text
    assert found["action"] in text, text
    assert "propose --session" in text and "information_schema.sequences" in text, "action 要申请,接上草稿"
    fk = _found("aPV9pfn_found.json")
    text = _Fake(fk).runner().run(_lookup(APV_QUERY)).text
    assert "has_leading_index" in text and "child_table" in text, text
    assert "先用 gaussdb-health" not in text, "技能条目的 next 不再盖过 action 里的外键草稿"


def test_search_fills_the_session_and_ledger_into_the_draft():
    found = _found("FRDdXrG_found.json")
    done = subprocess.CompletedProcess([], 0, stdout=json.dumps(found, ensure_ascii=False), stderr="")
    got = tmc_run.search("/skills", "h1", "/data/evidence/i/L1.json", "need", 5.0, run=lambda *a, **k: done)
    assert "--session h1 --ledger /data/evidence/i/L1.json --json-stdin" in got["propose_template"]
    assert "<句柄>" not in got["propose_template"] and "<本轮台账>" not in got["propose_template"]
    assert got["candidates"] == found["candidates"]


def _triage(tmp_path, monkeypatch, capsys, query, found):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-1")
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="postgres", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_a, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    collect = cli.tpack.collect_triage
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *a, **kw: (lambda pack: replace(
        pack, stop_decision=replace(pack.stop_decision, code="STOP_EVIDENCE_INSUFFICIENT")))(collect(*a, **kw)))
    searches = []
    real_search = tmc_run.search

    def search(skills_dir, session_, ledger_path, need, timeout, run=None, draft=""):
        searches.append((session_, ledger_path, need))
        assert draft == must_check.plan(query)[0].draft != "", "系统目录类必查都带草稿检索(v1.7.8)"
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(found, ensure_ascii=False), stderr="")
        return real_search(skills_dir, session_, ledger_path, need, timeout, run=lambda *a, **k: done, draft=draft)
    monkeypatch.setattr(cli.tmc_run, "search", search)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(query))
    assert cli.main(["triage", "--session", handle, "--query-stdin"]) == 0
    out = capsys.readouterr().out
    body, _, clock = out.rpartition("GSDB_TRIAGE_CLOCK ")
    return handle, body, json.loads(clock), searches


def test_triage_with_no_runnable_entry_keeps_the_plugin_search_and_drops_the_generic_health(tmp_path, monkeypatch,
                                                                                             capsys):
    handle, body, clock, searches = _triage(tmp_path, monkeypatch, capsys, FRD_QUERY, _found("FRDdXrG_found.json"))
    assert len(searches) == 1 and searches[0][0] == handle
    assert clock.get("catalog_search") is True, "首诊里没执行到条目,插件的自动目录检索照开"
    assert not [ln for ln in body.splitlines() if ln.endswith(GENERIC_HEALTH)], body
    assert "propose --session %s --ledger %s --json-stdin" % (handle, clock["ledger_file"]) in body
    assert tuple(clock.get("first_read") or ()) != ("gaussdb-health",)
