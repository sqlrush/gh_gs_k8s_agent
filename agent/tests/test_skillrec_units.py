"""diagnose.py record 的主体(common/evidence/skillrec.py,1.6.1「台账放手」)。

机制:技能测到的数(连接数、活跃会话、内存峰值……)原来进不了台账,证据门要求潜在根因引用台账实测,模型只能交兜底句。
record 让模型只交命令:白名单只读技能由 record 自己以子进程执行(补 --format json / --session),输出的 JSON 经
common.skillrecord 转成条目追加进台账、分配编号;告警及以上并点名对象的条目直接给出可提交的潜在根因判断。
这里核对:白名单与参数放行、子进程失败不改台账、编号接续、来源前缀、单次上限、落点、证据门放行。全部不连库。
"""
import json
import pathlib
import subprocess

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission

SUPPORTED = ["gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql"]


QUESTION = "好几个应用报拿不到连接，连接数到上限了"


def _ledger(query=QUESTION, window=None):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text=query,
                          eval_window=window or {"begin": "now", "end": "now", "mode": "now"},
                          items=(EvidenceItem(id="E1", source="triage.changes", summary="近 24 小时没有变更"),))


def _rows():
    overview = {"source": "gaussdb-health", "category": "conn", "metric": "连接数", "value": "1006/1000",
                "objects": ["实例"], "summary": "实例 连接数 1006/1000（此刻）", "severity": 0}
    finding = {"source": "gaussdb-health", "category": "conn", "metric": "应用连接数", "value": "930",
               "objects": ["app-a"], "summary": "应用 app-a 占用连接 930 条（此刻）", "severity": 2}
    return [overview, finding]


def _convert(rows):
    def fn(skill, payload, **kw):
        fn.calls.append((skill, kw))
        return rows
    fn.calls = []
    return fn


# ---------------------------------------------------------------- 命令放行

def test_only_whitelisted_read_only_commands_are_accepted():
    cmd = skillrec.parse_command(["gaussdb-memanalyze", "history", "--around", "60m-ago"], SUPPORTED)
    assert cmd.skill == "gaussdb-memanalyze" and cmd.label == "gaussdb-memanalyze history"
    assert skillrec.parse_command(["gaussdb-health", "--include", "conn"], SUPPORTED).label == "gaussdb-health"
    for bad, why in [(["gaussdb-sqltune", "x"], "暂不支持 record"), (["gaussdb-memanalyze", "watch"], "只放行子命令"),
                     (["gaussdb-health", "-c", "other"], "自己补"), (["gaussdb-health", "--format=markdown"], "自己补"),
                     (["gaussdb-topsql", "--live-sample", "60s"], "不放行"), ([], "要跟"),
                     (["gaussdb-wdr", "collect"], "暂不支持 record")]:        # 白名单里有、但还没有转换规则
        with pytest.raises(skillrec.RecordUsageError, match=why):
            skillrec.parse_command(bad, SUPPORTED)


def test_argv_is_a_list_with_json_and_session_appended(tmp_path):
    cmd = skillrec.parse_command(["gaussdb-health", "--from", "85m-ago; rm -rf /"], SUPPORTED)
    argv = skillrec.build_argv(cmd, tmp_path, "s1")
    assert argv[1] == str(tmp_path / "gaussdb-health" / "scripts" / "health.py")
    assert argv[2:] == ["--from", "85m-ago; rm -rf /", "--format", "json", "--session", "s1"]   # 不经 shell,原样一个参数


def test_timeout_leaves_room_to_write_and_refuses_when_too_late():
    assert skillrec.timeout_for(300) == 60.0 and skillrec.timeout_for(40) == 30.0 and skillrec.timeout_for(14) == 0.0


# ---------------------------------------------------------------- 执行技能

