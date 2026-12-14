"""日检第 1 轮的整体体检(common/inspect/health_round.py)与第 1 轮编排里的这一路。

钉住:只有日检跑(告警、变更类不跑);与 record -- gaussdb-health 同一条命令、同一套转换规则;时间不够 / 找不到脚本 /
输出不对都说清原因、不起或不认子进程;条目追加进台账后算「有体检实测」,关键健康数字按固定顺序列出;
巡检台账没有体检实测时 render 拒收 healthy;start 已跑过整体体检时不带参数的 record -- gaussdb-health 不重复跑。
样例数据是通用的假名字,不对应任何回放题。
"""
import json
import time
from types import SimpleNamespace

import pytest

from common import skillrecord
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.inspect import health_round as hr, levels, platform_probe, rounds
from common.inspect.trigger import parse

AT = "2026-03-01 10:00:00"


def _dim(name, headline, headers=(), rows=(), findings=()):
    d = {"dimension": name, "available": True, "headline": headline, "headers": list(headers), "rows": list(rows)}
    if findings:
        d["findings"] = list(findings)
    return d


SLOT_F = {"dimension": "Checkpoint / WAL / Archiving", "code": "WAL_SLOT_INACTIVE", "severity": 2,
          "metric": "复制槽 s_sync", "value": "未活跃，落后 120.0G", "threshold": "应为活跃", "evidence": "依据",
          "sql_id": "", "skill": ""}
PAYLOAD = {
    "conn": "api/10-0-0-1-db", "target": "", "checked_at": AT, "overall": 2,
    "dims": [
        _dim("Storage Usage", "2 个库、1 个表空间，最大 300.0G（仅采集占用量，剩余空间不可知）"),
        _dim("Replication / Standby", "1 个备库；sb_a 共落后 1.0M"),
        _dim("Long & Idle Transactions", "8 个客户端事务，均在阈值内（最长 3s）"),
        _dim("Overview", "命中率 99.1%、连接 420/1000、未在恢复、最老事务 12s",
             ["cache_hit%", "connections", "max_conn"], [["99.10", "420", "1000"]]),
        _dim("Checkpoint / WAL / Archiving", "checkpoint req 占比 1%、归档 on、复制槽 1 个", ["指标", "值"],
             [["archive_mode", "on"]], [SLOT_F]),
    ],
    "findings": [SLOT_F],
}


def _trigger(raw):
    trig = parse(raw, ())
    return trig, levels.classify(trig).code


def _ledger(*items):
    return EvidenceLedger(ledger_id="L-h", instance_key="k-h", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_h", "window": {}, "work": ""})


def _skills(tmp_path):
    entry = tmp_path / "skills" / hr.SKILL / "scripts" / "health.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("# 桩\n", encoding="utf-8")
    return str(tmp_path / "skills")


def _fake_run(seen, stdout=json.dumps(PAYLOAD)):
    def run(argv, **kw):
        seen.update(argv=list(argv), **kw)
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)
    return run


def test_only_daily_inspections_run_the_health_check():
    assert hr.wanted(*_trigger('{"instance": "10.0.0.9"}'))
    assert hr.wanted(*_trigger('{"instance": "10.0.0.9", "source": "调度平台", "ref": "DAILY-20260301"}'))
    assert not hr.wanted(*_trigger('{"instance": "10.0.0.9", "alert": {"name": "CPU 使用率高", "metric": "cpu"}}'))
    assert hr.daily_state({"level": "L0"}) and not hr.daily_state({"level": "L2", "trigger": {"alert": {"n": 1}}})


def test_collect_runs_the_record_command_and_converts_with_the_record_rules(tmp_path):
    seen = {}
    rows = hr.collect(_skills(tmp_path), "hdl01", 120, env={"GSDB_HOME": "/h"}, run=_fake_run(seen))
    assert seen["argv"][1].endswith("gaussdb-health/scripts/health.py")
    assert seen["argv"][-4:] == ["--format", "json", "--session", "hdl01"]
    assert seen["env"] == {"GSDB_HOME": "/h"} and seen["timeout"] == 60          # 最长 60 秒,与 record 一致
    assert list(rows) == skillrecord.convert(hr.SKILL, PAYLOAD)


def test_collect_says_why_it_did_not_run(tmp_path):
    with pytest.raises(hr.HealthRoundError, match="时间不够"):
        hr.collect(_skills(tmp_path), "hdl01", 4, run=_fake_run({}))
    with pytest.raises(hr.HealthRoundError, match="找不到健康检查脚本"):
        hr.collect(str(tmp_path / "nowhere"), "hdl01", 120, run=lambda *a, **k: pytest.fail("不该起子进程"))
    with pytest.raises(hr.HealthRoundError, match="不是 JSON"):
        hr.collect(_skills(tmp_path), "hdl01", 120, run=_fake_run({}, stdout="Traceback: boom"))
    assert hr.skills_dir_of("/x/inspect.py") == ""                                  # 认不出技能目录不报错


