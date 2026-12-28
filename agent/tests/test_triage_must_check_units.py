"""首诊内置必查(v1.7.7,common/triage/must_check.py):按问题类型挑同一条 triage 里就跑的只读检查。

题面取自 v1.7.6 第 12、13 轮评测的原题(模型交给首诊的那段原话),按类型归类,不按题号。"""
from types import SimpleNamespace

from common.evidence.ledger import EvidenceItem
from common.triage import must_check

NR05 = ("核心库从今天早上开始，好几个跑批和报表的存储过程一直报错退出，都是卡在建临时表那一步。\n"
        "ERROR:  Can't fit xid into page. relation \"pg_attribute\", now xid is 11333222821, base is 7022592746")
WL03 = "主库 db-primary(coredb 库)上 order-svc 的连接越来越多，好多会话挂着不动，帮我看看是怎么回事。"
WLC02 = ("orderdb（10.0.0.9，postgres 库）上按 trade_no 查 acct.t_trade 的接口从今天上午开始变得很慢，之前一直是毫秒级。\n"
         "上午 DBA 做过分区维护，把 2024 年的老分区删掉了。索引都还在，统计信息也刚收集过。帮我查一下为什么慢、怎么恢复。")
WLC06 = "orderdb（10.0.0.9，postgres 库）上清理客户主表 acct.t_customer 的作业很慢，2000 个注销客户要删十几分钟。"
WLG05 = "orderdb（10.0.0.9，postgres 库）十来分钟前因为内存不足被系统杀掉，然后自动拉起来了。起来以后报表中间表 rpt.t_summary_mid 里的数据全没了"
NR01 = "每晚跑的那条作业汇总查询，平时五六秒出结果，从大概一刻钟前开始一条都跑不完，全被 5 分钟超时取消"
NR02 = "贷款系统的接口从大概一刻钟前开始大面积超时，应用日志里全是从连接池拿不到数据库连接的报错"


def branch(bid, skill, *args, stdin=""):
    return SimpleNamespace(id=bid, skill=skill, args=args, stdin=stdin)


def test_xid_error_runs_vacuum():
    assert [c.argv for c in must_check.plan(NR05)] == [("gaussdb-vacuum",)]


def test_hanging_sessions_run_the_grouped_health_check():
    assert must_check.plan(WL03)[0].argv == ("gaussdb-health", "--include", "overview,conn,xact")


def test_partition_maintenance_with_a_delete_word_still_looks_up_the_global_index():
    """WLC-02 原题同时命中「分区维护」和「删……慢」:原先插件要求恰好命中一类,一类也不查;现在按优先级取第一类。"""
    checks = must_check.plan(WLC02)
    assert [c.kind for c in checks] == ["global_index"]
    assert checks[0].lookup and "acct.t_trade" in checks[0].need and "indisusable" in checks[0].need


def test_parent_delete_looks_up_foreign_key_leading_index():
    check = must_check.plan(WLC06)[0]
    assert check.kind == "fk_index" and "acct.t_customer" in check.need


def test_restart_lost_rows_looks_up_table_persistence():
    check = must_check.plan(WLG05)[0]
    assert check.kind == "persistence" and "relpersistence" in check.need and "rpt.t_summary_mid" in check.need


def test_plan_and_procedure_checks_come_from_the_triage_dispatch_plan():
    sql = branch("B_SQL", "gaussdb-sqltune", "--session", "h1", "2918406613")
    assert must_check.plan(NR01, [sql])[0].argv == ("gaussdb-sqltune", "2918406613")
    proc = branch("B_PROC", "gaussdb-procinfo", "--session", "h1", "lnx.p_next_bill_no")
    assert must_check.plan(NR02, [branch("B_LOCK", "gaussdb-lockwait", "--session", "h1"), proc])[0].argv == \
        ("gaussdb-procinfo", "lnx.p_next_bill_no")


def test_plan_branch_is_skipped_for_cpu_or_memory_questions_and_stdin_branches():
    sql = branch("B_SQL", "gaussdb-sqltune", "--session", "h1", "41521")
    assert must_check.plan("数据库 CPU 一直很高，查询变慢", [sql]) == ()
    assert must_check.plan(NR01, [branch("B_SQL", "gaussdb-sqltune", "--session", "h1", "--sql-stdin", stdin="select 1")]) == ()


def test_limited_questions_and_unavailable_skills_are_not_checked():
    assert must_check.plan(NR05 + "\n只看一下版本，不要查别的") == ()
    assert must_check.plan(NR05, available=["gaussdb-health"]) == ()


def test_at_most_two_checks_and_no_duplicates():
    checks = must_check.plan(NR05 + " 会话挂着不动，复制槽", [branch("B_SQL", "gaussdb-sqltune", "--session", "h", "1")])
    assert len(checks) == 2 and len({c.argv for c in checks}) == 2


def test_unchecked_drops_what_the_ledger_already_measured():
    assert [c.kind for c in must_check.unchecked(NR05, ())] == ["xid"]
    done = EvidenceItem("E7", "record:gaussdb-vacuum", "此刻，事务号跨度：复制槽 s 的 x = 1", metric="x", value=1)
    assert must_check.unchecked(NR05, [done]) == []
    looked = EvidenceItem("E8", "record:gaussdb-whitelist run", "条目 #8021：indisusable=f", metric="行", value="f")
    assert must_check.unchecked(WLC02, [looked]) == []
    assert must_check.unchecked(WLC02, [done])[0].kind == "global_index"


def test_entries_are_executable_commands():
    assert must_check.entry(must_check.plan(NR05)[0]) == "gaussdb-vacuum"
    assert must_check.entry(must_check.plan(WLC02)[0]).startswith('gaussdb-whitelist search --need "分区表全局索引')


def test_qualified_name_skips_system_catalogs():
    assert must_check.qualified_name("pg_catalog.pg_class 和 acct.t_trade") == "acct.t_trade"
    assert must_check.qualified_name("没有对象") == ""
