"""截止收尾的止血对象要和题面点名的账号或结论对象对得上(v1.7.7 第 15 轮 R7,triage/stopgap.pick)。

现场 h-v177-quality14-legacy/H-NR-01__5UdcJgb:题面问「调度账号 sched_user 发的」作业汇总查询跑不完,收尾结论是语句
2918406613 的计划从 Hash Join 变成 Nested Loop;stopgap.pick 取了第一条 P0 止血候选 E5 —— batch-svc / batch_user 的
另一条语句 2867315540(pid 139674609981184),收尾里写「先控制住……会话 pid=139674609981184」「取消其正在执行的语句」,
两位裁判都判处置方向错(取消的是别人的批量作业)。

改法(通用机制):
- 题面点名了账号(「账号 / 用户 / 角色 X」「X 账号」)时,处置对象就是会话自己语句的那几类(长语句、内存、CPU、
  大批量写入)只取摘要或对象里提到这些账号的候选;阻塞源、事务中空闲、排他 DDL 这类照旧(点名的账号往往是被挡的一方);
- 收尾的结论是计划变化(closing_facts 的 observed_plan)时,候选要提到同一语句或计划里的表,否则不出止血段
  (下一步里已有「先评估暂停新增并发和重试」与修正计划的做法);
- 题面没点名账号、结论不是计划变化时与原来相同。

夹具 tests/fixtures/v177/d5k2/5UdcJgb_ledger.json:现场台账 8 条读数原样,清空时间线、详情文件路径与各条采样时刻
(评估时段是「此刻」,采样时刻按墙钟比,留着就不再算当前读数;现场首诊时它们都是当前读数)。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
from dataclasses import replace

from common.evidence.ledger import EvidenceItem, EvidenceLedger, load_ledger
from common.evidence.renderer import render_degraded_inconclusive
from common.triage import stopgap

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "d5k2" / "5UdcJgb_ledger.json"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
TITLE = "处置方向（需人工执行）"
NOW = {"begin": "now", "end": "now", "mode": "now"}


def _closeout(tmp_path):
    key = json.loads(FIX.read_text(encoding="utf-8"))["instance_key"]
    ledger = tmp_path / "evidence" / key / FIX.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(FIX, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"]


def test_plan_closeout_does_not_cancel_another_accounts_statement(tmp_path):
    text = _closeout(tmp_path)
    assert "语句 2918406613 的执行历史显示" in text, text
    assert TITLE not in text and "139674609981184" not in text and "2867315540" not in text, text
    assert "先由调度负责人评估暂停新增并发和重试" in text.partition("**下一步**")[2]


def _without_plan(query=None):
    ledger = load_ledger(str(FIX))
    items = tuple(it for it in ledger.items if it.source != "sqltune.plan")
    return replace(ledger, items=items, query_text=query or ledger.query_text)


def test_named_account_alone_drops_a_runaway_session_of_another_account():
    assert stopgap.named_accounts(_without_plan().query_text) == frozenset({"sched_user"})
    assert TITLE not in render_degraded_inconclusive(_without_plan(), (), reason="采集时间已到")


def test_runaway_session_of_the_named_account_keeps_its_stopgap():
    query = "批量账号 batch_user 的日终结算从一刻钟前开始一直跑不完，现在怎么处理？"
    text = render_degraded_inconclusive(_without_plan(query), (), reason="采集时间已到")
    assert TITLE in text and "pid=139674609981184" in text, text


def test_question_without_an_account_keeps_the_old_choice():
    query = "批量调度这边一刻钟前开始作业都跑不完，现在怎么处理？"
    assert stopgap.named_accounts(query) == frozenset()
    assert TITLE in render_degraded_inconclusive(_without_plan(query), (), reason="采集时间已到")


def test_blocker_of_another_account_still_gets_its_stopgap_when_the_victim_account_is_named():
    """点名的账号是被挡的一方:阻塞源会话属于别的应用,止血照旧给(不能过滤过严)。"""
    lock = EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 139871(order-api, state=idle in transaction，事务已持续 624.2s，"
                        "对象 app.orders) 挡住 14 个等待会话（等待方语句最长已运行 600.1s），等待方 billing-job",
                        kind="measured", category="lock", metric="root_waiters", value=14,
                        objects=("139871", "order-api", "app.orders"), confirmed=True)
    ledger = EvidenceLedger("L1", "inst__db", "主库", items=(lock,), eval_window=NOW,
                            query_text="账号 billing_user 的交易卡住了，好多会话在等锁，怎么处理")
    assert stopgap.named_accounts(ledger.query_text) == frozenset({"billing_user"})
    text = render_degraded_inconclusive(ledger, ())
    assert TITLE in text and "阻塞源会话 pid=139871" in text, text


def test_named_accounts_reads_the_usual_ways_of_naming_one():
    assert stopgap.named_accounts("用 rpt_user 账号跑报表报 permission denied") == frozenset({"rpt_user"})
    assert stopgap.named_accounts("用户名：app_ro，登录后查不到表") == frozenset({"app_ro"})
    assert stopgap.named_accounts("角色 etl_role 的作业很慢") == frozenset({"etl_role"})
    assert stopgap.named_accounts("连接数满了，用户都连不上") == frozenset()
