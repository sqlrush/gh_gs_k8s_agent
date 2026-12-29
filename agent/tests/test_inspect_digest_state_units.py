"""压缩结论的取材随收尾写进 state.json(common/inspect/digest.py ← closing.finish / fallback.run / flow.start)。

对外那一行由归档服务拼,它只有正文和 state.json,拿不到台账。钉住:
  - 通过证据门的结论收尾后,digest 里有问题的读数和处置;到点兜底照交时同一份取材还在;
  - 没有形成结论的超时兜底:已查实的读数照样给出来;一条都没有时留空(归档服务用固定那句);
  - 起步时把原文点名、两边都没取到读数的指标记进 state;
  - 取材自己出错不影响收尾。"""
from common.inspect import asked, closing, digest, digest_text, fallback, flow, rounds, workdir
import test_inspect_fallback_finished_units as finished_units
import test_inspect_flow_units as flow_units
from test_inspect_flow_units import _conclude, _rt, _work

home, env = finished_units.home, flow_units.env          # 夹具
_finished, _field_work = finished_units._finished, finished_units._work


def _line(state, status="issues", level="P1", **kw):
    return digest_text.compose(state[digest.STATE_KEY], {"status": status, "top_severity": level, "unchecked": [],
                                                         "needs_human": 0, "fallback": False, **kw})


def test_finish_stores_the_reading_and_the_action(home):
    work, _path, _done = _finished(home)
    got = workdir.load_state(work)[digest.STATE_KEY]
    assert "cdc_slot" in got["lead"][0] and any(ch.isdigit() for ch in got["lead"][0]) and got["action"]
    line = _line(workdir.load_state(work))
    assert line.startswith("P1｜") and "cdc_slot" in line and len(line) <= digest_text.LIMIT


def test_fallback_keeps_the_same_material(home):
    work, _path, _done = _finished(home)
    before = workdir.load_state(work)[digest.STATE_KEY]
    fallback.run(work)
    state = workdir.load_state(work)
    assert state[digest.STATE_KEY]["lead"] == before["lead"] and state[digest.STATE_KEY]["action"] == before["action"]
    assert "巡检未完整结束" in _line(state, fallback=True)


def test_timeout_without_a_conclusion_still_names_what_was_measured(home):
    work, _path = _field_work(home)
    fallback.run(work)
    state = workdir.load_state(work)
    assert state["status"]["status"] == "failed"
    line = _line(state, status="failed", level="none", fallback=True)
    assert "已查实" in line and any(ch.isdigit() for ch in line) and line.count("。") == 2


def test_timeout_with_nothing_measured_leaves_it_empty(env):
    flow.start('{"instance": "10.0.0.1"}', _rt(env))
    fallback.run(_work(env))
    state = workdir.load_state(_work(env))
    assert state["status"]["status"] == "failed" and state[digest.STATE_KEY].get("lead", []) == []
    assert _line(state, status="failed", level="none", fallback=True) == ""


def test_fallback_without_a_ledger_does_not_fail(tmp_path):
    work = tmp_path / "ses_emptywork02"
    work.mkdir()
    assert fallback.run(work)[0] == 0
    assert workdir.load_state(work)[digest.STATE_KEY].get("lead", []) == []


def test_start_records_the_named_metrics_without_a_reading(env, monkeypatch):
    first = rounds.round_one
    monkeypatch.setattr(rounds, "round_one", lambda inputs, budget: rounds.dataclasses.replace(
        first(inputs, budget), asked=asked.Checked((), ("CPU", "内存"))))
    flow.start("10.0.0.1 10:05 CPU、内存异常,巡检", _rt(env))
    state = workdir.load_state(_work(env))
    assert state[digest.MISSING_KEY] == ["CPU", "内存"]
    _conclude(env, {"status": "healthy"})
    closing.finish(_work(env))
    assert "没有取到读数" in workdir.load_state(_work(env))[digest.STATE_KEY]["asked"][0]


def test_an_error_while_collecting_does_not_stop_the_finish(home, monkeypatch, capsys):
    monkeypatch.setattr(digest, "build", lambda *a: 1 / 0)
    work, _path, _done = _finished(home)
    assert workdir.load_state(work)[digest.STATE_KEY] == {} and "压缩结论取材失败" in capsys.readouterr().err

