"""首诊输出里的白名单检索提示(1.7.2 rc7,diagnose.py wl_search_hint / with_wl_hint)。

rc6 的提示连同整条命令约 470 字节,且要首诊输出加上它不超过字节上限才给;首诊摘要大多已用满上限,几乎不出现。
现在提示是不带整条命令的一句短话、不计入字节上限,位置在提交块之前(提交块仍是最后一段、逐字不变)。
只在首诊证据不足(STOP_EVIDENCE_INSUFFICIENT)、且候选里没有一条带实测支撑的方向时给:CONTINUE(已有核实候选、
正在派分支)与已有核实候选的首诊都不给,普通诊断题不被引去白名单。
"""
import json
from dataclasses import replace

from common.triage import summary as tsummary
from test_triage_detail_units import Runner, diagnose_cli


LOCK_ROWS = {      # 一条空闲事务持锁阻塞:首诊有已核实候选
    "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100", "pid": 200, "block_pid": 100}],
    "lockwait.pairs": [{
        "holder_pid": 100, "holder_sessionid": "100", "holder_app": "order-api",
        "holder_state": "idle in transaction", "holder_xact_age_s": 180.0,
        "waiter_pid": 200, "waiter_sessionid": "200", "waiter_wait_s": 45.0,
    }],
}


class RowsRunner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, params=None, **_kw):
        return list(self.rows.get(name, []))


def _triage(tmp_path, monkeypatch, capsys, mode, code="STOP_EVIDENCE_INSUFFICIENT", rows=None):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GSDB_WL_MODE", mode)
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    # 首诊 --session 会把句柄写进 os.environ(子进程继承);先 setenv 记下原状,测完连同它一起还原
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-1")
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="demo", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_args, **_kw: (RowsRunner(rows) if rows else Runner(),
                                               cli.ep_store.instance_key_for(conn), None))
    seen = {}
    collect, render = cli.tpack.collect_triage, tsummary.triage_stdout_parts

    def unexplained(*args, **kw):          # 指定首诊的停止码(缺省:证据不足)
        pack = collect(*args, **kw)
        return replace(pack, stop_decision=replace(pack.stop_decision, code=code))

    def full(pack, *args, **kw):           # 摘要用满字节上限
        stdout, submission = render(pack, *args, **kw)
        seen["pack"] = pack
        pad = tsummary.stdout_budget(pack) - len(stdout.encode("utf-8")) - 1
        return "x" * pad + "\n" + stdout, submission
    monkeypatch.setattr(cli.tpack, "collect_triage", unexplained)
    monkeypatch.setattr(cli.tsummary, "triage_stdout_parts", full)
    query = "下午开始一批查询报错被取消了，帮我看看是什么原因"
    assert cli.main(["triage", "--session", handle, "--query", query]) == 0
    out = capsys.readouterr().out
    body, _, clock = out.rpartition("GSDB_TRIAGE_CLOCK ")
    return cli, seen["pack"], body, json.loads(clock)


def test_the_hint_shows_up_before_the_submission_block_outside_the_budget(tmp_path, monkeypatch, capsys):
    cli, pack, body, clock = _triage(tmp_path, monkeypatch, capsys, "full")
    submission = clock["submission"]
    assert body.endswith(submission), "提交块仍是最后一段、逐字不变"
    head = body[:len(body) - len(submission)]
    assert head.endswith(cli.WL_SEARCH_HINT + "\n")
    without = head[:len(head) - len(cli.WL_SEARCH_HINT) - 1] + submission
    budget = tsummary.stdout_budget(pack)
    assert len(without.encode("utf-8")) == budget, "摘要与提交块用满上限、一字不动"
    assert len(body.encode("utf-8")) > budget, "提示不计入上限:摘要用满时照样给"


def test_no_hint_when_whitelist_search_is_off(tmp_path, monkeypatch, capsys):
    cli, _pack, body, _clock = _triage(tmp_path, monkeypatch, capsys, "off")
    assert cli.WL_SEARCH_HINT not in body


def test_no_hint_while_branches_are_pending(tmp_path, monkeypatch, capsys):
    cli, _pack, body, _clock = _triage(tmp_path, monkeypatch, capsys, "full", code="CONTINUE")
    assert cli.WL_SEARCH_HINT not in body


def test_no_hint_when_a_candidate_is_verified(tmp_path, monkeypatch, capsys):
    cli, pack, body, _clock = _triage(tmp_path, monkeypatch, capsys, "full", rows=LOCK_ROWS)
    assert pack.candidate_causes and "已核实证据组" in body, "首诊有带实测支撑的候选"
    assert pack.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT" and cli.WL_SEARCH_HINT not in body
