"""common/proc_runtime.py:存储过程的运行时线索(此刻在执行它的会话、过程里各条语句的累计耗时)。

起因:procinfo / proctune 的「## Runtime Attribution」原来只写「需运维开启嵌套语句统计才能取到;当前按纯静态分析」,
可过程里的语句在语句统计里本来就各有一行,会话快照里也看得到谁在 CALL 这个过程。查过程本身拿不到
「此刻有两个会话在跑同一过程、同一入参」这条最直接的线索,只能回到锁、健康检查去拼。
"""
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import proc_runtime as pr  # noqa: E402
from common import proc_runtime_md as md  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402

BODY = """
DECLARE
  v_cnt int;  -- 计数
BEGIN
  SELECT count(*) INTO v_cnt FROM app.t_order WHERE order_date = p_date;
  FOR r IN SELECT id, amt FROM app.t_order WHERE order_date = p_date LOOP
    UPDATE app.t_ctl SET seq = seq + 1 WHERE ctl_key = 'K1';
    /* 写日志 */
    INSERT INTO app.t_log(id, amt, note) VALUES (r.id, r.amt, 'done');
  END LOOP;
END;
"""
PAT = pr.call_pattern("app", "", "p_job")


def _stmt(sql_id, query, total="10.0"):
    return {"unique_sql_id": sql_id, "query": query, "calls": "5", "total_sec": total, "avg_ms": "2.0"}


def _ses(pid, sid, query, query_sec=100, xact_sec=1, block="0"):
    return {"pid": pid, "sessionid": sid, "usename": "u", "app_name": "a", "state": "active", "query_sec": query_sec,
            "xact_sec": xact_sec, "wait_status": "", "wait_event": "", "block_sessionid": block, "query_sample": query}


class Runner:
    def __init__(self, sessions=None, statements=None):
        self.data = {pr.SESSIONS_SCRIPT: sessions, pr.STATEMENTS_SCRIPT: statements}
        self.calls = []

    def run(self, script, params=None):
        self.calls.append((script, dict(params or {})))
        rows = self.data[script]
        if isinstance(rows, Exception):
            raise rows
        return rows


def test_tokens_drop_comments_and_generalize_values():
    toks = [t for t, _ in pr.tokens("UPDATE \"App\".T -- x\nSET a = 'q''s', b = 3 /* y */ WHERE c = $2")]
    assert toks == ["update", "app.t", "set", "a", "=", "'", ",", "b", "=", "#", "where", "c", "=", "$"]


def test_statements_in_the_body_match_their_normalized_form():
    body = pr.tokens(BODY)
    line = lambda q: pr.match_line(*pr._stmt_words(q)[:1], body, pr._stmt_words(q)[1])  # noqa: E731
    assert line("SELECT count(*) FROM app.t_order WHERE order_date = $1") == 5      # SELECT … INTO 去掉了 INTO
    assert line("SELECT id, amt FROM app.t_order WHERE order_date = $1") == 6
    assert line("UPDATE app.t_ctl SET seq = seq + ? WHERE ctl_key = ?") == 7         # 常量在统计里是 ?
    assert line("INSERT INTO t_log(id, amt, note) VALUES ($1, $2, ?)") == 9          # 一边带模式名一边不带
    assert line("SELECT * FROM app.t_other WHERE x = $1") is None
    assert line("UPDATE app.t_ctl SET seq = ?") is None                             # 只是源码里那条的前半截
    assert line("UPDATE app.t_ctl SET note = ? WHERE id = $1") is None              # 正文对不上
    assert line("COMMIT") is None                                                   # 太短的不认


