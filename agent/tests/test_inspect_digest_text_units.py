"""压缩结论的文字整理与拼装(common/inspect/digest_text.py)。

钉住:
  - 一行两句、不超过 120 字、句末只有「。」,不带尖括号、井号、换行、证据编号、IP、平台内部长编号;
  - 截短只在小句处断,不断在数字或括号里;处置截短不能丢掉「不要……」,也不能停在「……后」这种半句上;
  - 放不下时先缩处置、再缩所问指标、再缩问题,最后才舍掉没取到的说明;同级问题放得下就写出来;
  - 没有可用内容时返回空串,由调用方按原来的写法兜底。
"""
import pytest

from common.inspect import digest_text as dt

ISSUES = {"status": "issues", "top_severity": "P1", "alert_verdict": "n/a", "fallback": False}


def _digest(**kw):
    base = {"asked": [], "lead": ["复制槽 cdc_slot 未活跃，落后 376.1G"], "more": [], "others": 0, "gap": [],
            "action": ["确认 cdc_slot 的下游是否仍在使用"], "sure": True}
    return {**base, **kw}


@pytest.mark.parametrize("raw,want", [
    ("空闲事务持锁（E1、E20）阻塞后续请求。", "空闲事务持锁阻塞后续请求"),
    ("核对持锁会话 pid=140213876543232 对应的请求", "核对持锁会话 140213876543232 对应的请求"),
    ("抬升来自自动备份 05d30a8d2964af18001863fa5e136526br14（库外负荷），不是数据库业务", "抬升来自自动备份（库外负荷），不是数据库业务"),
    ("主机 10.1.2.3:8000 的 `CPU` **过高**", "主机的 CPU 过高"),
    ("先确认下游(备份 / 订阅方)是否还要这个槽 —— 断开期间也显示不活跃,还需要就保留；停用后由 dba 处理",
     "先确认下游（备份/订阅方）是否还要这个槽；停用后由 DBA 处理"),
    ("第一行\n第二行 <b># x", "第一行 第二行 x"),
    ("延迟 > 10 s", "延迟 ＞ 10 s"),
    ("估算 1 行 vs 实际 725000 行。单次变慢", "估算 1 行 vs 实际 725000 行；单次变慢"),
    ("SELECT * FROM t WHERE a = 1 走了全表扫描", ""),
    ("", ""),
])
def test_tidy(raw, want):
    assert dt.tidy(raw) == want


@pytest.mark.parametrize("text,limit,want", [
    ("语句 2718406935 换了执行计划（估算 1 行、实际 725000 行），单次耗时增至 6.5 倍", 34, "语句 2718406935 换了执行计划，单次耗时增至 6.5 倍"),
    ("语句 2718406935 换了执行计划（估算 1 行、实际 725000 行），单次耗时增至 6.5 倍", 24, "语句 2718406935 换了执行计划"),
    ("单次耗时由 175550.0 ms 升至 1134960.0 ms", 20, ""),
    ("短句", 20, "短句"),
    ("计划由 Hash Join 变为 Nested Loop（估算 1 行）导致耗时上涨", 40, "计划由 Hash Join 变为 Nested Loop 导致耗时上涨"),
])
def test_shorten_cuts_only_at_clauses(text, limit, want):
    assert dt.shorten(text, limit) == want


def test_shortened_action_never_drops_a_prohibition_or_stops_half_way():
    text = "确认目标端占用情况及影响范围后，由运维清理过期归档，待归档追平后补做全量备份；归档追上之前不要手工清理 xlog"
    assert dt.shorten(text, 30, action=True) == ""
    assert dt.shorten("确认影响范围后，由运维清理过期归档，待追平后补做备份", 20, action=True) == "确认影响范围后，由运维清理过期归档"
    assert dt.shorten("确认影响范围后，由运维清理过期归档", 12, action=True) == ""


def test_line_answers_the_asked_metric_then_the_issue_then_the_action():
    line = dt.compose(_digest(asked=["10:05–10:25 最高 CPU 93.4%、内存 71%"], more=["表空间 pg_default 占用 1498.1G"], others=2), ISSUES)
    assert line == ("P1｜10:05–10:25 最高 CPU 93.4%、内存 71%；复制槽 cdc_slot 未活跃，落后 376.1G；表空间 pg_default 占用 1498.1G；"
                    "另有1项同级发现。请确认 cdc_slot 的下游是否仍在使用。")


def test_unsure_cause_is_marked_as_preliminary_and_gap_is_named():
    line = dt.compose(_digest(sure=False, gap=["平台监控指标未取到"]), ISSUES)
    assert line == "P1｜初步判断：复制槽 cdc_slot 未活跃，落后 376.1G；平台监控指标未取到。请确认 cdc_slot 的下游是否仍在使用。"


