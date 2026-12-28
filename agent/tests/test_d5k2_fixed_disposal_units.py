"""兜底和截止收尾的固定处置句写齐风险、回退、复验(v1.7.7 第 15 轮 R1,非白名单部分)。

第 14 轮 D5 / K2 调查(r14-findings-d5k2.md S1–S3、S8–S12):102 张不过票里 78 张出自截止收尾或兜底路径,
固定句普遍只写「评估……回退方案」「评估回滚影响」,或干脆没写回退;已实测到的状态(索引不可用、槽不活跃)还写「若确认」。
现在措辞统一取 action_defaults.elements(类别);撤不回的写明撤不回与误删后的恢复路径;已实测的对象直接点名。

夹具(tests/fixtures/v177/d5k2/,现场台账原样,只清空时间线与详情文件路径):
  dZkFMW3 H-WLC-06-loop(外键缺前导索引,S1)、BCWzzwE H-WLC-02-loop(唯一索引不可用,S2)、
  kSvRryi H-WL-12(库级连接上限,S3)、mXSHVPG H-WLG-03(触发器停用后流水缺口,S8)、
  f6SRucN H-WLG-05(非日志表重启后清空,S9)、3RTt3DP H-NR-05(废弃复制槽,S10)、3DpT9r5 H-NR-06(作业会话内存,S11 / S12)。
收尾稿按插件原路(deferred.py --ledger,与 render 降级共用 render_degraded_inconclusive)出。
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from common.evidence import action_defaults as ad
from common.evidence import catalog_focus, login_context
from common.evidence.ledger import load_ledger

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "d5k2"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
EMPTY = re.compile(r"回退方案|回退计划|评估[^。；]{0,12}回滚影响")


def _closeout(tmp_path, name):
    src = FIX / (name + "_ledger.json")
    key = json.loads(src.read_text(encoding="utf-8"))["instance_key"]
    home = tmp_path / name
    ledger = home / "evidence" / key / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(home)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"]


def _next(markdown):
    return markdown.partition("**下一步**")[2]


def _five(text, *kinds):
    """每类处置的风险、回退、复验整句都在,且没有「回退方案」这类空话。"""
    for kind in kinds:
        assert ad.elements(kind) in text, (kind, text)
    assert ad.stated(text) and "风险" in text and re.search(r"复验|复查|核对", text), text
    assert not EMPTY.search(text), text


def test_fk_closeout_names_the_child_tables_and_writes_the_index_elements(tmp_path):
    step = _next(_closeout(tmp_path, "dZkFMW3"))
    _five(step, "建索引")
    for target in ("t_payment(cust_id)", "t_invoice(cust_id)"):
        assert target in step, step
    assert "仅对证实缺少覆盖" not in step, "本批已实测未确认前导覆盖的子表直接点名"


def test_unusable_index_closeout_names_the_index_and_drops_if_confirmed(tmp_path):
    markdown = _closeout(tmp_path, "BCWzzwE")
    step = _next(markdown)
    _five(step, "重建索引")
    assert "若确认该索引不可用" not in step, step
    found = re.search(r"本次查到 (\S+) 的索引 (\w+) 不可用", markdown)
    assert found and re.search("重建 %s 的索引 %s" % (re.escape(found[1]), found[2]), step), step


def test_connection_limit_closeout_gives_both_options_their_elements(tmp_path):
    step = _next(_closeout(tmp_path, "kSvRryi"))
    _five(step, "连接池", "连接上限")
    assert "评估后人工执行缩小连接池的操作" not in step, step


def test_trigger_and_table_fixes_carry_the_elements(tmp_path):
    _five(catalog_focus.TRIGGER_FIX, "触发器", "补数")
    _five(catalog_focus.TABLE_FIX, "补数", "持久化改造")
    assert "异常时恢复原状态" not in catalog_focus.TRIGGER_FIX
    for word in ("新建", "普通表", "核对行数", "切换表名"):
        assert word in catalog_focus.TABLE_FIX, word
    assert catalog_focus.TRIGGER_FIX in _closeout(tmp_path, "mXSHVPG")
    assert catalog_focus.TABLE_FIX in _closeout(tmp_path, "f6SRucN")


def test_slot_closeout_names_the_slot_and_says_a_drop_cannot_be_undone(tmp_path):
    step = _next(_closeout(tmp_path, "3RTt3DP"))
    _five(step, "删复制槽")
    assert "pg_drop_replication_slot 移除 drs_cdc_ora01" in step, step
    assert "撤不回" in step and "重建复制槽" in step and "重新初始化" in step, step


def test_job_memory_closeout_names_the_session_and_gives_pause_and_end_their_elements(tmp_path):
    step = _next(_closeout(tmp_path, "3DpT9r5"))
    _five(step, "作业", "结束会话")
    assert "结束会话 1798181563.139792923838208" in step, "点名台账里的会话对象,不从格式里拆 pid"
    assert "再决定是否人工中止" not in step, step


def test_login_job_line_writes_the_pause_elements():
    ledger = load_ledger(str(FIX / "3DpT9r5_ledger.json"))
    items = [i for i in ledger.items if i.kind == "measured" and i.confirmed]
    jobs = [{"job_id": 3318, "log_user": "stm_job", "dbname": "coredb", "job_status": "r"}]
    line = login_context._worker(items, jobs, "coredb")
    assert line.startswith("作业 3318 在该库的运行属主与 JobWorker 会话 1798181563.139792923838208 相同"), line
    _five(line, "作业")


@pytest.mark.parametrize("kind", ["连接池"])
def test_pool_category_has_its_own_elements(kind):
    assert ad.ROLLBACK[kind] and all(ad.RISK_VERIFY[kind])
    assert ad.ROLLBACK[kind] != ad.ROLLBACK["应用发布"]


def test_fk_focus_keeps_the_schema_when_the_row_carries_it():
    """_foreign_keys 的 focus 只去掉行首「表.约束名」里的约束名;行里带模式时模式保留,不带时不按题面补。"""
    from common.evidence import degraded
    row = ("acct.t_invoice.fk_inv_c03 (cust_id) 引用 acct.t_customer，本批未见匹配，不能断定无索引")
    item = SimpleNamespace(id="E9", source="record:gaussdb-whitelist run", metric="外键列序对照", kind="measured",
                           confirmed=False, value=row, summary="列序核对：" + row)
    clue = degraded._foreign_keys([item], "删 acct.t_customer 很慢")
    assert clue is not None and "acct.t_invoice(cust_id)" in clue.next_step, clue
