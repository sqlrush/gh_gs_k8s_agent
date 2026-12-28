"""截止收尾固定句的写法(v1.7.8):劝阻句写「不要对 X 做 Y」,生产变更写「由 DBA 经审批后人工执行：<动作>」。

1.7.7 的两句固定句在截止收尾里原样到了用户手上:
  · 废弃复制槽:「删槽后由 DBA 对系统表做普通 VACUUM，冻结水位仍高时做 VACUUM FREEZE，不做 VACUUM FULL」——
    单字「不做」读起来像漏了字,也不合「不要对 X 做 Y」的写作规则;系统表的 VACUUM 本身是生产变更,却没写审批与人工执行;
  · 外键缺前导索引:「经审批后由 DBA 在维护窗口为它们人工补建以外键列为前导的索引」、删槽「才可由 DBA 人工移除该槽」——
    「人工补建 / 人工移除」读不出是人工执行的变更。
收尾稿按插件原路出(deferred.py --ledger,与 render 降级共用 render_degraded_inconclusive),夹具是现场台账原样
(tests/fixtures/v177/d5k2/:3RTt3DP 废弃复制槽、dZkFMW3 外键缺前导索引)。
各题门槛的逐句核对在 eval/harbor/tests/test_r178_fixed_sentences_gates_units.py。
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

from common.evidence import closing_facts, degraded

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "d5k2"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
MANUAL = "由 DBA 经审批后人工执行："
EVAL_WORDS = re.compile(r"\b(?:H-)?(?:NR|WLG?|WLC|INS|V174)-\d|第 ?\d+ ?轮|现场|\br1[45]\b|对比轮|评测")


def _next_step(tmp_path, name):
    src = FIX / (name + "_ledger.json")
    key = json.loads(src.read_text(encoding="utf-8"))["instance_key"]
    ledger = tmp_path / name / "evidence" / key / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path / name)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"].partition("**下一步**")[2]


def test_slot_closeout_dissuades_vacuum_full_and_writes_the_drop_and_vacuum_as_manual_changes(tmp_path):
    step = _next_step(tmp_path, "3RTt3DP")
    assert "不做" not in step, step
    assert "不要对系统表做 VACUUM FULL" in step, step
    assert "由 DBA 人工执行：调用 pg_drop_replication_slot 移除 drs_cdc_ora01" in step, step
    assert MANUAL + "对系统表做普通 VACUUM" in step, step
    assert "人工移除" not in step and "人工调用" not in step, step
    drop, vacuum, full, recheck = (step.find(w) for w in ("pg_drop_replication_slot 移除 drs_cdc_ora01", "普通 VACUUM",
                                                          "不要对系统表做 VACUUM FULL", "复查系统目录冻结水位"))
    assert -1 < drop < vacuum < full < recheck, step


def test_foreign_key_closeout_writes_the_index_build_as_a_manual_change(tmp_path):
    step = _next_step(tmp_path, "dZkFMW3")
    assert MANUAL + "在维护窗口为这些子表补建以外键列为前导的索引" in step, step
    assert "人工补建" not in step, step


def test_fixed_changes_use_the_manual_execution_form():
    for text in (degraded.FK_BUILD, degraded.FK_BUILD_ANY, degraded.INDEX_REBUILD):
        assert MANUAL in text and "人工补建" not in text, text
    assert "人工执行：移除该槽" in closing_facts._SLOT_CHECK
    assert "不要对系统表做 VACUUM FULL" in closing_facts._SLOT_CHECK and "不做 VACUUM FULL" not in closing_facts._SLOT_CHECK


def test_closing_facts_comments_carry_no_evaluation_context():
    source = pathlib.Path(closing_facts.__file__).read_text(encoding="utf-8")
    hits = [line.strip() for line in source.splitlines() if EVAL_WORDS.search(line)]
    assert not hits, hits
