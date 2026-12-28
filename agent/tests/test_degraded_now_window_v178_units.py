"""截止收尾稿只差一项的缺口句:评估时段是当前采样时不把「now」当时刻写进时段(v1.7.8,degraded.subject_gap)。

现场:问「核心库从今天早上开始，建临时表那一步一直报 Can't fit xid into page」,首诊按当前采样评估(eval_window 的
begin / end 都是 now、mode 是 now);问法是过去的时段,所以按「不是此刻」收尾。到截止线没交判断,插件按台账出截止
收尾稿,线索落在复制槽 drs_cdc_ora01 上,缺口句写成「还差复制槽 drs_cdc_ora01 在 now 至 now 这段时间内的同口径读数」,
回答原样照抄,读者看到的是占位符病句。
钉住:
  · 时段两端是具体时刻时照旧写「在 … 至 … 这段时间内」;是 now、快照编号或缺一端时写「在所问时段内」
    (与 triage.closeout 的缺口句同一判据);
  · 现场台账按插件原路(deferred.py --ledger)出稿,不再出现「now 至 now」;
  · SKILL.md 原样写法(render 带 --session)剩余时间不够、按降级收口时同样如此。"""
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
from dataclasses import replace

from common.evidence import degraded
from common.evidence.ledger import load_ledger, save_ledger

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v178"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
NOW = {"begin": "now", "end": "now", "mode": "now"}
SLOT = "复制槽 drs_cdc_ora01"


def test_subject_gap_names_the_window_only_when_both_ends_are_timestamps():
    asked = degraded.subject_gap(SLOT, False, NOW)
    assert "now" not in asked and asked == degraded.subject_gap(SLOT, False, None), asked
    assert "在所问时段内的同口径读数" in asked
    window = {"begin": "2026-12-27 08:00:00", "end": "2026-12-27 09:00:00", "mode": "window"}
    assert "在 2026-12-27 08:00:00 至 2026-12-27 09:00:00 这段时间内" in degraded.subject_gap(SLOT, False, window)
    for odd in ({"begin": "510", "end": "511", "mode": "window"}, {"begin": "2026-12-27 08:00:00", "mode": "window"}):
        assert "这段时间内" not in degraded.subject_gap(SLOT, False, odd), odd
    assert "隔几分钟再取一次" in degraded.subject_gap(SLOT, True, NOW), "问的是此刻时照旧"


def test_deferred_closeout_of_the_field_ledger_has_no_now_placeholder(tmp_path):
    src = FIX / "G5ZftK5_ledger.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    assert data["eval_window"] == NOW
    ledger = tmp_path / "evidence" / data["instance_key"] / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    text = json.loads(done.stdout)["markdown"]
    assert "now 至 now" not in text and " now" not in text, text
    assert "还差%s 在所问时段内的同口径读数" % SLOT in text, text


def test_render_with_session_closes_out_without_the_now_placeholder(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法(带 --session):现场台账、剩余时间不够再修正,所指对象不在所引实测里,按降级收口。"""
    from test_evidence_probe_first_units import _diagnose

    mod = _diagnose(tmp_path, monkeypatch, "10.0.0.9__coredb")
    ledger = load_ledger(str(FIX / "G5ZftK5_ledger.json"))
    path = save_ledger(replace(ledger, started_at=time.time() - 3600))
    judgment = {"status": "potential", "root_causes": [{
        "id": "R1", "title": "子表外键列缺少前导索引", "primary_object": "acct.t_invoice",
        "db_mechanism": "删父表记录时逐行扫子表", "evidence_ids": ["E8", "E15"], "missing": "还差执行计划"}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
    out = capsys.readouterr().out
    assert code == 0 and "当前还不能确定根因" in out and "drs_cdc_ora01" in out, out[-1500:]
    assert "now 至 now" not in out and "在 now" not in out, out[-1500:]
