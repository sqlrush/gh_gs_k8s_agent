"""gaussdb-config 能 record(v1.7.2):--show 点名参数的现值随 --format json 输出,diagnose.py record 记成带编号的实测。

钉住:json 只增 shown 键(没点名时不出,原有键不变);点名参数原样带单位、没有的写明、口令类照样隐去;
等待上限类参数的 0 / -1 不按「不限制」「-1 毫秒」读;转换规则把点名参数、发现、覆盖各记成条目(覆盖逐条是明细);
record 放行 gaussdb-config。不连库,样例是通用假名字。
"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-config" / "scripts"

for _m in ("audit", "baseline", "render", "config"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import baseline as B  # noqa: E402
import config as C  # noqa: E402
import render as R  # noqa: E402
from common import skillrecord  # noqa: E402
from common.evidence import skillrec  # noqa: E402
from common.skillrecord import config as SR  # noqa: E402
from common.skillrecord.base import DETAIL_KEY  # noqa: E402

for _m in ("audit", "baseline", "render", "config"):     # 技能脚本名与别的技能同名:用完让出,免得串到别的单测
    sys.modules.pop(_m, None)


def _setting(name, value, unit="", boot=None, context="sighup", source="configuration file"):
    return {"name": name, "setting": value, "unit": unit, "vartype": "", "boot_val": value if boot is None else boot,
            "reset_val": value, "context": context, "source": source, "min_val": "", "max_val": "", "enumvals": "",
            "category": "Replication / Standby Servers", "short_desc": ""}


ROWS = [
    _setting("hot_standby_feedback", "off", boot="off", source="default"),
    _setting("max_standby_streaming_delay", "3000", "ms", boot="30000"),
    _setting("max_standby_archive_delay", "-1", "ms", boot="3000"),
    _setting("statement_timeout", "0", "ms", context="user", source="default"),
    _setting("ssl_key_file", "server.key", context="postmaster"),
]
ST = B.to_settings(ROWS)


class _Runner:
    def __init__(self):
        self.calls = []

    def run(self, script, values=None):
        self.calls.append(script)
        if script == C.SETTINGS_SCRIPT:
            return ROWS
        if script == C.OVERRIDES_SCRIPT:
            return []
        raise AssertionError(script)


# ---------------------------------------------------------------- 技能侧:取值写法与 json

@pytest.mark.parametrize("name, expect", [
    ("max_standby_streaming_delay", "3.0 秒"),
    ("max_standby_archive_delay", "-1（一直等，不因冲突取消查询）"),
    ("statement_timeout", "0（不限制）"),
])
def test_human_reads_standby_wait_special_values(name, expect):
    assert R.human(ST[name]) == expect


def test_standby_wait_zero_is_not_unlimited_and_other_negative_times_are_marked():
    zero = B.to_settings([_setting("max_standby_streaming_delay", "0", "ms")])["max_standby_streaming_delay"]
    assert R.human(zero) == "0（不等，冲突时立刻取消查询）"
    other = B.to_settings([_setting("log_min_duration_statement", "-1", "ms")])["log_min_duration_statement"]
    assert R.human(other) == R.NEGATIVE_TIME % "-1"


def test_instance_value_does_not_wrap_a_value_that_already_carries_it():
    assert R._instance_value(ST, "max_standby_archive_delay") == "`-1`（一直等，不因冲突取消查询）"
    assert R._instance_value(ST, "statement_timeout") == "`0`（不限制）"
    assert R._instance_value(ST, "max_standby_streaming_delay") == "`3000`（3.0 秒）"


def test_shown_items_keep_raw_values_and_say_what_is_missing_or_hidden():
    got = R.shown_items(ST, ["max_standby_streaming_delay", "no_such_param", "ssl_key_file"])
    assert got[0] == {"name": "max_standby_streaming_delay", "setting": "3000", "unit": "ms", "human": "3.0 秒",
                      "changed_from_default": True, "apply": B.how_to_apply(ST["max_standby_streaming_delay"]),
                      "source": "configuration file"}
    assert got[1] == {"name": "no_such_param", "missing": True}
    assert got[2]["setting"] == "[已隐去]" and "server.key" not in json.dumps(got)


def test_json_only_adds_shown_when_parameters_are_named():
    plain = json.loads(C._json([], (), "", []))
    assert "shown" not in plain and set(plain) >= {"skill", "findings", "db_role_overrides"}
    named = json.loads(C._json([], (), "", [], R.shown_items(ST, ["hot_standby_feedback"])))
    assert {k: v for k, v in named.items() if k != "shown"} == plain
    assert named["shown"][0]["setting"] == "off"


def test_main_json_carries_named_parameters(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setattr(C.access, "for_conn", lambda conn, timeout=None: _Runner())
    monkeypatch.setattr(C.common.config, "resolved_name", lambda conn: "demo")
    monkeypatch.setattr(C.reports, "archive", lambda *a, **k: None)
    monkeypatch.setattr(C.reports, "announce", lambda *a, **k: None)
    assert C.main(["-c", "demo", "--format", "json", "--show",
                   "hot_standby_feedback,max_standby_streaming_delay"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [s["name"] for s in payload["shown"]] == ["hot_standby_feedback", "max_standby_streaming_delay"]
    assert C.main(["-c", "demo", "--show", "max_standby_archive_delay"]) == 0
    assert "| max_standby_archive_delay | -1 | ms | -1（一直等，不因冲突取消查询） |" in capsys.readouterr().out


# ---------------------------------------------------------------- 转换规则

def _payload(**extra):
    base = json.loads(C._json([], (), "", [], R.shown_items(ST, ["hot_standby_feedback", "max_standby_streaming_delay",
                                                                  "no_such_param"])))
    return {**base, **extra}


def test_named_parameters_become_measured_items():
    items = skillrecord.convert(SR.SKILL, _payload())
    shown = [i for i in items if i["category"] == SR.SHOWN_CATEGORY]
    assert [(i["objects"], i["value"]) for i in shown] == [
        (["hot_standby_feedback"], "off"), (["max_standby_streaming_delay"], "3000ms"),
        (["no_such_param"], SR.MISSING_VALUE)]
    assert all(i["kind"] == "measured" and i["metric"] == SR.VALUE_METRIC for i in shown)
    assert "max_standby_streaming_delay 的 现值 = 3000ms（归一后 3.0 秒；改过默认值：是；生效方式：" in shown[1]["summary"]
    assert "改过默认值：否" in shown[0]["summary"] and "归一后" not in shown[0]["summary"]
    none = next(i for i in items if i["category"] == SR.FINDING_CATEGORY)
    assert (none["metric"], none["value"]) == ("发现", "无")
    count = next(i for i in items if i["metric"] == SR.COUNT_METRIC)
    assert count["value"] == 0 and "实例级值" in count["summary"]


def test_findings_and_whitelist_section_use_the_shared_envelope_rules():
    finding = {"dimension": "丢数据风险", "code": "FSYNC_OFF", "severity": 3, "metric": "fsync", "value": "off",
               "threshold": "on", "evidence": "关掉 fsync 掉电会丢数据。处置[需人工执行]：DBA 改回 on"}
    items = skillrecord.convert(SR.SKILL, _payload(findings=[finding]))
    got = next(i for i in items if i["category"] == "丢数据风险")
    assert (got["metric"], got["value"], got["severity"]) == ("fsync", "off", 3)
    assert not any(i["category"] == SR.FINDING_CATEGORY for i in items)          # 有发现时不记「发现 = 无」
    wl = {"items": [{"script": "config.db_role_settings", "kind": "missing"}], "fix": "导入增量"}
    stale = skillrecord.convert(SR.SKILL, _payload(whitelist=wl, db_role_overrides={"unavailable": "未登记"}))
    assert any(i["kind"] == "inferred" and "config.db_role_settings" in i["summary"] for i in stale)
    note = next(i for i in stale if i["metric"] == SR.UNAVAILABLE and i["category"] == SR.OVERRIDE_CATEGORY)
    assert note["confirmed"] is False and "不等于没有覆盖" in note["summary"]


def test_override_rows_are_detail_until_named():
    rows = [{"scope": "库 appdb的所有用户", "db": "appdb", "role": "", "param": "work_mem", "value": "1GB",
             "kind": "memory"}]
    payload = _payload(db_role_overrides={"items": rows, "limit": "会话里 SET 的值查不了"})
    plain = skillrecord.convert(SR.SKILL, payload)
    assert next(i for i in plain if i["metric"] == SR.COUNT_METRIC)["value"] == 1
    assert not any(i["metric"] == "work_mem" for i in plain)
    assert skillrecord.detail_dims(SR.SKILL, payload) == [SR.OVERRIDE_CATEGORY]
    named = skillrecord.convert(SR.SKILL, payload, dims=[SR.OVERRIDE_CATEGORY])
    row = next(i for i in named if i["metric"] == "work_mem")
    assert row["objects"] == ["work_mem", "appdb"] and row["value"] == "1GB" and DETAIL_KEY not in row


def test_wrong_shapes_are_refused():
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert(SR.SKILL, [])
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert(SR.SKILL, {"findings": [], "shown": "x"})
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert(SR.SKILL, {"shown": []})                     # 没有 findings 列表不猜


def test_record_allows_config_with_show():
    cmd = skillrec.parse_command(["gaussdb-config", "--show", "hot_standby_feedback"], skillrecord.supported())
    assert (cmd.skill, cmd.args, cmd.label) == ("gaussdb-config", ("--show", "hot_standby_feedback"), "gaussdb-config")
    assert "gaussdb-config" in skillrec.recordable(skillrecord.supported())
    with pytest.raises(skillrec.RecordUsageError):
        skillrec.parse_command(["gaussdb-config", "--format", "markdown"], skillrecord.supported())


def test_missing_settings_uses_exact_readonly_columns_and_keeps_overrides(tmp_path, monkeypatch, capsys):
    from common.grmp.client import GrmpClient
    from types import SimpleNamespace
    client = GrmpClient(base_url="http://x", token="t", data_ip="10.0.0.1", path_prefix="/p", target_db="biz")
    client._apply_operations([{"id": "1", "cmd_name": "adhoc.settings", "cmd_type": "SQL", "param": []},
                              {"id": "2", "cmd_name": "config.db_role_settings", "cmd_type": "SQL", "param": []}])
    row = dict(name="work_mem", setting="4096", unit="kB", boot_val="4096", reset_val="4096",
               context="user", source="default", short_desc="", category="", sourcefile="do_not_publish")
    calls = []
    client.invoke_id = lambda i, v: calls.append((i, v)) or [row]
    runner = SimpleNamespace(client=client, run=lambda script, values: [])
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setattr(C.access, "for_conn", lambda *a, **k: runner)
    monkeypatch.setattr(C.common.config, "resolved_name", lambda name: "biz")
    monkeypatch.setenv("GSDB_WL_MODE", "run")
    argv = ["-c", "x", "--show", "work_mem", "--format", "json"]
    assert C.main(argv) == 0
    output = capsys.readouterr().out
    assert "4096" in output and "adhoc.settings" in output and "do_not_publish" not in output
    assert calls == [("1", {})]
    monkeypatch.setenv("GSDB_WL_MODE", "off")
    assert C.main(argv) != 0
    blocked = json.loads(capsys.readouterr().out)
    assert "db_role_overrides" in blocked and "shown" not in blocked
    assert len(calls) == 1