def test_truncated_statement_prefix_ignores_the_half_cut_last_word():
    body = pr.tokens("BEGIN\n  INSERT INTO app.t_audit_log(id, amount_value, operator_name, created_timestamp_value)"
                     " VALUES (v_id, v_amt, v_op, now());\nEND;")
    full = "INSERT INTO app.t_audit_log(id, amount_value, operator_name, created_timestamp_value) VALUES ($1, $2, $3, now())"
    cut = full[:pr.QUERY_PREFIX_CHARS]
    assert cut.endswith("created_timestamp_v")                                  # 截在词中间
    words, complete = pr._stmt_words(cut)
    assert not complete and pr.match_line(words, body, complete) == 2
    assert pr.match_line([w for w, _ in pr.tokens(cut)], body) is None          # 不去掉半截词就对不上


def test_call_pattern_is_exact_and_package_aware():
    assert PAT.search("CALL app.p_job('2026-01-01')") and PAT.search('select "APP"."P_JOB"(1)')
    assert PAT.search("call p_job(1)")
    assert not PAT.search("CALL app.p_job2(1)") and not PAT.search("CALL app.xp_job(1)")
    pkg = pr.call_pattern("app", "pkg", "p_job")
    assert pkg.search("CALL app.pkg.p_job(1)") and not pkg.search("CALL app.p_job(1)")


def test_two_sessions_running_the_same_call_are_reported():
    rows = [_ses("11", "901", "CALL app.p_job('2026-01-01')", query_sec=2400, xact_sec=1),
            _ses("12", "902", "CALL app.p_job( '2026-01-01' )", query_sec=2100, block="901"),
            _ses("13", "903", "SELECT 1")]
    rt = pr.collect(Runner(sessions=rows, statements=[]), "app", "", "p_job", BODY)
    assert [c.pid for c in rt.calls] == ["11", "12"] and rt.calls[0].args == "('2026-01-01')"
    text = md.markdown(rt)
    assert "### 此刻在执行这个过程的会话(2 个)" in text and "同一过程此刻有 2 份在跑" in text
    assert "sessionid 902 正在等 sessionid 901" in text
    assert "2 份入参相同" in md.brief(rt)


def test_same_args_detection_normalizes_whitespace_inside_the_call():
    rows = [_ses("1", "1", "CALL app.p_job('d1',  2)"), _ses("2", "2", "CALL app.p_job('d1', 2)")]
    rt = pr.collect(Runner(sessions=rows, statements=[]), "app", "", "p_job", BODY)
    assert {c.args for c in rt.calls} == {"('d1', 2)"}


def test_statement_stats_split_call_rows_from_body_statements():
    stmts = [_stmt("100", "CALL app.p_job($1)", "900.0"),
             _stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "500.0"),
             _stmt("300", "SELECT * FROM app.t_other WHERE x = $1", "400.0")]
    runner = Runner(sessions=[], statements=stmts)
    rt = pr.collect(runner, "app", "", "p_job", BODY)
    assert [c.sql_id for c in rt.call_stats] == ["100"] and [(s.sql_id, s.line) for s in rt.stmts] == [("200", 9)]
    assert (pr.STATEMENTS_SCRIPT, {"order": pr.STATEMENT_ORDER, "limit": pr.STATEMENT_LIMIT}) in runner.calls
    text = md.markdown(rt)
    assert "| 9 | 200 |" in text and "自统计重置以来" in text and "此刻在执行这个过程的会话:没有" in text
    assert "累计值算在一起" in text                                                # 同样正文别处也在跑时的口径


def test_failures_are_reported_as_not_fetched_not_as_none():
    rt = pr.collect(Runner(sessions=QueryError("超时"), statements=QueryError("无权限")), "app", "", "p_job", BODY)
    text = md.markdown(rt)
    assert "这次没取到" in text and "不能据此说没有会话在跑" in text and "没取到语句统计" in text
    assert not re.search(r"track_stmt_stat_level", text)
    assert md.as_json(rt)["running_calls"] is None


def test_no_match_explains_both_possible_reasons():
    rt = pr.collect(Runner(sessions=[], statements=[_stmt("1", "SELECT * FROM x.y WHERE a = $1")]), "app", "", "p_job", BODY)
    text = md.markdown(rt)
    assert "前 1 条里没有对上" in text and "嵌套语句的统计口径" in text


