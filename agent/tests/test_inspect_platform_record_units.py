"""按需取平台数据(record -- platform):只放行只读适配函数白名单、记成 api:<登记名> 事实、缺省时间窗、
同一项不重复调、次数上限、没查成按登记名进「查不了的部分」、入口脚本转到本进程而不转诊断脚本。"""
import importlib.util
import pathlib

import pytest

from common.evidence.ledger import EvidenceLedger, load_ledger, save_ledger
from common.inspect import connect, platform_record as pr, workdir
from common.mgmt.result import MgmtResult

WINDOW = {"begin": "2026-12-12 09:32:00", "end": "2026-12-12 09:50:00"}
BACKUP = {"backup_id": "b1", "type": "auto", "status": "BUILDING", "begin_time": "2026-12-12 09:30:12",
          "end_time": None, "duration_s": None, "size_mb": None, "backup_method": "physical", "detail_message": None}
OP = {"occur_time": "2026-12-10 16:12:40", "user_name": "ops_admin", "trace_name": "修改自动备份策略",
      "trace_rating": "normal", "resource_type": "instance", "resource_id": "i1", "resource_name": "gauss-1",
      "message": None}
AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"


def test_parse_whitelist_and_options():
    req = pr.parse(["metric_series", "--from", "2026-12-12 09:00", "--to=2026-12-12 10:00:00",
                    "--metrics", "sys001_cpu_usage, sys069_iops", "--node", "primary"])
    assert (req.func, req.start, req.end) == ("metric_series", "2026-12-12 09:00:00", "2026-12-12 10:00:00")
    assert dict(req.kwargs) == {"metrics": ("sys001_cpu_usage", "sys069_iops"), "node": "primary"}
    with pytest.raises(pr.RequestError, match="白名单"):
        pr.parse(["hosts_delete"])
    with pytest.raises(pr.RequestError, match="不认识的选项"):
        pr.parse(["backups", "--hours", "3"])
    with pytest.raises(pr.RequestError, match="数据库时钟"):
        pr.parse(["backups", "--from", "3h-ago"])
    with pytest.raises(pr.RequestError, match="1–200"):
        pr.parse(["top_sql", "--limit", "999"])
    with pytest.raises(pr.RequestError, match="缺少取值"):
        pr.parse(["tasks", "--from"])


def test_only_record_platform_is_taken_over():
    assert pr.wanted(["--ledger", "x", "--", "platform", "backups"])
    assert not pr.wanted(["--ledger", "x", "--", "gaussdb-health"]) and not pr.wanted(["--ledger", "x"])


class _Session:
    def now(self):
        return WINDOW["end"]


@pytest.fixture
def setup(tmp_path, monkeypatch):
    from common import mgmt
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    work = workdir.ensure(tmp_path / "work" / "ses_platrec0001")
    workdir.save_state(work, {"phase": "started", "unchecked": [], "probed": ["instance_info"], "supplements": []})
    ledger = EvidenceLedger(ledger_id="L-plat", instance_key="k1", env_summary="e",
                            inspect={"work": str(work), "window": WINDOW})
    path = str(save_ledger(ledger))
    calls = []

    def fake(name, result):
        def call(s, start=None, end=None, **kw):
            calls.append((name, start, end, kw))
            return result
        return call
    monkeypatch.setattr(mgmt, "backups", fake("backups", MgmtResult(
        api="api.gaussdb.backup.list", status="ok", rows=(BACKUP,), source="GaussDB 管理面 查询备份列表",
        fetched_at=WINDOW["end"])))
    monkeypatch.setattr(mgmt, "operations", fake("operations", MgmtResult(
        api="api.tpops.audit.operations", status="ok", rows=(OP,), source="TPOPS 查询操作日志",
        fetched_at=WINDOW["end"])))
    monkeypatch.setattr(mgmt, "metric_series", fake("metric_series", MgmtResult(
        api="api.tpops.monitor.metrics", status="not_enabled", note="本环境未开通", source="TPOPS 查询监控指标")))
    monkeypatch.setattr(connect, "open_session", lambda handle: object())
    monkeypatch.setattr(connect, "mgmt_session", lambda opened: _Session())
    return work, path, calls


