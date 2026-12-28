"""首诊命令里的必查接线(v1.7.7,diagnose.py triage → must_check_run)。

命令按 SKILL.md 的原样写法(diagnose.py triage --session <句柄> --query …)执行;取数用假的 Runner,必查的执行换成
记下调用的假函数(真实执行见 test_must_check_run_units.py 与本机回放)。

回归(现场):停止评估「CONTINUE」在回执里的停止码是空串,原先回执的 first_read 只认字面 "CONTINUE",
锁定了头号语句的首诊一次也没让插件提前跑 plan-branch。"""
import json
from dataclasses import replace

import pytest
from common.triage import must_check_run as tmc_run
from test_triage_detail_units import Runner, diagnose_cli

XID_QUERY = "核心库的跑批都报错退出了：ERROR:  Can't fit xid into page. relation \"pg_attribute\"，帮我查一下原因"
SLOW_QUERY = "每晚跑的作业汇总查询从一刻钟前开始全被超时取消，帮我查一下原因"
LOOKUP_QUERY = "orderdb 上按 trade_no 查 acct.t_trade 很慢，上午做过分区维护，帮我查一下原因"


def _triage(tmp_path, monkeypatch, capsys, query, *, code="STOP_EVIDENCE_INSUFFICIENT", outcome=None,
            first_read=(), fmt="md", env=None):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    monkeypatch.delenv("INSPECT_HOME", raising=False)
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    monkeypatch.setenv("GSDB_RENDER_CALL", "call-1")
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="demo", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_a, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    collect = cli.tpack.collect_triage
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *a, **kw: (lambda pack: replace(
        pack, stop_decision=replace(pack.stop_decision, code=code)))(collect(*a, **kw)))
    monkeypatch.setattr(cli.tsummary, "first_read", lambda _pack: tuple(first_read))
    calls = []

    def fake_run(checks, ledger, ledger_path, handle_):
        calls.append(tuple(checks))
        return outcome or tmc_run.Outcome("")
    monkeypatch.setattr(cli, "_run_must_checks", fake_run)
    argv = ["triage", "--session", handle, "--query", query] + (["--format", fmt] if fmt != "md" else [])
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    body, _, clock = out.rpartition("GSDB_TRIAGE_CLOCK ")
    return cli, body, json.loads(clock), calls


@pytest.mark.parametrize("pad", ["", "p" * 160], ids=["short-path", "long-path"])
def test_xid_question_runs_vacuum_inside_triage_and_the_plugin_does_not_repeat_it(tmp_path, monkeypatch, capsys, pad):
    """这里核对的是摘要点不点名补查命令，不是 2 KB 的裁剪。
    每条 record 命令都带着脚本绝对路径和台账路径，路径一长，摘要就会从末尾裁掉补查行：
    - CI 的检出目录比本地长，「不跑必查时照旧点名」这条曾在 CI 上必然失败；
    - 「已去掉」这条在路径长时会因为被裁掉而白白通过。
    所以把预算放宽到不裁剪，并断言没有出现裁剪标记；长路径用例就是 CI 现场的复现。"""
    from common.triage import summary as tsummary
    monkeypatch.setattr(tsummary, "stdout_budget", lambda _pack: 1 << 16)
    home = tmp_path / pad if pad else tmp_path
    home.mkdir(exist_ok=True)
    done = tmc_run.Outcome(tmc_run.HEAD + "\n$ record -- gaussdb-vacuum\n- [E13] catalog_xmin = 7017966380\n",
                           ("xid",), executed=(("gaussdb-vacuum",),))
    _cli, body, clock, calls = _triage(tmp_path, monkeypatch, capsys, XID_QUERY, outcome=done,
                                       first_read=("gaussdb-vacuum",), env={"GSDB_HOME": str(home)})
    assert [c.argv for c in calls[0]] == [("gaussdb-vacuum",)]
    submission = clock["submission"]
    assert body.endswith(submission) and tmc_run.HEAD in body[:len(body) - len(submission)]
    assert clock["first_read"] == [], "首诊里已跑过的同一项,插件不再提前补跑"
    vacuum = lambda text: [ln for ln in text.splitlines() if "diagnose.py record" in ln and ln.endswith(" -- gaussdb-vacuum")]  # noqa: E731
    assert "…（详见明细）" not in body, "摘要没被裁剪，下面「已去掉」的断言才有意义"
    assert not vacuum(body), "摘要里同样的补查命令已去掉"
    *_rest, before, _clock, _calls = _triage(tmp_path, monkeypatch, capsys, XID_QUERY,
                                             env={"GSDB_MUST_CHECK": "0", "GSDB_HOME": str(home)})
    assert "…（详见明细）" not in before
    assert vacuum(before), "不跑必查时首诊摘要照旧点名 record gaussdb-vacuum"


def test_continue_stop_code_is_the_empty_string_and_still_gets_the_first_read(tmp_path, monkeypatch, capsys):
    _cli, _body, clock, calls = _triage(tmp_path, monkeypatch, capsys, SLOW_QUERY, code="",
                                        first_read=("gaussdb-sqltune", "41521"), env={"GSDB_MUST_CHECK": "0"})
    assert calls == [] and clock["first_read"] == ["gaussdb-sqltune", "41521"]


def test_seed_template_from_the_checks_replaces_the_triage_template(tmp_path, monkeypatch, capsys):
    seed = ("按技能告警挑出的落点：\npython3 /x/gaussdb-diagnose/scripts/diagnose.py render --session h --ledger /l.json "
            "--judgment=- <<'JSON'\n{\"status\":\"potential\"}\nJSON\n")
    done = tmc_run.Outcome(tmc_run.HEAD + "\n- [E13] x = 1\n", ("xid",), seeds=seed, executed=(("gaussdb-vacuum",),))
    _cli, body, clock, _calls = _triage(tmp_path, monkeypatch, capsys, XID_QUERY, outcome=done)
    assert clock["submission"] == seed and body.endswith(seed)


def test_a_lookup_done_inside_triage_turns_off_the_plugin_catalog_search(tmp_path, monkeypatch, capsys):
    done = tmc_run.Outcome(tmc_run.HEAD + "\n白名单检索：执行 #8021。\n", ("global_index",),
                           executed=(("gaussdb-whitelist", "run", "--id", "8021"),))
    _cli, _body, clock, calls = _triage(tmp_path, monkeypatch, capsys, LOOKUP_QUERY, outcome=done)
    assert calls and calls[0][0].kind == "global_index"
    assert "catalog_search" not in clock


def test_catalog_search_stays_when_the_checks_were_turned_off(tmp_path, monkeypatch, capsys):
    _cli, _body, clock, calls = _triage(tmp_path, monkeypatch, capsys, LOOKUP_QUERY, env={"GSDB_MUST_CHECK": "0"})
    assert calls == [] and clock.get("catalog_search") is True


def test_explained_triage_and_json_output_do_not_run_checks(tmp_path, monkeypatch, capsys):
    *_rest, calls = _triage(tmp_path, monkeypatch, capsys, XID_QUERY, code="STOP_EXPLAINED")
    assert calls == []
    *_rest, calls = _triage(tmp_path, monkeypatch, capsys, XID_QUERY, fmt="json")
    assert calls == []


def test_lookups_are_dropped_when_the_whitelist_run_is_off(tmp_path, monkeypatch, capsys):
    *_rest, calls = _triage(tmp_path, monkeypatch, capsys, LOOKUP_QUERY, env={"GSDB_WL_MODE": "off"})
    assert calls == []