class _Proc:
    def __init__(self, stdout, rc=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, rc, stderr


def test_skill_output_must_be_json():
    assert skillrec.run_skill(["x"], 10, lambda *a, **k: _Proc('{"findings": []}')) == {"findings": []}
    with pytest.raises(skillrec.RecordRunError, match="不是 JSON"):
        skillrec.run_skill(["x"], 10, lambda *a, **k: _Proc("连接失败", 2, "error: 连不上"))

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("x", 10)
    with pytest.raises(skillrec.RecordRunError, match="超过"):
        skillrec.run_skill(["x"], 10, slow)


# ---------------------------------------------------------------- 入账

def test_record_appends_with_continuing_ids_and_a_record_source():
    led = _ledger()
    cmd = skillrec.parse_command(["gaussdb-health", "--include", "conn"], SUPPORTED)
    conv = _convert(_rows())
    rec = skillrec.record(led, cmd, {"any": 1}, conv)
    assert led.items == _ledger().items                                          # 不改原台账
    assert [it.id for it in rec.added] == ["E2", "E3"] and len(rec.ledger.items) == 3
    assert all(it.source == "record:gaussdb-health" and it.kind == "measured" and it.confirmed for it in rec.added)
    assert rec.added[0].summary.startswith("应用 app-a")                          # 发现排在前面
    assert [it.objects for it in rec.seeds] == [("app-a",)]
    assert conv.calls == [("gaussdb-health", {})]
    skillrec.record(led, cmd, {}, conv, dims=["conn"])
    assert conv.calls[-1] == ("gaussdb-health", {"dims": ["conn"]})


def test_record_caps_items_per_call_and_says_how_many_were_dropped():
    rows = [dict(_rows()[0], summary="行 %d " % i + "很长" * 200) for i in range(skillrec.MAX_ITEMS + 5)]
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    rec = skillrec.record(_ledger(), cmd, {}, _convert(rows))
    assert len(rec.added) == skillrec.MAX_ITEMS and rec.dropped == 5
    lines = skillrec.summary_lines(rec, cmd)
    assert any("另有 5 条" in line for line in lines)
    assert sum(line.startswith("- [E") for line in lines) == skillrec.MAX_ECHO                 # 回显只列前几条
    assert any("其余 %d 条" % (skillrec.MAX_ITEMS - skillrec.MAX_ECHO) in line for line in lines)
    assert max(len(line) for line in lines if line.startswith("- [E")) < skillrec.ECHO_CHARS + 12
    lines = skillrec.summary_lines(rec, cmd, ["Connections", "Slow SQL"])
    assert "--dims" in lines[-1] and "Connections、Slow SQL" in lines[-1]


def test_conversion_failure_leaves_the_ledger_alone():
    def bad(skill, payload, **kw):
        raise skillrecord.RecordError("形状不对")
    with pytest.raises(skillrec.RecordRunError, match="形状不对"):
        skillrec.record(_ledger(), skillrec.parse_command(["gaussdb-health"], SUPPORTED), {}, bad)


def test_potential_template_from_seeds_passes_the_evidence_gate():
    cmd = skillrec.parse_command(["gaussdb-health", "--include", "conn"], SUPPORTED)
    rec = skillrec.record(_ledger(), cmd, {}, _convert(_rows()))
    tpl = skillrec.potential_template(rec.seeds)
    root, = tpl["root_causes"]
    assert root["primary_object"] == "app-a" and root["evidence_ids"] == ["E2"] and "930" in root["title"]
    sub = prepare_submission(rec.ledger, tpl)
    assert sub.result.ok, sub.result.violations


# ---------------------------------------------------------------- 命令行主体

def _cli(monkeypatch, argv, *, budget=120.0, stdout='{"ok": 1}', rows=None):
    monkeypatch.setattr(skillrecord, "supported", lambda: SUPPORTED)
    monkeypatch.setattr(skillrecord, "convert", _convert(_rows() if rows is None else rows))
    monkeypatch.setattr(skillrecord, "detail_dims", lambda skill, payload: ["Connections"], raising=False)
    state = {"ledger": _ledger()}
    out, err, ran = [], [], []

    def update(fn):
        state["ledger"] = fn(state["ledger"])

    def run(argv, **kw):
        ran.append(argv)
        return _Proc(stdout)
    rc = skillrec.cli(argv, ledger=state["ledger"], ledger_ref="/tmp/l.json", budget_s=budget, update=update,
                      skills_dir=pathlib.Path("/skills"), session="s1", run=run, out=out.append, err=err.append)
    return rc, "\n".join(out), "\n".join(err), state["ledger"], ran


def test_cli_records_and_offers_a_potential_submission(monkeypatch):
    rc, out, err, led, ran = _cli(monkeypatch, ["--", "gaussdb-health", "--include", "conn"])
    assert rc == 0 and not err and len(led.items) == 3
    assert "已记入台账 2 条（E2–E3）" in out and "- [E2] 应用 app-a" in out
    assert "render --session s1 --ledger /tmp/l.json --judgment=-" in out
    payload = json.loads(next(line for line in out.splitlines() if line.startswith("{")))
    assert payload["status"] == "potential" and payload["root_causes"][0]["evidence_ids"] == ["E2"]
    assert ran[0][-4:] == ["--format", "json", "--session", "s1"]
    assert "加 --dims <维度> 再执行一次（可选：Connections）" in out


def test_cli_exit_codes_leave_the_ledger_unchanged(monkeypatch):
    rc, _, err, led, ran = _cli(monkeypatch, ["--", "gaussdb-sqltune"])
    assert rc == 2 and "error:" in err and len(led.items) == 1 and not ran
    rc, out, _, led, ran = _cli(monkeypatch, ["--", "gaussdb-health"], budget=12)
    assert rc == 4 and "截止线" in out and len(led.items) == 1 and not ran
    rc, _, err, led, _ = _cli(monkeypatch, ["--", "gaussdb-health"], stdout="Traceback ...")
    assert rc == 3 and "不是 JSON" in err and len(led.items) == 1


def test_cli_without_seeds_prints_no_submission(monkeypatch):
    rc, out, _, _, _ = _cli(monkeypatch, ["--", "gaussdb-health"], rows=[_rows()[0]])
    assert rc == 0 and "已记入台账 1 条" in out and "--judgment=-" not in out


def test_dims_is_refused_up_front_when_the_converter_has_no_dims(monkeypatch):
    def plain(skill, payload):
        return _rows()
    monkeypatch.setattr(skillrecord, "supported", lambda: SUPPORTED)
    monkeypatch.setattr(skillrecord, "convert", plain)
    ran, err = [], []
    rc = skillrec.cli(["--", "gaussdb-health"], ledger=_ledger(), ledger_ref="/tmp/l.json", budget_s=120,
                      update=lambda fn: fn(_ledger()), skills_dir=pathlib.Path("/skills"), dims=["conn"],
                      run=lambda *a, **k: ran.append(a) or _Proc("{}"), out=lambda s: None, err=err.append)
    assert rc == 2 and "--dims" in err[0] and not ran
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    assert len(skillrec.record(_ledger(), cmd, {}, plain).added) == 2          # 不带 dims 照常记


def test_instance_level_warnings_are_never_seeds():
    """对象只是「实例」的告警是现象,不是能点名的根因对象:不作落点,也不给 potential 提交块;具体对象照旧。"""
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    instance_warn = dict(_rows()[0], severity=2, summary="实例 连接使用率 101%")
    rec = skillrec.record(_ledger(), cmd, {}, _convert([instance_warn, _rows()[1]]))
    assert [it.objects for it in rec.seeds] == [("app-a",)]
    only_instance = skillrec.record(_ledger(), cmd, {}, _convert([instance_warn]))
    assert only_instance.seeds == () and len(only_instance.added) == 1          # 照样记进台账,只是不作落点


@pytest.mark.parametrize("obj", ["pid=140301122334455", "SQL 5100000001", "app-a"])
def test_named_sessions_statements_and_apps_are_still_seeds(obj):
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    rec = skillrec.record(_ledger(), cmd, {}, _convert([_warn("Connections", "占用连接数", obj)]))
    assert [it.objects[0] for it in rec.seeds] == [obj]
    assert prepare_submission(rec.ledger, skillrec.potential_template(rec.seeds)).result.ok


def _warn(category, metric, obj, ts=""):
    return {"source": "gaussdb-health", "category": category, "metric": metric, "value": "x", "objects": [obj],
            "summary": "%s %s" % (category, metric), "severity": 2, "ts": ts}


def test_seeds_must_speak_to_the_question():
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    rows = [_warn("Storage Usage", "表空间 ts1", "ts1"), _warn("Overview", "连接使用率", "app-a")]
    rec = skillrec.record(_ledger(), cmd, {}, _convert(rows))
    assert [it.objects for it in rec.seeds] == [("app-a",)]                      # 容量读数对不上「连接」
    slow = skillrec.record(_ledger("交易越来越慢"), cmd, {}, _convert(rows + [_warn("DB Time", "等待耗时占比", "SQL 42")]))
    assert [it.metric for it in slow.seeds] == ["等待耗时占比"]
    mem = skillrec.parse_command(["gaussdb-memanalyze", "history"], SUPPORTED)
    burst = dict(_warn("时段内建立的连接", "集中建立的连接", "app-a"), source="gaussdb-memanalyze")
    assert skillrec.record(_ledger("那会儿报内存不足"), mem, {}, _convert([burst])).seeds          # 专题技能对题


def test_in_a_window_ledger_seeds_must_fall_inside_the_window():
    window = {"begin": "2031-04-02 09:10:00", "end": "2031-04-02 09:30:00", "mode": "window"}
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    rows = [_warn("Connections", "活跃会话数", "app-now"),                       # 当前值,没有时刻
            _warn("Connections", "活跃会话数", "app-late", "2031-04-02 10:00:00"),
            _warn("Connections", "活跃会话数", "app-in", "2031-04-02 09:20:00")]
    rec = skillrec.record(_ledger(window=window), cmd, {}, _convert(rows))
    assert [it.objects for it in rec.seeds] == [("app-in",)]


def test_inflight_inspect_query_may_return_after_evidence_cutoff():
    # 第 250 秒发起的白名单请求可以在第 256 秒返回。第 255 秒起绝不新发。
    assert skillrec.timeout_for(5, inspect_limit=300) == 15
    assert skillrec.timeout_for(0, inspect_limit=300) == 0
    assert skillrec.timeout_for(-1, inspect_limit=300) == 0
    assert 0 < skillrec.timeout_for(1, inspect_limit=60) < 10
    assert skillrec.timeout_for(5) == 0
