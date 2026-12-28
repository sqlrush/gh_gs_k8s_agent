"""近期变更涉及的对象进首诊摘要与截止收尾,写入停了这类问法先取变更(v1.7.8,common/triage/change_lead.py、closeout.py)。

1.7.7 里问「账户流水从昨晚开始就不涨了，余额倒是一直在变，应用没发过版」:
  · 首诊台账的变更概况(triage.changes)记着近 24 小时 DDL 12 项,对象是 acct.t_journal、acct.t_account、
    acct.fn_account_journal 等,摘要里一个对象名都没有;
  · 补取变更的提示排在必查一节之后,只写「要排除参数被改过」,模型照着必查去检索,一直没取变更;
  · 截止收尾走「本次已取得的读数都不在所问的现象上」那一支:题面没点名这些表,变更概况整条筛掉,
    本轮特意查的 session_replication_role=origin 也丢了,收尾里没有表名、也没有触发器的条件处置。
命令按 SKILL.md 的原样写法(diagnose.py triage --session <句柄> --query …)执行;变更目录的行按现场台账里的对象合成。
截止收尾的夹具是现场台账原样(tests/fixtures/v177/r178/ftegTJg_ledger.json),按插件原路出稿(deferred.py --ledger)。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace

from common.evidence.ledger import EvidenceItem
from common.triage import change_lead, closeout, nextrec
from common.triage import must_check_run as tmc_run
from test_triage_detail_units import diagnose_cli

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "r178"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"
WRITE_STOP = "orderdb（10.0.0.9，postgres 库）上的账户流水从昨晚开始就不涨了，余额倒是一直在变，应用没发过版。帮我看看怎么回事。"
UPGRADE = ("orderdb 上，账户表 acct.t_account 的余额照常在更新，但流水表 acct.t_journal 从昨晚升级以后就再也没有新增记录了。"
           "流水是靠 t_account 上的触发器自动写的，应用代码没动过。")
MAINTENANCE = "按 trade_no 查 acct.t_trade 的接口从今天上午开始变得很慢。上午 DBA 做过分区维护，把 2024 年的老分区删掉了。"
MIGRATION = "昨晚把凭证数据从老系统迁过来以后，今天新建凭证一直报 duplicate key。"
OTHERS = ("贷款系统的接口这会儿特别慢，好多请求超时，应用那边说拿不到数据库连接",
          "核心库从今天早上开始，好几个跑批的存储过程一直报错退出", "这条语句现在为什么慢")
DDL = (("r", "t_journal"), ("r", "t_account"), ("r", "t_customer_log"), ("P", "fn_log_stamp"),
       ("i", "t_customer_log_pkey"), ("s", "t_customer_log_log_id_seq"), ("P", "fn_account_touch"),
       ("P", "fn_account_journal"), ("i", "ix_journal_acct"), ("s", "t_journal_journal_id_seq"))
WRITE_PATH = ("acct.t_journal", "acct.t_account", "acct.t_customer_log", "acct.fn_log_stamp", "acct.fn_account_touch",
              "acct.fn_account_journal")


class ChangesRunner:
    """变更目录有昨晚那批 DDL,其余取数为空。"""

    def run(self, name, params=None):
        if name == "change.recent_ddl":
            return [{"object_type": kind, "schema_name": "acct", "object_name": obj, "creator": "dba",
                     "ctime": "2026-03-01 10:00:00", "mtime": "2026-12-25 22:%02d:00" % i}
                    for i, (kind, obj) in enumerate(DDL)]
        return []


def _triage(tmp_path, monkeypatch, capsys, query, must_check_text=""):
    from common import session
    from common.config import Connection

    # 状态目录用短路径(与现场 /data/gdaa 相近):摘要里的命令带台账路径,pytest 的临时目录长,会把摘要挤到截断
    home = pathlib.Path(tempfile.mkdtemp(prefix="g", dir="/tmp"))
    monkeypatch.setenv("GSDB_HOME", str(home))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_MUST_CHECK", raising=False)
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="postgres", user="demo")
    handle = session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_a, **_kw: (ChangesRunner(), cli.ep_store.instance_key_for(conn), None))
    collect = cli.tpack.collect_triage
    monkeypatch.setattr(cli.tpack, "collect_triage", lambda *a, **kw: (lambda pack: replace(
        pack, stop_decision=replace(pack.stop_decision, code="STOP_EVIDENCE_INSUFFICIENT")))(collect(*a, **kw)))
    monkeypatch.setattr(cli, "_lookup_allowed", lambda: True)
    text = must_check_text or (tmc_run.HEAD + "\n白名单检索「触发器定义与启用状态 pg_trigger tgenabled」：" + tmc_run.NO_ENTRY + "。\n")
    monkeypatch.setattr(cli, "_run_must_checks", lambda *a: tmc_run.Outcome(text, ("x",)))
    try:
        assert cli.main(["triage", "--session", handle, "--query", query]) == 0
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return handle, capsys.readouterr().out


def test_the_change_questions_are_recognised():
    for query in (WRITE_STOP, UPGRADE, MAINTENANCE, MIGRATION):
        assert change_lead.asks(query), query
    for query in OTHERS:
        assert not change_lead.asks(query), query
    assert change_lead.write_stop(WRITE_STOP) and change_lead.write_stop(UPGRADE)
    assert not change_lead.write_stop(MAINTENANCE) and not change_lead.write_stop(MIGRATION)


def test_triage_summary_lists_the_changed_objects_write_path_first(tmp_path, monkeypatch, capsys):
    _handle, out = _triage(tmp_path, monkeypatch, capsys, WRITE_STOP)
    line = next((x for x in out.split("\n") if "近 24 小时：DDL 10 项" in x), "")
    assert line.startswith("- [E") and "涉及对象 " + "、".join(WRITE_PATH) + "等 10 个" in line, out[:2500]
    assert "t_customer_log_pkey" not in line, "写入路径上的对象在前,附属对象超出个数时不列"


def test_the_changes_command_comes_before_the_must_checks_with_its_purpose(tmp_path, monkeypatch, capsys):
    handle, out = _triage(tmp_path, monkeypatch, capsys, WRITE_STOP)
    command = "record --session %s --ledger " % handle
    lead = out.find(change_lead.LEAD)
    assert lead != -1 and change_lead.PURPOSE in change_lead.LEAD, out[-2500:]
    record = out.find("\n", lead) + 1
    assert command in out[record:out.find("\n", record)] and out[record:].split("\n", 1)[0].endswith(
        "-- gaussdb-changes --hours 24"), out[lead:lead + 600]
    assert lead < out.find(tmc_run.HEAD), "补取变更排在必查一节之前"
    assert nextrec.GUC_HINT not in out, "同一个技能只给一条"
    assert out.count("-- gaussdb-changes") == 1


def test_no_changes_lead_for_other_questions(tmp_path, monkeypatch, capsys):
    _handle, out = _triage(tmp_path, monkeypatch, capsys, OTHERS[2])
    assert change_lead.LEAD not in out
    assert change_lead.lead_lines(WRITE_STOP, "x -- gaussdb-changes --hours 24", "", ("gaussdb-health",)) == [], \
        "record 用不了该技能时不给"
    assert change_lead.lead_lines(WRITE_STOP, "cmd", "前面已有 cmd", ("gaussdb-changes",)) == [], "回包里已有同一条命令时不重复"


def _closeout(tmp_path, name):
    src = FIX / (name + "_ledger.json")
    key = json.loads(src.read_text(encoding="utf-8"))["instance_key"]
    ledger = tmp_path / name / "evidence" / key / src.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(src, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path / name)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["markdown"].split("以下数据目前取不到")[0]


def test_write_stop_closeout_keeps_the_write_path_objects_the_setting_read_and_the_trigger_action(tmp_path):
    text = _closeout(tmp_path, "ftegTJg")
    conclusion, _, step = text.partition("**下一步**")
    assert "读数都不在所问的现象上" not in conclusion and "单凭这些还对不上" not in conclusion, conclusion
    assert all(name in conclusion for name in WRITE_PATH) and "DDL 12 项" in conclusion, conclusion
    assert "session_replication_role 的现值为 origin" in conclusion, "本轮点名查的参数现值照列"
    assert "还差「触发器的定义与启用状态」这一项读数。" in conclusion, conclusion
    assert "此刻的采样代表不了当时" not in conclusion, "只写只差的那一项"
    assert "人工执行 ENABLE TRIGGER" in step and step.find("白名单申请") < step.find("ENABLE TRIGGER"), step


def _item(eid, source, metric, value, objects, summary, category=""):
    return EvidenceItem(eid, source, summary, kind="measured", category=category, metric=metric, value=value,
                        objects=tuple(objects), confirmed=True)


CHANGES = _item("E4", "triage.changes", "observed_changes", None, ["acct.t_trade", "acct.ux_trade_no_idx"],
                "近 24 小时：DDL 3 项 ｜ 统计/回收更新 1 表 ｜ GUC 参数变化未取数")
BACKGROUND = _item("E1", "triage.time_model", "active_sessions", 3, ["实例"], "本次前台采样：活跃会话 3 个，等锁会话 0 个")


def test_findings_name_the_changes_only_for_change_questions_and_the_gap_from_the_ledger():
    window = {"mode": "window", "begin": "2026-12-26 09:00:00", "end": "2026-12-26 10:00:00"}
    text = closeout.findings((BACKGROUND, CHANGES), MAINTENANCE, [], live=False, window=window)
    assert text.startswith("本次取得的 2 条读数都没有落在所问的现象上；近 24 小时有 DDL 3 项"), text
    assert "涉及写入路径上的 acct.t_trade；" in text and "ux_trade_no_idx" not in text, text
    assert text.endswith("还差 2026-12-26 09:00:00 至 2026-12-26 10:00:00 这段时间内的读数，此刻的采样代表不了当时。"), text
    other = closeout.findings((BACKGROUND, CHANGES), "acct.t_order 上的查询现在很慢", [], live=True)
    assert "DDL" not in other and other.endswith("还差 acct.t_order 上与所报现象同口径的实测。"), other
    asked = closeout.findings((BACKGROUND,), "报表账号 rpt_user 查表报 permission denied，缺哪些权限", [], live=True,
                              gaps=closeout.unchecked_sentence("报表账号 rpt_user 查表报 permission denied", ()))
    assert "没有落在所问的这一项上" in asked and asked.endswith("还差「实际角色的模式与表权限」这一项读数。"), asked


def test_listed_readings_give_their_count_and_objects():
    reading = _item("E9", "record:gaussdb-health", "连接数", 812, ["order-svc"], "此刻，Connections：order-svc 的 连接数 = 812",
                    category="Connections")
    text = closeout.findings((reading,), "连接数超了", ["此刻，Connections 里 order-svc 的连接数为 812"], live=True,
                             label=lambda obj: str(obj))
    assert text.startswith("已取得 1 条读数，逐条列在下面（涉及 order-svc），"), text
