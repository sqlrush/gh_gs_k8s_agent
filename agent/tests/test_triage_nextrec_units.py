"""首诊收不住时按现象给出 record 命令(common/triage/nextrec.py,1.6.1「台账放手」P3)。

机制:首诊证据不足时不再只说「采证到此结束」,而是按所问现象列出 1–3 条照抄即可执行的 diagnose.py record 命令,
让技能测到的数进台账。这里核对:现象识别、时段写法、只列可用技能、去重与上限、命令引号、摘要里的位置与字节上限。
问题文本与对象名都是虚构的,不连库。
"""
import shlex

from common.triage import nextrec

ALL = ("gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql")
WINDOW = {"begin": "2031-04-02 09:10:00", "end": "2031-04-02 09:30:20", "mode": "window"}
NOW = {"begin": "now", "end": "now", "mode": "now"}


def _argv(sugs):
    return [s.skill_argv for s in sugs]


def test_symptoms_come_from_the_question_text():
    assert nextrec.symptoms("昨晚九点多内存涨满了") == (nextrec.MEMORY,)
    assert nextrec.symptoms("应用报 too many clients，连接数冲到上限") == (nextrec.CONN,)
    assert nextrec.symptoms("更新卡住了，是不是被锁阻塞") == (nextrec.LOCK,)
    assert nextrec.symptoms("交易越来越慢") == ()


def test_window_is_written_to_the_minute_and_rounded_outward():
    assert nextrec.window_of(WINDOW) == ("2031-04-02 09:10", "2031-04-02 09:31")
    assert nextrec.window_of(NOW) is None
    assert nextrec.window_of({"begin": "120", "end": "121", "mode": "window"}) is None     # 快照编号:技能不认


def test_memory_question_in_a_window_asks_for_history_first():
    got = _argv(nextrec.suggestions("那会儿内存很高", WINDOW, ALL))
    span = ("--from", "2031-04-02 09:10", "--to", "2031-04-02 09:31")
    assert got == [("gaussdb-memanalyze", "history", *span), ("gaussdb-health", *span), ("gaussdb-topsql", *span)]


def test_connection_question_now_asks_for_the_conn_dimension_then_full_health():
    got = _argv(nextrec.suggestions("连接数一路往上涨", NOW, ALL))
    assert got == [("gaussdb-health", "--include", "overview,conn"), ("gaussdb-health",)]


def test_only_skills_with_converters_are_listed_and_count_is_capped():
    assert _argv(nextrec.suggestions("内存和连接都高，还有锁", NOW, ("gaussdb-health",))) == [
        ("gaussdb-health", "--include", "overview,conn"), ("gaussdb-health", "--include", "locks"), ("gaussdb-health",)]
    assert len(nextrec.suggestions("内存、连接、锁", NOW, ALL)) == nextrec.MAX_COMMANDS
    assert nextrec.suggestions("变慢了", WINDOW, ()) == ()


def test_window_questions_never_repeat_the_same_command():
    got = _argv(nextrec.suggestions("那段时间连接满了，也有锁等待", WINDOW, ALL))
    assert len(got) == len(set(got)) == 2


def test_command_is_copy_ready_and_quotes_times():
    sug = nextrec.suggestions("变慢了", WINDOW, ALL)[0]
    cmd = nextrec.command(sug, "python3 /x/diagnose.py", "/tmp/l.json", "gs-1")
    assert cmd.startswith("python3 /x/diagnose.py record --session gs-1 --ledger /tmp/l.json -- gaussdb-health ")
    assert shlex.split(cmd)[-4:] == ["--from", "2031-04-02 09:10", "--to", "2031-04-02 09:31"]
    assert "<本次台账>" in nextrec.command(sug, "diagnose.py", "")


# ---------------------------------------------------------------- 首诊摘要里的位置

def _window_pack(tmp_path, spike=None):
    from common.triage import pack
    from test_triage_window_potential_units import BEGIN, END, QUERY, _Runner   # noqa: E402
    return pack.collect_triage(_Runner(spike), query_text=QUERY, kb_dir=tmp_path / "missing",
                               detail_dir=tmp_path / "d", begin_time=BEGIN, end_time=END)