def test_applied_rows_count_as_coverage_and_give_key_numbers_in_order():
    triage = EvidenceItem(id="E1", source="sql:triage.x", category="cpu", metric="m", value="1", ts=AT,
                          objects=("实例",), summary="首诊读数")
    ledger, ids = hr.apply(_ledger(triage), skillrecord.convert(hr.SKILL, PAYLOAD))
    assert ids and ids[0] != "E1" and hr.covered(ledger) and not hr.covered(_ledger(triage))
    assert hr.health_ids(ledger) == ids
    lines = hr.key_lines(ledger)
    assert [ln.split("] ", 1)[1].split("：", 1)[0] for ln in lines] == [
        "总览（命中率、连接、最老事务）", "最长事务", "主备延迟", "空间"]
    assert "命中率 99.1%" in lines[0] and lines[0].startswith("[E")
    assert any("发现 WAL_SLOT_INACTIVE" in it.summary for it in ledger.items)
    assert hr.apply(ledger, ()) == (ledger, ())


def test_healthy_without_a_health_check_is_refused_with_the_record_command():
    bare = _ledger()
    refusal = hr.healthy_refusal(bare, '{"status": "healthy"}', "/s/inspect.py", "/l.json", "hdl01")
    assert "不能交 healthy" in refusal and "-- gaussdb-health" in refusal and "--session hdl01" in refusal
    assert hr.healthy_refusal(bare, '```json\n{"status":"healthy"}\n```', "/s/inspect.py", "/l.json", "h")
    assert hr.healthy_refusal(bare, '{"status": "issues_found"}', "/s/inspect.py", "/l.json", "h") == ""
    assert hr.healthy_refusal(bare, "不是 JSON", "/s/inspect.py", "/l.json", "h") == ""      # 交给 render 自己报错
    covered, _ids = hr.apply(bare, skillrecord.convert(hr.SKILL, PAYLOAD))
    assert hr.healthy_refusal(covered, '{"status": "healthy"}', "/s/inspect.py", "/l.json", "h") == ""
    plain = EvidenceLedger(ledger_id="L-d", instance_key="k", env_summary="e")         # 诊断台账不管
    assert hr.healthy_refusal(plain, '{"status": "healthy"}', "/s/inspect.py", "/l.json", "h") == ""


def test_full_rerun_is_recognised_only_without_arguments():
    assert hr.full_rerun(["gaussdb-health"]) and hr.full_rerun(["health"])
    assert not hr.full_rerun(["gaussdb-health", "--include", "repl"]) and not hr.full_rerun(["gaussdb-slowsql"])
    assert "E5–E9 共 5 条" in hr.already_ran(["E5", "E6", "E7", "E8", "E9"]) and hr.already_ran([]) == ""


def _inputs(raw, skills_dir="/s"):
    trig, level = _trigger(raw)
    return rounds.Inputs(trigger=trig, level=level, runner=object(), instance_key="k", env_profile=None,
                         handle="hdl01", skills_dir=skills_dir)


@pytest.fixture
def quiet_round(monkeypatch):
    monkeypatch.setattr(rounds, "_triage", lambda inputs, closed=False: None)
    monkeypatch.setattr(rounds, "_probe", lambda inputs, deadline: platform_probe.ProbeResult())


def test_round_one_runs_the_health_check_for_daily_inspections(quiet_round, monkeypatch):
    calls = []

    def collect(skills_dir, handle, budget_s, env=None):
        calls.append((skills_dir, handle, budget_s))
        return ({"row": 1},)
    monkeypatch.setattr(rounds.health_round, "collect", collect)
    one = rounds.round_one(_inputs('{"instance": "10.0.0.9"}'), 30)
    assert one.health == ({"row": 1},) and calls[0][:2] == ("/s", "hdl01") and 0 < calls[0][2] <= 30
    alert = rounds.round_one(_inputs('{"instance": "10.0.0.9", "alert": {"name": "CPU 使用率高"}}'), 30)
    assert alert.health == () and len(calls) == 1                                     # 告警类不跑
    assert rounds.round_one(_inputs('{"instance": "10.0.0.9"}', skills_dir=""), 30).health == ()


def test_round_one_health_failure_goes_to_the_unchecked_part(quiet_round, monkeypatch):
    def boom(*a, **k):
        raise hr.HealthRoundError("时间不够（剩 3 秒），没有跑")
    monkeypatch.setattr(rounds.health_round, "collect", boom)
    started = time.monotonic()
    one = rounds.round_one(_inputs('{"instance": "10.0.0.9"}'), 30)
    assert one.health == () and time.monotonic() - started < 10
    assert any(f.startswith("健康检查：HealthRoundError（时间不够") for f in one.failures)
    assert "健康检查" in one.failed_names


def test_receipt_keeps_the_key_health_numbers_when_other_parts_are_cut():
    from common.inspect import receipt
    health = ("已跑整体体检：E20–E36 共 17 条", "发现：WAL_SLOT_INACTIVE（E24）",
              "[E26] 总览（命中率、连接、最老事务）：命中率 96.8%、连接 410/1000", "[E28] 最长事务：最长 0s",
              "[E33] 主备延迟：dn_6003 共落后 1.0M", "[E35] 空间：最大 1498.1G")
    head = receipt.Head(instance="10.0.0.9", db="postgres", role="主库", version="v", level="L0", level_reason="只给了实例",
                        limit_s=300, cutoff_s=255, elapsed_s=30, slot_line="对象✔", work="/w", ledger_path="/l.json",
                        handle="h", script_path="/s/inspect.py", findings=tuple("平台发现" * 40 for _ in range(8)),
                        unchecked=tuple("查不了" * 40 for _ in range(8)), health=health)
    text = receipt.head_text(head)
    assert all(line in text for line in health) and "另有 7 条" in text                # 平台发现被截,健康段不截