def test_per_run_slowest_and_rows_that_exceed_the_call_itself_are_called_out():
    """累计总耗时会被循环里高频的短语句(或别处同样正文的执行)占住:单独点出单次平均最高的一条,
    并标出累计总耗时比过程本身还多的行(多半含别处的执行)。"""
    stmts = [_stmt("100", "CALL app.p_job($1)", "50.0"),
             {**_stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "900.0"), "avg_ms": "0.5"},
             {**_stmt("201", "INSERT INTO t_log(id, amt, note) VALUES ($1, $2, ?)", "800.0"), "avg_ms": "0.4"},
             {**_stmt("300", "UPDATE app.t_ctl SET seq = seq + ? WHERE ctl_key = ?", "40.0"), "avg_ms": "8000.0",
              "calls": "5"}]
    rt = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", BODY)
    assert md.slowest_per_run(rt).sql_id == "300" and [s.sql_id for s in md.beyond_call(rt)] == ["200", "201"]
    text = md.markdown(rt)
    assert "单次平均耗时最高的是源码第 7 行(SQL_ID 300" in text
    assert "源码第 9 行的累计总耗时超过了过程本身" in text                      # 两条都在第 9 行,行号只写一次
    brief = md.brief(rt)
    assert "单次平均最高的是源码第 7 行 SQL_ID 300" in brief and "累计总耗时最高的是第 9 行" in brief
    assert "第 9 行的累计总耗时超过过程本身" in brief
    plain = pr.collect(Runner(sessions=[], statements=stmts[:1] + stmts[3:]), "app", "", "p_job", BODY)
    assert md.beyond_call(plain) == [] and "累计总耗时最高" not in md.brief(plain)   # 只有一条时不重复写


def test_callees_name_the_user_routines_the_body_calls():
    """过程里调用的其他函数里的语句对不进本过程的源码:点出它们的名字,让模型对它们再查一次。"""
    body = """
DECLARE
  v_list app.t_num_list;
BEGIN
  INSERT INTO app.t_log (id, seq) VALUES (1, app.f_next_seq('K'));
  v_list.extend(1);
  dbms_output.put_line('x');
  PERFORM pg_catalog.now();
  SELECT * INTO r FROM app.f_rows(2);
  PERFORM app.f_next_seq('K');
  CALL app.p_job(3);
  PERFORM count(*) FROM app.t_log;
END;
"""
    assert pr.callees(body, "app", "", "p_job") == ("app.f_next_seq", "app.f_rows")
    stmts = [_stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "500.0")]
    rt = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", BODY + body)
    assert rt.callees == ("app.f_next_seq", "app.f_rows")
    assert "过程里调用了 `app.f_next_seq`、`app.f_rows`" in md.markdown(rt)
    assert md.as_json(rt)["callees"] == ["app.f_next_seq", "app.f_rows"]
    none = pr.collect(Runner(sessions=[], statements=[]), "app", "", "p_job", body)
    assert "过程里调用了 `app.f_next_seq`" in md.markdown(none)                  # 没对上语句时也点名


def test_fast_statements_point_at_execution_counts_and_running_calls_count_toward_the_call():
    """单次都很快时不点名「先看它」,改说耗时在执行次数上;此刻还在跑的几份,里面的语句已记进统计、
    CALL 那一行还没记,比「超过过程本身」时要把它们已执行的时间算上。"""
    stmts = [_stmt("100", "CALL app.p_job($1)", "100.0"),
             {**_stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "300.0"), "avg_ms": "0.6"},
             {**_stmt("300", "UPDATE app.t_ctl SET seq = seq + ? WHERE ctl_key = ?", "90.0"), "avg_ms": "0.2"}]
    running = [_ses("11", "901", "CALL app.p_job('d')", query_sec=250)]
    rt = pr.collect(Runner(sessions=running, statements=stmts), "app", "", "p_job", BODY)
    assert md.slow_statement(rt) is None and md.beyond_call(rt) == []              # 100 + 250 > 300
    text, brief = md.markdown(rt), md.brief(rt)
    assert "单次都不慢(平均最高 0.6 毫秒)" in text and "先看它" not in text
    assert "单次都不慢(平均最高 0.6 毫秒),耗时在执行次数上" in brief and "累计总耗时最高的是第 9 行" in brief
    idle = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", BODY)
    assert [s.sql_id for s in md.beyond_call(idle)] == ["200"]