def test_insufficient_triage_lists_record_commands_instead_of_wrapping_up(tmp_path, monkeypatch):
    from common.triage import summary
    monkeypatch.setattr(nextrec, "available_skills", lambda: ALL)
    result = _window_pack(tmp_path)
    assert result.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT"
    text, block = summary.triage_stdout_parts(result, "/tmp/l.json", session_handle="gs-1", script_path="/x/diagnose.py")
    assert len(text.encode("utf-8")) <= summary.MAX_SUMMARY_BYTES and text.endswith(block)
    assert "采证到此结束" not in text and summary.RECORD_HINT in text
    cmds = [line for line in text.splitlines() if " record --session gs-1 --ledger /tmp/l.json -- " in line]
    assert len(cmds) == 3 and shlex.split(cmds[0])[8:10] == ["gaussdb-memanalyze", "history"]   # 题述是内存类
    assert '"status":"inconclusive"' in block


def test_with_a_measured_anomaly_the_potential_template_keeps_the_bytes(tmp_path, monkeypatch):
    from common.triage import summary
    monkeypatch.setattr(nextrec, "available_skills", lambda: ALL)
    result = _window_pack(tmp_path, spike="09:05")
    text, block = summary.triage_stdout_parts(result, "/tmp/l.json", session_handle="gs-1")
    assert '"status":"potential"' in block and " record " not in text


def test_without_recordable_skills_the_old_wrap_up_stays(tmp_path, monkeypatch):
    from common.triage import summary
    monkeypatch.setattr(nextrec, "available_skills", lambda: ())
    text = summary.render_triage_summary(_window_pack(tmp_path), ledger_path="/tmp/l.json")
    assert summary.RECORD_HINT not in text and " record " not in text


def test_recordable_skills_come_from_the_converters():
    got = nextrec.available_skills()
    assert "gaussdb-health" in got and set(got) <= set(nextrec_skills())


def nextrec_skills():
    from common.evidence import skillrec
    return skillrec.SKILLS


def test_on_topic_matches_readings_to_the_question():
    assert nextrec.on_topic("连接数到上限", "gaussdb-health", "Overview 连接使用率")
    assert not nextrec.on_topic("连接数到上限", "gaussdb-health", "Storage Usage 表空间 ts1")
    assert nextrec.on_topic("变慢了", "gaussdb-health", "DB Time LWLOCK 耗时占比")
    assert not nextrec.on_topic("变慢了", "gaussdb-health", "Connections 会话数")          # 「IO」不误配 connections
    assert nextrec.on_topic("内存涨满", "gaussdb-memanalyze", "时段内建立的连接 集中建立的连接")


def test_record_commands_are_kept_or_dropped_as_whole_lines(tmp_path, monkeypatch):
    """台账路径很长、摘要要截时,record 命令按整行取舍:留下的每条都完整可执行,路径不太长时至少留第一条。"""
    from common.triage import summary
    monkeypatch.setattr(nextrec, "available_skills", lambda: ALL)
    result = _window_pack(tmp_path)
    script = "/opt/agent/skills/gaussdb-diagnose/scripts/diagnose.py"
    sugs = nextrec.suggestions(result.query_text, result.eval_window, ALL)
    for ledger, max_bytes, first_kept in [("/data/gdaa/evidence/" + "x" * 100 + "/l.json", 2048, True),
                                          ("/data/gdaa/evidence/" + "x" * 300 + "/l.json", 2048, False),
                                          ("/data/gdaa/evidence/" + "x" * 300 + "/l.json", 1600, False)]:
        full = {nextrec.command(s, "python3 " + script, ledger, "h") for s in sugs}
        out = summary.render_triage_stdout(result, ledger, session_handle="h", script_path=script, max_bytes=max_bytes)
        assert len(out.encode("utf-8")) <= max_bytes
        shown = [line for line in out.splitlines() if " record --" in line]
        assert all(line in full for line in shown), shown                       # 没有半截命令
        if first_kept:
            assert shown and shown[0] == nextrec.command(sugs[0], "python3 " + script, ledger, "h")


def test_record_suggestion_keeps_user_transaction_threshold():
    plan = nextrec.suggestions("昨天一整天是否有持续至少 10 分钟的事务？", WINDOW, ALL)
    args = next(s.skill_argv for s in plan if s.skill == nextrec.HEALTH)
    assert args[args.index("--xact-seconds") + 1] == "600"
    assert "--xact-seconds" not in str(nextrec.suggestions("最近 10 分钟数据库变慢", WINDOW, ALL))


def test_disparate_calls_need_a_plan_not_an_assumed_function_call():
    from types import SimpleNamespace as Item
    items = [Item(source="record:gaussdb-topsql", objects=[sid], metric=key, value=value, confirmed=True)
             for sid, cpu, calls in (("42", 98, 200), ("55", 35, 5000))
             for key, value in (("cpu_sec", cpu), ("calls", calls))]
    args = ("diagnose.py", "s", "/ledger", ["gaussdb-sqltune"])
    lines = nextrec.call_lines(items, items, *args)
    assert "不能" in lines[0] and lines[-1].endswith("-- gaussdb-sqltune 42")
    assert not nextrec.call_lines(items, items, *args[:-1], [])
    assert not nextrec.call_lines(items, items + [Item(source="record:gaussdb-sqltune", objects=["42"])], *args)
    items[-1].value = 210
    assert not nextrec.call_lines(items, items, *args)


