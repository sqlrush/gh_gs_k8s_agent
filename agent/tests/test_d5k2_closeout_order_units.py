"""截止收尾里和参考答案对得上的处置次序与下一步(v1.7.7 第 15 轮 R6,落在收尾与兜底文件上的部分)。

第 14 轮 D5 / K2 调查(r14-findings-d5k2.md R6,Neon 判的实质问题):
- NR-05 3RTt3DP:删废弃槽之后要对系统表做普通 VACUUM / VACUUM FREEZE(不要对系统表做 VACUUM FULL),排在删槽之后、复查之前;
  要保留的槽(bi_nightly_slot)要点名;原先只在末尾写「复核普通 VACUUM 后系统目录的回收进展」,也没点名保留哪个;
- NR-06 3DpT9r5:先停作业、再结束会话、然后复采;原先先复采、停作业、「再决定是否人工中止」,恢复调度没写;
- WLG-01 FHyc4px / WLG-02 DGwidFo:同一缺口已提交白名单申请,下一步却还写「下一步先补查（只读）：……search」,
  与下面「以下数据目前取不到，已按规定提交白名单申请」自相矛盾;二选一:申请已覆盖的缺口不再给补查。
点名的对象一律从台账读(槽名、会话、申请所覆盖的对象),不从题面猜。
WLG-05 TABLE_FIX 的持久化改造做法(新建普通表、导数核对、切换表名、保留原表回退、复验)在 R1 已写进
(test_d5k2_fixed_disposal_units.py::test_trigger_and_table_fixes_carry_the_elements)。
夹具 tests/fixtures/v177/d5k2/:现场台账原样,只清空时间线与详情文件路径。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys

from common.evidence import action_defaults as ad
from common.triage import closeout

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "d5k2"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"


def _closeout(tmp_path, name):
    src = FIX / (name + "_ledger.json")
    key = json.loads(src.read_text(encoding="utf-8"))["instance_key"]
    ledger = tmp_path / "evidence" / key / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"]


def _next(markdown):
    return markdown.partition("**下一步**")[2]


def test_slot_closeout_vacuums_system_tables_between_drop_and_recheck_and_names_the_kept_slot(tmp_path):
    step = _next(_closeout(tmp_path, "3RTt3DP"))
    drop, vacuum, recheck = (step.find(w) for w in ("pg_drop_replication_slot 移除 drs_cdc_ora01", "普通 VACUUM",
                                                    "复查系统目录冻结水位"))
    assert -1 < drop < vacuum < recheck, step
    assert "VACUUM FREEZE" in step and "不要对系统表做 VACUUM FULL" in step, step   # v1.7.8 起劝阻句写「不要对 X 做 Y」
    assert ad.elements("清理死元组") in step, step
    assert "bi_nightly_slot" in step and "必须保留" in step, step
    assert "复核普通 VACUUM 后系统目录的回收进展" not in step, "删槽后的 VACUUM 写成独立一步,不在末尾补一句"


def test_job_memory_closeout_stops_the_job_then_ends_the_session_then_resamples(tmp_path):
    step = _next(_closeout(tmp_path, "3DpT9r5"))
    stop, end, resample = (step.find(w) for w in ("人工暂停相关作业的后续调度", "人工结束会话 1798181563.139792923838208",
                                                  "复采动态内存"))
    assert -1 < stop < end < resample, step
    assert "恢复调度" in step[stop:end], "恢复调度写进停作业那一步"


def test_proposed_gap_gets_no_search_next_step(tmp_path):
    for name, target in (("FHyc4px", "acct.seq_voucher_id"), ("DGwidFo", "acct.t_trade")):
        text = _closeout(tmp_path / name, name)
        step = _next(text)
        assert "已提交白名单申请" in step, step
        head = step.partition("### 建议加入白名单的 SQL")[0]
        assert "下一步先补查（只读）" not in head and "gaussdb-whitelist search" not in head, head
        assert target in head and "白名单申请" in head, head


def test_gap_without_an_object_is_covered_by_the_proposal_that_names_its_columns(tmp_path):
    """WLG-03-L0 KhV6WJy / WLG-04 33W62zJ 一类:缺口说法里没有对象名时,按检索词里的列名、系统表名认,
    认不出且本轮只有这一项检索缺口时也算(申请正是因为这次检索没有可执行条目才提交的)。"""
    from common.triage import must_check
    query = "账户流水从昨晚开始不涨了，余额倒是一直在变，是不是写流水的触发器被禁用了？"
    gaps = [c for c in must_check.unchecked(query, ()) if c.need]
    assert gaps and "pg_trigger" in gaps[0].need
    text = closeout.next_step(query, (), live=True, label=str, proposed=("SELECT t.tgname, t.tgenabled FROM pg_trigger t",))
    assert "下一步先补查" not in text and "已提交白名单申请" in text, text


def test_unproposed_gaps_keep_their_search():
    """没有申请覆盖的缺口照旧给补查(申请只盖住它点名的对象)。"""
    from common.triage import must_check
    query = "迁移后新建凭证报主键冲突，序列 acct.seq_voucher_id 是不是没推进？"
    gaps = must_check.unchecked(query, ())
    assert gaps, "这道题有必查的检索缺口"
    plain = closeout.next_step(query, (), live=True, label=str)
    covered = closeout.next_step(query, (), live=True, label=str, proposed=("序列 acct.seq_voucher_id 的当前值",))
    other = closeout.next_step(query, (), live=True, label=str, proposed=("表 acct.t_other 的持久性",))
    assert "acct.seq_voucher_id" in must_check.unchecked(query, ())[0].label, "点名了对象的缺口只认同一对象的申请"
    assert plain.startswith("下一步先补查（只读）") and other == plain
    assert "下一步先补查" not in covered and "acct.seq_voucher_id" in covered