def test_time_split_points_at_statements_that_mostly_wait():
    """语句统计里有 CPU 与数据 IO 时间:总耗时减去这两项(推算值,可能是锁等待)占一半以上的点名,
    并写明是推算、要用 gaussdb-lockwait 核实,免得被当成实测的锁等待占比。"""
    stmts = [{**_stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "100.0"),
              "cpu_sec": "6.0", "io_sec": "4.0"},
             {**_stmt("300", "UPDATE app.t_ctl SET seq = seq + ? WHERE ctl_key = ?", "50.0"),
              "cpu_sec": "45.0", "io_sec": "5.0"},
             {**_stmt("400", "SELECT count(*) FROM app.t_order WHERE order_date = $1", "0.5"),
              "cpu_sec": "0", "io_sec": "0"}]
    running = [{**_ses("11", "901", "CALL app.p_job('d')"), "client_ip": "192.0.2.9"}]
    rt = pr.collect(Runner(sessions=running, statements=stmts), "app", "", "p_job", BODY)
    assert rt.calls[0].client == "192.0.2.9" and "| 192.0.2.9 |" in md.markdown(rt)
    assert md.split_pct(rt.stmts[0]) == (6, 4, 90) and md.split_pct(rt.stmts[2]) is None   # 不到 1 秒不算占比
    assert [s.sql_id for s in md.wait_heavy(rt)] == ["200"]
    text = md.markdown(rt)
    assert "| 9 | 200 | 5 | 100.0 | 2.0 | 6 / 4 / 90 |" in text and "| 5 | 400 | 5 | 0.5 | 2.0 | - |" in text
    assert ("源码第 9 行(SQL_ID 200)有 90% 的时间花在等待上(不在 CPU、也不在数据 IO 上,总耗时减两项推算,"
            "不是实测的锁等待):可能在等锁,也可能是临时文件读写、网络或客户端等待") in text
    assert "用 gaussdb-lockwait 核实" in text and "锁等待占" not in text
    assert ("累计总耗时最高的是第 9 行 SQL_ID 200(总 100.0 秒、5 次),其中 90% 的时间花在等待上"
            "(不在 CPU / 数据 IO 上,推算值,可能在等锁,用 gaussdb-lockwait 核实)") in md.brief(rt)
    assert "锁等待占" not in md.brief(rt) and "这条语句里调用了" not in text            # 语句里没调别的函数
    busy = [{**stmts[1], "total_sec": "150.0", "cpu_sec": "140.0"}, stmts[0]]          # 累计最高的不是多在等待那条
    other = pr.collect(Runner(sessions=[], statements=busy), "app", "", "p_job", BODY)
    assert ("累计总耗时最高的是第 7 行 SQL_ID 300(总 150.0 秒、5 次);第 9 行 SQL_ID 200 有 90% 的时间花在等待上"
            "(不在 CPU / 数据 IO 上,推算值") in md.brief(other)


