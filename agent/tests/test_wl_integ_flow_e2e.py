"""wl-integrate 与 wl-core 联调(v1.7.1):真技能 whitelist.py + 协议 mock(沿用 test_wl_cli_e2e 的 Mock,SQLite 假库)。

一条完整的线走通:
  · diagnose.py record 的主体(skillrec.cli)真的起 whitelist.py run,补 --ledger 与 --session,读数记进台账(来源 record:…);
  · propose 带 --ledger:申请记进台账的待补证据节;截止兜底文本带上申请区块;回答出口检查按台账认这条申请;
  · 部署自检(selfcheck.py)用真的 doctor 统计出白名单三项。
"""
import json
import os
import pathlib
import subprocess
import sys

import pytest

from common.evidence import load_ledger, save_ledger, skillrec, wl_answer, wl_proposals
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from test_wl_cli_e2e import AGENT, PROPOSAL, Mock, _propose  # noqa: E402


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    m = Mock(tmp_path_factory.mktemp("wlinteg")).start()
    try:
        yield m
    finally:
        m.stop()


@pytest.fixture
def ledger_path(mock, monkeypatch):
    for k, v in mock.env().items():
        monkeypatch.setenv(k, v)
    ledger = EvidenceLedger(ledger_id="20261216-140500-abcdefabcdef", instance_key="wl__orders",
                            env_summary="测试实例", items=(EvidenceItem(id="E1", source="triage.replication",
                                                                       summary="备库回放延迟 35 秒"),))
    return str(save_ledger(ledger))


def test_record_runs_the_real_skill_and_numbers_its_readings(mock, ledger_path):
    state = {"ledger": load_ledger(ledger_path)}
    out, err = [], []

    def update(fn):
        state["ledger"] = fn(state["ledger"])

    rc = skillrec.cli(["--", "gaussdb-whitelist", "run", "--id", "601", "--param", "db_name=orders"],
                      ledger=state["ledger"], ledger_ref=ledger_path, budget_s=120.0, update=update,
                      skills_dir=AGENT / "skills", session=mock.handle, out=out.append, err=err.append)
    assert rc == 0, err
    added = state["ledger"].items[1:]
    assert {it.source for it in added} == {"record:gaussdb-whitelist run"}
    values = {(it.metric, str(it.value)) for it in added}
    assert ("confl_snapshot", "412") in values and ("confl_lock", "3") in values
    assert all("pg_stat_database_conflicts" not in it.summary for it in added), "台账里不写条目正文"
    budget = list((mock.home / "wl-budget").glob("*.json"))
    assert budget and any("abcdefabcdef" in p.name for p in budget), "预算按本轮台账计"


def test_propose_attaches_to_the_ledger_and_reaches_fallback_and_exit_check(mock, ledger_path):
    code, out, _raw, err = _propose(mock, PROPOSAL, "--ledger", ledger_path)
    assert code == 0, err
    pid = out["proposal_id"]
    assert wl_proposals.ids_in(ledger_path) == {pid}
    ledger = load_ledger(ledger_path)
    fallback = render_degraded_inconclusive(ledger, reason="采集时间已到")
    assert "申请编号 %s" % pid in fallback and "pg_roles" in fallback
    answer = "结论：还不能确定是不是账号级上限。\n\n" + out["answer_block"]
    proc = subprocess.run([sys.executable, "-I", str(AGENT / "common" / "evidence" / "wl_answer.py"), "--ledger",
                           ledger_path], input=answer, capture_output=True, text=True, env=mock.env(), timeout=60)
    assert json.loads(proc.stdout)["ok"] is True, proc.stdout + proc.stderr
    other = EvidenceLedger(ledger_id="20261216-150000-ffffffffffff", instance_key="wl__orders", env_summary="x")
    proc = subprocess.run([sys.executable, "-I", str(AGENT / "common" / "evidence" / "wl_answer.py"), "--ledger",
                           str(save_ledger(other))], input=answer, capture_output=True, text=True, env=mock.env(),
                          timeout=60)
    assert json.loads(proc.stdout)["ok"] is False, "别的问题的台账里没有这条申请"


def test_selfcheck_reports_the_whitelist_items_from_the_real_doctor(mock):
    env = dict(mock.env(), GSDB_SKILLS_DIR=str(AGENT / "skills"), GSDB_KB_DIR=str(mock.root / "nokb"))
    proc = subprocess.run([sys.executable, str(AGENT / "skills" / "gaussdb-login" / "scripts" / "selfcheck.py"),
                           "--session", mock.handle], capture_output=True, text=True, env=env, timeout=120)
    rows = {line.split("|")[1].strip(): line for line in proc.stdout.splitlines() if line.startswith("| 白名单")}
    assert {"白名单取数开关", "白名单清单正文", "白名单可执行条目", "白名单不予执行条目"} <= set(rows), proc.stdout
    assert "带 SQL 正文" in rows["白名单清单正文"] and "| ✓ |" in rows["白名单可执行条目"]
    assert "非只读" in rows["白名单不予执行条目"] and "执行计划条目" in rows["白名单不予执行条目"]
