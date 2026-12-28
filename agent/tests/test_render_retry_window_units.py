"""v1.7.2 rc9:离本轮收尾剩的时间不够再修正一次时,render 不再退回、当场收口。

模型接口慢的时候,退回后改好的判断会赶在截止之后才到,插件按截止时的备选包收口为「还不能确定根因」,
已取到的读数和处置全丢。现在 render 按台账截止线与插件传来的本轮收尾时刻(GSDB_RENDER_UNTIL_MS)算剩余,
不到 30 秒(截止线短的按五分之一)时直接收口:已确证凑不齐四条件、但各有实测支撑的按潜在根因,其余照旧。

v1.7.3 rc8:有插件收尾时刻时剩余时间以它为准,是否已过截止取台账与插件晚的那个 —— 单实例(插件不晚于台账)结果不变,
一题多实例插件按复合档顺延时,过了单题截止线仍照常退回;--deadline 只收紧;没有这个环境变量时照旧按台账。
"""
import importlib.util
import io
import json
import pathlib
import time

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, load_latest, save_ledger

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
_ANALYSIS = "交易昨天 9 点后变慢，帮我看看原因"
_SEARCH = "当前是主库还是备库"
# 已确证、但确证四条件只给了存在性:证据门退回;收口时能按潜在根因过
_CONFIRMED = {"status": "confirmed", "root_causes": [
    {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "app_view": "写入排队",
     "db_mechanism": "根会话持锁阻塞更新", "evidence_ids": ["E1"], "confirm_check": {"exists_ids": ["E1"]}}]}


def _ledger(query, started_at):
    return EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                          started_at=started_at, query_text=query, items=(
        EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
        EvidenceItem("E3", "confirm.xact_rollback_risk", "根会话采样 pid=139871，持有 2 个锁",
                     objects=("pid=139871",), category="risk"),
    ))


@pytest.fixture()
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_UNTIL_MS", raising=False)
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    spec = importlib.util.spec_from_file_location("diagnose_retry_window", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _render(mod, monkeypatch, ledger):
    path = save_ledger(ledger)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_CONFIRMED)))
    return mod.main(["render", "--ledger", str(path), "--judgment", "-"])


def test_plenty_of_time_left_still_returns_for_a_fix(diagnose, monkeypatch, capsys):
    code = _render(diagnose, monkeypatch, _ledger(_ANALYSIS, time.time() - 10))
    err = capsys.readouterr().err
    assert code == 2 and "第 1 次退回" in err and "剩下的时间不够" not in err


def test_ledger_deadline_too_close_closes_out_as_potential_at_once(diagnose, monkeypatch, capsys):
    ledger = _ledger(_ANALYSIS, time.time() - 125)          # 分析类 150 秒,只剩约 25 秒
    assert _render(diagnose, monkeypatch, ledger) == 0
    out = capsys.readouterr()
    assert "潜在根因（共 1 个，尚未确证）" in out.out
    assert diagnose.POTENTIAL_CLOSE_NOTE in out.err and "退回" not in out.err      # 第一次提交就收口:按剩余时间
    saved = load_latest(ledger.instance_key)
    assert saved.status == "potential" and not saved.degraded


def test_turn_closing_time_from_the_plugin_counts_when_it_is_earlier(diagnose, monkeypatch, capsys):
    """台账才开始 10 秒,但插件按提问时刻算的本轮收尾只剩 20 秒:按早的那个算,当场收口。"""
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((time.time() + 20) * 1000)))
    assert _render(diagnose, monkeypatch, _ledger(_ANALYSIS, time.time() - 10)) == 0
    out = capsys.readouterr()
    assert "潜在根因（共 1 个，尚未确证）" in out.out and diagnose.POTENTIAL_CLOSE_NOTE in out.err and "退回" not in out.err


@pytest.mark.parametrize("raw", ["", "abc", "-5", "1.5e12"])
def test_unusable_plugin_closing_time_is_ignored(diagnose, monkeypatch, capsys, raw):
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", raw)
    assert _render(diagnose, monkeypatch, _ledger(_ANALYSIS, time.time() - 10)) == 2
    assert "第 1 次退回" in capsys.readouterr().err


def test_short_deadline_questions_keep_a_proportional_window(diagnose, monkeypatch, capsys):
    """搜索类截止线 45 秒:窗口按五分之一(9 秒)算,剩 25 秒照常退回一次。"""
    ledger = _ledger(_SEARCH, time.time() - 20)
    assert diagnose._retry_window_s(ledger, float("inf")) == pytest.approx(9.0)
    assert _render(diagnose, monkeypatch, ledger) == 2
    assert "第 1 次退回" in capsys.readouterr().err


def test_seconds_left_follows_the_plugin_closing_time(diagnose, monkeypatch):
    t0 = 1_000_000.0
    ledger = _ledger(_ANALYSIS, t0)                                     # 单题 150 秒
    assert diagnose._seconds_left(ledger, float("inf"), now=t0 + 100) == pytest.approx(50.0), "没有环境变量:按台账"
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((t0 + 130) * 1000)))
    assert diagnose._seconds_left(ledger, float("inf"), now=t0 + 100) == pytest.approx(30.0), "单实例:与原先取早相同"
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((t0 + 260) * 1000)))
    assert diagnose._seconds_left(ledger, float("inf"), now=t0 + 100) == pytest.approx(160.0), "多实例顺延:按插件"
    assert diagnose._seconds_left(ledger, 120.0, now=t0 + 100) == pytest.approx(20.0), "--deadline 只收紧"


def test_past_deadline_is_never_earlier_than_the_ledger_and_follows_an_extension(diagnose, monkeypatch):
    t0 = 1_000_000.0
    ledger = _ledger(_ANALYSIS, t0)
    assert not diagnose._past_deadline(ledger, float("inf"), now=t0 + 149)
    assert diagnose._past_deadline(ledger, float("inf"), now=t0 + 150), "没有环境变量:按台账"
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((t0 + 130) * 1000)))
    assert not diagnose._past_deadline(ledger, float("inf"), now=t0 + 140), "单实例:插件更早也不提前收口"
    assert diagnose._past_deadline(ledger, float("inf"), now=t0 + 150)
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((t0 + 260) * 1000)))
    assert not diagnose._past_deadline(ledger, float("inf"), now=t0 + 200), "多实例顺延:过了台账 150 秒仍可交"
    assert diagnose._past_deadline(ledger, float("inf"), now=t0 + 260)
    assert diagnose._past_deadline(ledger, 120.0, now=t0 + 120), "--deadline 只收紧,顺延也不越过它"


def test_a_multi_instance_extension_still_returns_for_a_fix(diagnose, monkeypatch, capsys):
    """各份台账按单题算已过 150 秒,插件按复合档顺延还剩约 100 秒:照常退回一次,不当场收口。"""
    monkeypatch.setenv("GSDB_RENDER_UNTIL_MS", str(int((time.time() + 100) * 1000)))
    assert _render(diagnose, monkeypatch, _ledger(_ANALYSIS, time.time() - 160)) == 2
    err = capsys.readouterr().err
    assert "第 1 次退回" in err and "采集时间已到" not in err


def test_without_the_plugin_time_a_late_ledger_closes_out_as_before(diagnose, monkeypatch, capsys):
    assert _render(diagnose, monkeypatch, _ledger(_ANALYSIS, time.time() - 160)) == 0
    err = capsys.readouterr().err
    assert diagnose.POTENTIAL_CLOSE_NOTE in err and "第 1 次退回" not in err      # 过了截止线:当场收口