def test_wait_heavy_statement_names_the_routine_it_calls_inside():
    """多在等待的语句里又调用了过程外的函数(如 INSERT … VALUES 里调函数取值):函数里面语句的执行与等待也记在这条语句头上,
    点出函数名,让人对它再查源码,不只盯着这条语句本身的表和约束。"""
    body = """
BEGIN
  FOR r IN SELECT id FROM app.t_order WHERE order_date = p_date LOOP
    x := 1; INSERT INTO app.t_log(id, seq)
      VALUES (r.id, app.f_next_seq('K'));
    PERFORM app.f_rows(2);
  END LOOP;
END;
"""
    names = pr.callees(body, "app", "", "p_job")
    toks = pr.tokens(body)
    assert names == ("app.f_next_seq", "app.f_rows")
    assert pr.callees_in_statement(toks, 4, names, "insert") == ("app.f_next_seq",)    # 同一行前面的语句不算
    assert pr.callees_in_statement(toks, 4, names) == ()                              # 不给首词时从行首数,到「;」为止
    assert pr.callees_in_statement(toks, 3, names, "select") == ()                     # FOR … LOOP 到 LOOP 为止
    stmts = [{**_stmt("200", "INSERT INTO app.t_log(id, seq) VALUES ($1, app.f_next_seq(?))", "100.0"),
              "cpu_sec": "6.0", "io_sec": "4.0"}]
    rt = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", body)
    assert rt.stmt_callees == ((4, ("app.f_next_seq",)),)
    text, brief = md.markdown(rt), md.brief(rt)
    assert "源码第 4 行(SQL_ID 200)有 90% 的时间花在等待上" in text
    assert "这条语句里调用了 `app.f_next_seq`:函数里面语句的执行与等待也算在这条语句的耗时里" in text
    assert "对它再跑一次本技能看源码,对上是哪一种" in text
    assert all(k in text for k in ("每次更新同一行", "热点块", "慢查询", "调外部接口或休眠"))   # 并列几种,不只举一种
    assert "过程里调用了 `app.f_next_seq`、`app.f_rows`(第 4 行那条语句里调用了 `app.f_next_seq`)" in text
    assert ",其中 90% 的时间花在等待上(不在 CPU / 数据 IO 上,推算值,可能在等锁,用 gaussdb-lockwait 核实)" in brief
    assert brief.rstrip().endswith(",含语句里调用的 `app.f_next_seq` 里面的执行与等待。")
    assert md.as_json(rt)["statement_callees"] == [{"line": 4, "callees": ["app.f_next_seq"]}]
    plain = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", BODY)
    assert plain.stmt_callees == () and md.as_json(plain)["statement_callees"] == []


def test_wait_share_ignores_rows_that_mostly_come_from_elsewhere():
    """累计总耗时比过程本身还多的行,多半是别处同样正文的执行:它的等待占比不算到本过程头上。"""
    stmts = [_stmt("100", "CALL app.p_job($1)", "10.0"),
             {**_stmt("200", "INSERT INTO app.t_log(id, amt, note) VALUES ($1, $2, ?)", "100.0"),
              "cpu_sec": "6.0", "io_sec": "4.0"}]
    rt = pr.collect(Runner(sessions=[], statements=stmts), "app", "", "p_job", BODY)
    assert [s.sql_id for s in md.beyond_call(rt)] == ["200"] and md.wait_heavy(rt) == []
    assert "可能在等锁" not in md.brief(rt) and "| 6 / 4 / 90 |" in md.markdown(rt)


def test_source_listing_numbers_lines_the_same_way_as_the_statement_table():
    """源码清单逐行带行号:模型不用自己数行。口径与语句统计对上的源码行(proc_runtime.tokens)一致。"""
    body = "\nBEGIN\n  UPDATE app.t SET v = 1 WHERE k = 1;\n\n" + "  NULL;\n" * 8 + "  COMMIT;\nEND"
    lines = md.numbered_source(body).split("\n")
    upd = [line for tok, line in pr.tokens(body) if tok.lower() == "update"]
    assert upd == [3] and lines[2] == " 3 |   UPDATE app.t SET v = 1 WHERE k = 1;"
    assert lines[0] == " 1 |" and lines[-1] == "14 | END" and len(lines) == 14
    assert md.numbered_source("") == "" and md.numbered_source("  \n") == "  \n"
    assert "行号" in md.LINE_NO_NOTE and "去掉行号" in md.LINE_NO_NOTE