def test_platform_data_goes_into_the_ledger_as_api_fact(setup):
    work, path, calls = setup
    code, text = pr.run(path, "hdl01", ["backups"], work)
    assert code == 0 and "已记进台账" in text and "[E1]" in text and "仍在跑 1 次" in text
    assert calls[0][1:3] == ("2026-12-09 09:50:00", WINDOW["end"])          # 变化槽:时间窗终点往回 72 小时
    item = load_ledger(path).items[0]
    assert item.source == "api:api.gaussdb.backup.list" and item.metric == "change" and item.category == "inspect"
    state = workdir.load_state(work)
    assert state["probed"] == ["instance_info", "backups"] and state["platform_calls"][0]["ids"] == ["E1"]


def test_same_request_is_not_called_twice_and_given_window_is_kept(setup):
    work, path, calls = setup
    args = ["operations", "--from", "2026-12-10 00:00:00", "--to", "2026-12-12 09:50:00"]
    pr.run(path, "hdl01", args, work)
    code, text = pr.run(path, "hdl01", args, work)
    assert code == 0 and "已经取过（E1）" in text and len(calls) == 1
    assert calls[0][1:3] == ("2026-12-10 00:00:00", "2026-12-12 09:50:00")


def test_not_enabled_goes_into_unchecked_by_registered_name(setup):
    work, path, calls = setup
    code, text = pr.run(path, "hdl01", ["metric_series", "--metrics", "sys001_cpu_usage"], work)
    assert code == 0 and "没取到" in text and "api.tpops.monitor.metrics" in text and "不要换个时间窗重试" in text
    assert calls[0][3] == {"metrics": ("sys001_cpu_usage",)} and calls[0][1:3] == (WINDOW["begin"], WINDOW["end"])
    assert workdir.load_state(work)["unchecked"] == ["api.tpops.monitor.metrics"]
    assert load_ledger(path).items == ()


def test_what_round_one_already_fetched_is_not_fetched_again(setup):
    from common.evidence.ledger import EvidenceItem, append_items
    work, path, calls = setup
    fact = EvidenceItem(id="", source="api:api.tpops.audit.operations", summary="操作 3 条", category="inspect",
                        metric="change", value={"api": "api.tpops.audit.operations", "probe": "operations"})
    save_ledger(append_items(load_ledger(path), [fact]))
    workdir.updated_state(work, probed=["instance_info", "operations"])
    code, text = pr.run(path, "hdl01", ["operations"], work)
    assert code == 0 and "已经按缺省时间窗取过（E1）" in text and calls == []
    pr.run(path, "hdl01", ["operations", "--from", "2026-12-01 00:00:00"], work)        # 换时间窗照调
    assert len(calls) == 1


def test_call_budget_per_inspection(setup):
    work, path, calls = setup
    for i in range(pr.MAX_CALLS):
        pr.run(path, "hdl01", ["backups", "--from", "2026-12-12 0%d:00:00" % i], work)
    code, text = pr.run(path, "hdl01", ["backups", "--from", "2026-12-11 00:00:00"], work)
    assert code == 0 and "上限" in text and len(calls) == pr.MAX_CALLS


def test_bad_command_is_an_error(setup):
    work, path, _calls = setup
    code, text = pr.run(path, "hdl01", ["drop_instance"], work)
    assert code == 2 and "白名单" in text


def test_entry_script_runs_platform_in_process(setup, monkeypatch):
    work, path, calls = setup
    spec = importlib.util.spec_from_file_location("gsdb_inspect_cli_plat", SCRIPT)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(cli, "_forward", lambda *a: pytest.fail("platform 不该转给诊断脚本"))
    code = cli.cmd_forward("record", ["--ledger", path, "--session", "hdl01", "--why", "备份是不是在跑",
                                      "--", "platform", "backups"])
    state = workdir.load_state(work)
    assert code == 0 and len(calls) == 1
    assert state["supplements"][0]["skill"] == "platform backups" and state["supplements"][0]["evidence_ids"] == ["E1"]