def test_plan_hint_reaches_the_actual_span_record_hook(tmp_path):
    from types import SimpleNamespace
    from common.evidence import skillrec
    from common.skillrecord import topsql
    from common.triage import kb_requery

    raw = topsql.convert(dict(mode="span", by="time", window=dict(begin_ts="2026-04-04 09:00:00",
                                                                 end_ts="2026-04-04 09:30:00"),
                              rows=[dict(sql_id="42", calls=200, cpu_sec=100),
                                    dict(sql_id="55", calls=5000, cpu_sec=31)]))
    items = [skillrec._item(row, "gaussdb-topsql") for row in raw]
    assert items[0].source == "record:gaussdb-topsql span --by time"
    ledger = SimpleNamespace(items=items)
    hook = kb_requery.record_hook(tmp_path / "no-kb", entry="diagnose.py", ledger_path="/ledger",
                                  session_handle="session", available=nextrec.available_skills)
    _, lines = hook(ledger, items)
    assert any(line.endswith("-- gaussdb-sqltune 42") for line in lines)


def test_nested_query_name_is_extracted_before_text_truncation_without_exposing_arguments():
    from common.evidence import skillrec
    from common.skillrecord import topsql
    query = "SELECT k FROM org.bill WHERE note='fake.bad(42)' /* nope.hi( */ AND code=org.pick($1, 'secret')"
    raw = topsql.convert(dict(mode="span", by="time", window=dict(begin_ts="2026-04-04 09:00:00",
                                                                 end_ts="2026-04-04 09:30:00"),
                              rows=[dict(sql_id="42", calls=200, cpu_sec=100, query=query),
                                    dict(sql_id="55", calls=5000, cpu_sec=31, query="select filler()")]))
    items = [skillrec._item(row, "gaussdb-topsql") for row in raw]
    args = ("diagnose.py", "session", "/ledger")
    lines = nextrec.call_lines(items, items, *args, nextrec.available_skills())
    assert any(line.endswith("-- gaussdb-procinfo org.pick") for line in lines)
    assert not any("secret" in line or "fake." in line or "nope." in line for line in lines)
    assert not any("gaussdb-procinfo" in line for line in
                   nextrec.call_lines(items, items, *args, ["gaussdb-sqltune"]))

def test_a_windowed_cpu_spike_needs_statement_costs_even_when_app_is_known(tmp_path, monkeypatch):
    from dataclasses import replace
    from common.triage import summary
    monkeypatch.setattr(nextrec, "available_skills", lambda: ALL)
    pack = replace(_window_pack(tmp_path, spike="09:05"), query_text="上午 CPU 上升，查询变慢了，查下原因")
    path = "/data/evidence/" + "b" * 48 + ".json"
    text, block = summary.triage_stdout_parts(pack, path, session_handle="demo",
                                             script_path="/opt/agent/skills/gaussdb-diagnose/scripts/diagnose.py")
    assert text.count(" -- gaussdb-topsql ") == 1 and "09:00" in text
    assert summary.first_read(pack)[0] == nextrec.TOPSQL
    assert summary.first_read(replace(pack, query_text="查看数据库状态")) == ()
    assert '"status":"potential"' in block and text.endswith(block)
    assert len(text.encode()) <= summary.stdout_budget(pack)
    monkeypatch.setattr(nextrec, "available_skills", lambda: ())
    assert " -- gaussdb-topsql " not in summary.render_triage_stdout(pack, path)
    assert summary.first_read(pack) == ()

def test_xid_page_error_reads_vacuum_in_current_scope_only(tmp_path, monkeypatch):
    from dataclasses import replace
    from common.triage import summary

    monkeypatch.setattr(nextrec, "available_skills", lambda: ("gaussdb-vacuum",))
    pack = replace(_window_pack(tmp_path, spike="09:05"), evidence=(),
                   query_text="建表失败 Can't fit xid into page")
    assert not summary.first_read(pack)
    current = replace(pack, eval_window={})
    assert summary.first_read(current) == ("gaussdb-vacuum",)
    assert not summary.first_read(replace(current, query_text="建表权限不足"))
    monkeypatch.setattr(nextrec, "available_skills", lambda: ())
    assert not summary.first_read(current)