def test_unreached_database_outlives_the_platform_gap():
    line = dt.compose(_digest(db=["没有切到业务库 orderdb，库内对象未核实"], gap=["平台侧 12 项数据未取到"], lead=["题" * 60]), ISSUES)
    assert "没有切到业务库 orderdb" in line and "平台侧" not in line and len(line) <= dt.LIMIT


def test_topic_action_from_the_caller_is_used_when_the_judgment_has_none():
    assert dt.compose(_digest(action=[]), ISSUES, "核对下游消费状态").endswith("。请核对下游消费状态。")
    assert dt.compose(_digest(action=[]), ISSUES) == ""


def test_partial_check_is_not_reported_as_all_clear():
    st = {"status": "healthy", "top_severity": "none", "alert_verdict": "n/a", "fallback": False, "unchecked": ["x"]}
    line = dt.compose(_digest(asked=["此刻内存 61%"], lead=[], action=[]), st)
    assert line == "此刻内存 61%；已检查范围内未发现异常。请补核未完成项后再确认整体状态。"


def test_urgent_and_unfinished_words():
    p0 = {**ISSUES, "top_severity": "P0", "fallback": True}
    assert dt.compose(_digest(), p0) == "P0｜巡检未完整结束，复制槽 cdc_slot 未活跃，落后 376.1G。请立即确认 cdc_slot 的下游是否仍在使用。"
    assert "建议立即由应用负责人核对会话。" in dt.compose(_digest(action=["由应用负责人核对会话"]), p0)


def test_everything_fits_the_limit_and_the_reading_survives():
    long = _digest(asked=["10:07 主机 CPU 告警已恢复（现 35.1%，峰值 93.4%，阈值 85%）", "10:07 主机 CPU 告警已恢复"],
                   lead=["语句 2718406935 执行计划由 Hash Join 变为 Nested Loop（估算 1 行、实际 725000 行），单次耗时增至 6.5 倍",
                         "语句 2718406935 执行计划由 Hash Join 变为 Nested Loop，单次耗时增至 6.5 倍"],
                   action=["由 DBA 在业务低峰期对 acct.t_txn 收集统计信息，并核对下一批作业的执行计划与单次耗时", "对 acct.t_txn 收集统计信息（需审批）"],
                   gap=["平台侧 12 项数据未取到"], more=["表空间 pg_default 占用 1498.1G"], others=1)
    line = dt.compose(long, ISSUES)
    assert len(line) <= dt.LIMIT and line.count("。") == 2 and line.endswith("。")
    assert "10:07 主机 CPU 告警已恢复" in line and "6.5 倍" in line and "另有1项" in line and "acct.t_txn" in line


@pytest.mark.parametrize("size", range(20, 140, 7))
def test_never_over_the_limit_whatever_the_pieces(size):
    line = dt.compose(_digest(asked=["问" * size, "问"], lead=["题" * size, "题目"], action=["做" * size, "做完"],
                              gap=["缺" * size]), ISSUES)
    assert line and len(line) <= dt.LIMIT


def test_healthy_result_still_answers_what_was_asked():
    st = {"status": "healthy", "top_severity": "none", "alert_verdict": "n/a", "fallback": False}
    line = dt.compose(_digest(asked=["此刻内存 61%、等锁会话 0 个"], lead=[], action=[]), st)
    assert line == "此刻内存 61%、等锁会话 0 个；本次巡检未发现需处理的异常。请按原计划继续巡检。"
    gap = dt.compose(_digest(asked=[], lead=[], action=[], gap=["平台监控指标未取到"]), st)
    assert gap == "已检查范围内未发现异常；平台监控指标未取到。请补核未完成项后再确认整体状态。"
    alert = dt.compose(_digest(asked=["10:07 CPU 告警已恢复（现 35.1%，峰值 93.4%）"], lead=[], action=[]),
                       {**st, "alert_verdict": "recovered"})
    assert alert.startswith("10:07 CPU 告警已恢复") and "未发现需处理的异常" in alert


@pytest.mark.parametrize("status", ["busy", "rejected"])
def test_unfinished_kinds_are_left_to_the_caller(status):
    assert dt.compose(_digest(), {**ISSUES, "status": status}) == ""


def test_failed_run_reports_what_was_measured_and_that_it_did_not_finish():
    material = {"lead": ["根因尚未确定，已查实复制槽 cdc_slot 未活跃"], "action": ["确认 cdc_slot 的下游是否仍在使用"]}
    status = {"status": "failed", "top_severity": "none", "unchecked": ["x"], "needs_human": 1, "fallback": False}
    assert dt.compose(material, status) == (
        "巡检未完整结束，根因尚未确定，已查实复制槽 cdc_slot 未活跃。请确认 cdc_slot 的下游是否仍在使用。")
    assert dt.compose({"lead": [], "action": ["x"]}, status) == ""


def test_no_content_returns_empty():
    assert dt.compose({}, ISSUES) == "" and dt.compose(_digest(lead=[]), ISSUES) == ""
    assert dt.compose({"lead": "不是列表"}, ISSUES) == ""


