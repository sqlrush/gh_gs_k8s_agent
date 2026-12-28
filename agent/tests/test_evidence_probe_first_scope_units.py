"""能查先查的匹配范围(v1.7.7 第 15 轮,common/evidence/probe_first.py):只给真能补上这个缺口的只读入口,同一缺口只列一次。

现场(第 14 轮):
  · H-WL-03 DKYXdYm:缺口是「order-svc … 的应用侧代码位置与事务边界日志」,检索「事务中空闲会话按应用与语句归并 …」
    命中的条目都挂着同一句「要什么」,缺口与它只共有「事务 / 应用」这类译出来的泛词根,render 就拦下来让补查
    gaussdb-vacuum、gaussdb-lockwait,同一缺口列了两行;夹具 fixtures/v177/r15_wl/wl03_dkyxdym.json;
  · H-WL-10 usFT54G:缺口写明「已提交白名单申请 P-20261225-78836a」,仍被拦下,同一缺口列了 gaussdb-vacuum、#57、
    gaussdb-config 三行;夹具 fixtures/v177/r15_wl/wl10_usft54g.json。
现在:应用侧代码 / 日志类缺口、写明已提交申请(或点了本台账申请编号)的缺口不给补查;按「要什么」匹配要共有缺口与
「要什么」原文里都写着的英文标识(表名、列名这类),只共有译出来的泛词根不算;部分覆盖的条目缺的列正是缺口点名的不提;
同一缺口的几条命令列在一处,缺口文字里的「可用 … 补查」合成一处。
"""
import json
import pathlib
import time
from dataclasses import replace

from common.evidence import probe_first
from common.evidence.ledger import EvidenceLedger, load_ledger, save_ledger
from common.evidence.schema import StructuredJudgment
from test_evidence_probe_first_units import WLC02_MISSING, _diagnose, _potential, _render, _wlc02

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r15_wl"


def _fixture(name):
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return EvidenceLedger.from_dict(data["ledger"]), StructuredJudgment.from_dict(data["judgment"])


def _hold(tmp_path, monkeypatch, ledger, judgment, handle="h"):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    path = str(save_ledger(ledger))
    return path, probe_first.hold(path, ledger, judgment, seconds_left=80, handle=handle)


def test_application_code_gaps_in_wl03_are_not_held(tmp_path, monkeypatch):
    ledger, judgment = _fixture("wl03_dkyxdym.json")
    assert probe_first.probes(ledger, judgment, runs_left=3, handle="h", ledger_ref="L") == []
    path, text = _hold(tmp_path, monkeypatch, ledger, judgment, handle="wjryewvmez3x")
    assert text == "" and load_ledger(path).probe_held is False, text
    assert probe_first.annotate(judgment, ledger, handle="h") is judgment


def test_gap_waiting_on_a_submitted_proposal_in_wl10_is_not_held(tmp_path, monkeypatch):
    ledger, judgment = _fixture("wl10_usft54g.json")
    assert "P-20261225-78836a" in judgment.root_causes[0].missing
    assert probe_first.probes(ledger, judgment, runs_left=3, handle="h", ledger_ref="L") == []
    path, text = _hold(tmp_path, monkeypatch, ledger, judgment, handle="kysmztz5yx8w")
    assert text == "" and load_ledger(path).probe_held is False, text


def test_wl10_gap_without_the_proposal_note_gets_no_unrelated_entry(tmp_path, monkeypatch):
    """去掉「已提交申请」那半句:检索「业务库连接限制 pg_database datconnlimit」的命中(vacuum.freeze_age、#57)与缺口
    只共有「连接」这个泛词根,不提;#132 缺的列正是缺口要的 rolconnlimit,也不提。"""
    ledger, judgment = _fixture("wl10_usft54g.json")
    rc = judgment.root_causes[0]
    plain = replace(judgment, root_causes=(replace(rc, missing="缺少账号 settle_user 的 rolconnlimit 现值以及服务端拒绝连接的原始报错日志"),))
    labels = [p.label for p in probe_first.probes(ledger, plain, runs_left=3, handle="h", ledger_ref="L")]
    assert not {"gaussdb-vacuum", "#57", "#66", "#132"} & set(labels), labels
    _path, text = _hold(tmp_path, monkeypatch, ledger, plain)
    assert "gaussdb-vacuum" not in text and text.count("- 缺口「") <= 1, text


def test_need_match_still_works_through_a_shared_identifier():
    """对照:缺口与「要什么」都写着 acct.t_trade / ux_trade_no 这类标识时照旧补查(WLC-02 的 #110)。"""
    labels = [p.label for p in probe_first.probes(_wlc02(), _potential("ux_trade_no 的唯一性定义无法确认"), runs_left=3)]
    assert labels == ["#110"], labels


def test_one_gap_with_several_probes_is_listed_once(tmp_path, monkeypatch):
    path, text = _hold(tmp_path, monkeypatch, _wlc02(), _potential(), handle="sn2uzwkrv64p")
    assert text.count("- 缺口「") == 1, text
    assert "-- gaussdb-whitelist run --id 110\n" in text and "-- gaussdb-changes\n" in text, text
    got = probe_first.annotate(_potential(), _wlc02(), handle="h").root_causes[0].missing
    assert got.count("补查）") == 1 and "（可用 #110、gaussdb-changes 补查）" in got, got
    assert WLC02_MISSING.split("，")[0] in got


def test_render_with_session_does_not_hold_the_wl03_application_code_gap(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:diagnose.py render --session <句柄> --ledger <台账> --judgment=- <<'JSON'。"""
    ledger, judgment = _fixture("wl03_dkyxdym.json")
    mod = _diagnose(tmp_path, monkeypatch, ledger.instance_key)
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    code = _render(mod, monkeypatch, path, judgment)
    out = capsys.readouterr().out
    assert probe_first.HOLD_TITLE not in out and "gaussdb-vacuum" not in out, out[:600]
    assert code in (0, 3) and load_ledger(str(path)).probe_held is False, (code, out[-600:])