def test_year_is_left_out_of_dates():
    assert dt.tidy("语句 9 于 2030-01-03 09:00:12 换了执行计划") == "语句 9 于 01-03 09:00 换了执行计划"
    assert dt.tidy("版本 505.2.1，编号 2030-01-031") == "版本 505.2.1，编号 2030-01-031"


def test_shortening_an_action_keeps_warnings_in_parentheses():
    text = "由 DBA 清理复制槽 cdc_slot（下游确认停用之前不要删），再核对日志目录的占用是否回落"
    assert dt.shorten(text, 30, action=True) == ""


@pytest.mark.parametrize("fallback", [False, True])
def test_a_long_problem_is_never_lost_for_want_of_a_short_action(fallback):
    """问题写法和处置都长、又没有更短的:宁可处置换成主题那一条,不能整行作废、退回只有主题的写法。"""
    status = {**ISSUES, "fallback": fallback}
    line = dt.compose({"lead": ["甲" * 80], "action": ["乙" * 64], "sure": False}, status, "对照完整报告核实异常对象和影响时段")
    assert "甲" * 80 in line and "对照完整报告" in line and len(line) <= dt.LIMIT


def test_topic_action_never_replaces_a_specific_one_that_fits():
    line = dt.compose({"lead": ["甲" * 70, "甲" * 40], "action": ["对 demo.t_txn 收集统计信息，再核对执行计划和单次耗时是否恢复"]}, ISSUES, "看报告")
    assert "demo.t_txn" in line and "看报告" not in line


def test_a_warning_after_a_dash_is_kept_and_a_plain_aside_is_not():
    assert dt.tidy("重启实例使参数生效——不要在业务高峰执行") == "重启实例使参数生效，不要在业务高峰执行"
    assert dt.tidy("清理归档日志——须经审批") == "清理归档日志，须经审批"
    assert dt.tidy("内存用量上涨——和前几天一样") == "内存用量上涨"


@pytest.mark.parametrize("text", [
    "执行 SELECT pg_terminate_backend(140233) 结束持锁会话", "select count(1) 后再看", "先 SET work_mem = '64MB' 再跑",
    "执行 set statement_timeout to 0", "ALTER ROLE rpt SET work_mem='1GB'",
])
def test_sql_text_is_not_taken(text):
    assert dt.tidy(text) == ""


def test_sql_in_parentheses_is_cut_and_the_sentence_is_kept():
    assert dt.tidy("结束持锁会话（SELECT pg_terminate_backend(140233)），由 DBA 执行") == "结束持锁会话，由 DBA 执行"
    assert dt.tidy("对 demo.t_txn 收集统计信息（ANALYZE demo.t_txn）") == "对 demo.t_txn 收集统计信息（ANALYZE demo.t_txn）"
    assert dt.tidy("对 demo.t_order 执行 VACUUM FULL 回收空间") == "对 demo.t_order 执行 VACUUM FULL 回收空间"


@pytest.mark.parametrize("text", ["）" + "长" * 70 + "（", "长" * 40 + "）（" + "长" * 40, "（" + "长" * 70 + "）（）（"])
def test_reversed_parentheses_never_loop(text):
    """括号数量相等、顺序颠倒:去括注去不掉任何东西,要停下来。收尾和归档都走这里,卡住就发不出结果。"""
    import signal

    def stop(*_a):
        raise TimeoutError("没有停下来")
    old = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 2)
    try:
        assert dt.shorten(text, 30) == "" or len(dt.shorten(text, 30)) <= 30
        assert len(dt.shorten(text, 30, action=True)) <= 30
        assert dt.bare(text)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def test_a_specific_action_outranks_the_platform_gap():
    """「平台侧 N 项未取到」只占地方;放不下时先舍它,找谁、做什么要留具体的那句。"""
    material = {"asked": ["此刻等锁会话 2 个"], "sure": False, "gap": ["平台侧 13 项数据未取到"],
                "lead": ["settle-job 会话 281470371157664 空闲事务持锁 92 秒，阻塞 2 个会话", "settle-job 空闲事务持锁 92 秒，阻塞 2 个会话"],
                "action": ["由settle-job 的应用负责人核对持锁会话对应的业务请求，确认业务结果后提交或回滚该事务（需审批）",
                           "与 settle-job 负责人确认会话的业务结果，再提交或回滚其事务", "与持锁会话的应用确认业务结果后再提交或回滚"]}
    line = dt.compose(material, {"status": "issues", "top_severity": "P0", "unchecked": ["x"]})
    assert line == ("P0｜此刻等锁会话 2 个；初步判断：settle-job 会话 281470371157664 空闲事务持锁 92 秒，阻塞 2 个会话。"
                    "请立即与 settle-job 负责人确认会话的业务结果，再提交或回滚其事务。")
