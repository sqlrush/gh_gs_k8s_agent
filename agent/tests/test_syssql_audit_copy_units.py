"""审计日志查询与 COPY 排除出榜单(2026-12-01 v1.5.5,现场 12-01 新反馈第 2、4 项)。

第 2 项:现场多套库慢 SQL 榜第一是审计平台查审计日志(pg_query_audit,平均 1.6 秒、183 次、累计 299 秒,一次返回
  300 多万行)。原先 `FROM pg_query_audit(now() - interval '1 day', now())` 被判成业务(参数里多了个 now()),
  带 where 的另一种写法判成系统,前后不一致。现在:审计函数调用一律非业务,类别「审计日志查询」;合计耗时占本榜
  涵盖总耗时 ≥10% 且 ≥10 秒时,末尾那行之外单独一句(要转告用户),JSON 同样给。
第 4 项:Top SQL 里多条 `COPY (select REGEXP_REPLACE(t.OPERATION_NO, …), t.INST_NUM, …) …` 是 DRS 同步取数,
  调不了优。COPY(两个方向)一律非业务,类别「数据同步与导入导出(COPY)」。
`select * from 包.过程(…)`、`CALL 包.过程(…)` 仍是业务。
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
for _d in ("gaussdb-slowsql", "gaussdb-topsql"):
    sys.path.insert(0, str(_ROOT / "skills" / _d / "scripts"))
for _m in ("slowsql", "topsql", "delta", "span", "render", "waits"):
    sys.modules.pop(_m, None)

import slowsql  # noqa: E402
import topsql  # noqa: E402
from common import syssql  # noqa: E402
from common.syssql import KIND_AUDIT, KIND_COPY, KIND_KERNEL, SYSTEM, USER  # noqa: E402


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))


# ---------------------------------------------------------------- 判定

# 现场照片里的 COPY 形态(dbe_perf.statement 里是归一化文本,常量是 ?;榜上截到 80 / 180 字)
_COPY_DRS = ("COPY (select REGEXP_REPLACE(t.OPERATION_NO, ?, ?, ?), t.INST_NUM, REGEXP_REPLACE(t.CUST_NAME, ?, ?, ?), "
             "t.TRAN_DATE from ods_core.t_loan_operation t where t.TRAN_DATE >= ?) TO STDOUT")


@pytest.mark.parametrize("sql", [
    _COPY_DRS,
    _COPY_DRS[:80],                                                        # topsql 截到 80 字
    _COPY_DRS[:180],                                                       # slowsql 截到 180 字
    "copy (select t.INST_NUM, t.ACCT_NO from ods_core.t_acct t) to stdout with (format csv, delimiter ?)",
    "COPY ods_core.t_loan_operation (operation_no, inst_num) FROM STDIN WITH (FORMAT csv)",
    'COPY "ODS_CORE"."T_LOAN" FROM STDIN',
    "copy ods_core.t_acct to ?",
    "/* DRS sync */ COPY (select * from ods_core.t_acct) TO STDOUT",
    "-- drs\ncopy ods_core.t_acct from stdin",
])
def test_copy_in_both_directions_is_data_sync_not_business(sql):
    assert syssql.judge(sql) == (SYSTEM, KIND_COPY)
    assert syssql.judge(sql, complete=False) == (SYSTEM, KIND_COPY), "看开头就认,截断也认得"


_AUDIT_NOW = "SELECT * FROM pg_query_audit(now()-interval '1 day', now())"
_AUDIT_WHERE = "select * from pg_query_audit(?, ?) where type = ? and result = ?"


@pytest.mark.parametrize("sql", [
    _AUDIT_NOW,                                                            # 原先判成业务的那种
    "SELECT * FROM pg_query_audit(now() - interval ?, now())",             # 归一化后
    _AUDIT_WHERE,                                                          # 原先判成系统的那种
    "select time, type, result, username, object_name from pg_query_audit(?, ?) where username = ? order by time desc",
    "SELECT * FROM pg_catalog.pg_query_audit(?, ?, ?)",
    "select count(*) from pgxc_query_audit(?, ?)",
    "SELECT pg_delete_audit(?, ?)",
    "insert into ods_audit.audit_bak select * from pg_query_audit(?, ?)",  # 一律:同一句里有别的表也算
    "select * from gs_query_audit_ex(?, ?)",                               # pg_ / gs_ / pgxc_ 开头、名字带 audit
])
def test_audit_function_calls_are_audit_log_queries(sql):
    assert syssql.judge(sql) == (SYSTEM, KIND_AUDIT)


def test_the_two_audit_spellings_now_agree():
    assert syssql.judge(_AUDIT_NOW) == syssql.judge(_AUDIT_WHERE) == (SYSTEM, KIND_AUDIT)


def test_a_cut_audit_query_is_recognised_from_what_shows():
    assert syssql.judge("SELECT time, type, result, username, database, client_conninfo FROM pg_query_audit(",
                        complete=False) == (SYSTEM, KIND_AUDIT)


@pytest.mark.parametrize("sql", [
    "select * from pkg_acct.p_settle(?, ?)",                               # 包.过程:业务
    "CALL pkg_acct.p_settle(?)",
    "call fl.batch_post(?, ?)",
    "select * from p_settle(?)",                                           # 不带 schema 的业务函数
    "select 'pg_query_audit(1)' as tag from fl.orders",                    # 字符串里的不算
    "select * from pg_sleep(5)",                                           # pg_sleep 是业务在等
    "select * from fl.orders o join pg_stat_get_activity(null) a on a.pid = o.pid",   # 看得到业务表
    "INSERT INTO fl.orders (id, amt) VALUES (?, ?)",
])
def test_business_statements_stay_on_the_list(sql):
    assert syssql.judge(sql) == (USER, "")


@pytest.mark.parametrize("sql", [
    "select * from pg_stat_get_activity(now()::text::int)",
    "select pid, query from pg_stat_get_activity(null) where state = ?",
    "SELECT * FROM generate_wdr_report(?, ?, ?, ?, ?)",
])
def test_kernel_table_functions_in_from_are_system_objects(sql):
    """一般化:FROM 里的内核表函数按系统对象算,参数里有 now() 之类的普通函数不影响。"""
    assert syssql.judge(sql) == (SYSTEM, KIND_KERNEL)


@pytest.mark.parametrize("name,hit", [
    ("pg_query_audit", True), ("PG_CATALOG.PG_QUERY_AUDIT", True), ("pg_delete_audit", True),
    ("pgxc_query_audit", True), ("gs_audit_whatever", True),
    ("audit_log", False), ("fl.audit_query", False), ("pg_stat_activity", False),
])
def test_is_audit_function(name, hit):
    assert syssql.is_audit_function(name) is hit


# ---------------------------------------------------------------- 排除、计入末尾那行、审计那一句

def _screen(rows, **kw):
    return syssql.screen(rows, sql_id=lambda r: r[0], text=lambda r: r[1], seconds=lambda r: r[2], **kw)


_FIELD = [("1", _AUDIT_NOW, 299.0),                                       # 现场:平均 1.6 秒 × 183 次 ≈ 299 秒
          ("2", "UPDATE fl.acct SET bal = bal - ? WHERE id = ?", 300.0),
          ("3", _COPY_DRS[:80], 50.0),
          ("4", "SELECT * FROM fl.orders WHERE cust_id = ?", 100.0)]


def test_audit_and_copy_are_counted_in_the_footer_and_the_kinds():
    s = _screen(_FIELD)
    assert [r[0] for r in s.kept] == ["2", "4"]
    assert s.kinds == {KIND_AUDIT: 1, KIND_COPY: 1}
    assert s.footer() == "另有 2 条系统 SQL 未列入(合计 349 秒)"


def test_a_heavy_audit_load_gets_its_own_sentence_after_the_footer():
    s = _screen(_FIELD)
    assert s.audit_seconds == pytest.approx(299.0) and s.covered_seconds == pytest.approx(749.0)
    assert s.audit_note() == ("其中审计日志查询(pg_query_audit)1 条、合计 299 秒,占本榜涵盖总耗时 40%:"
                              "这是审计平台在查审计日志,占用资源较多,可请审计平台缩小查询时间范围、降低频率。")
    assert s.tail_lines() == [s.note(), s.audit_note()], "末尾那行之外单独一句,各占一行"
    audit = s.as_dict()["audit"]
    assert audit["count"] == 1 and audit["seconds"] == 299.0 and audit["functions"] == ["pg_query_audit"]
    assert audit["share"] == pytest.approx(0.3992, abs=1e-4) and audit["note"] == s.audit_note()


def test_a_light_audit_load_says_nothing_beyond_the_footer():
    """占比不到 10%:只计入末尾那行,不单独说。"""
    rows = [("1", _AUDIT_WHERE, 20.0), ("2", "SELECT * FROM fl.a", 500.0)]
    s = _screen(rows)
    assert s.audit_count == 1 and s.audit_note() == "" and s.as_dict()["audit"]["note"] == ""
    assert s.tail_lines() == [s.note()]


def test_a_tiny_audit_load_on_an_idle_list_says_nothing():
    """占比够但合计不到 10 秒(近乎空闲):不值得请审计平台改什么。"""
    s = _screen([("1", _AUDIT_WHERE, 2.0), ("2", "SELECT * FROM fl.a", 3.0)])
    assert s.audit_share() > syssql.AUDIT_NOTE_SHARE and s.audit_note() == ""


def test_the_basis_can_be_the_window_db_time():
    s = _screen(_FIELD)
    assert "占窗口 DB time 3%" not in s.audit_note(10000.0, "窗口 DB time"), "299 / 10000 不到 10%,不说"
    assert s.audit_note(1000.0, "窗口 DB time").startswith("其中审计日志查询(pg_query_audit)1 条、合计 299 秒,占窗口 DB time 30%")


def test_only_deleting_audit_logs_is_worded_as_cleanup():
    s = _screen([("1", "SELECT pg_delete_audit(?, ?)", 60.0), ("2", "SELECT * FROM fl.a", 60.0)])
    assert "在清理审计日志" in s.audit_note() and "pg_delete_audit" in s.audit_note()


# ---------------------------------------------------------------- 渲染:慢 SQL / Top SQL

class _SlowRunner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, script, values=None):
        if script == "slowsql.slow_sql":
            return self.rows[: values["limit"]]
        return []


def _slow(sid, query, total):
    return {"unique_sql_id": sid, "query": query, "calls": "183", "avg_ms": "1634", "total_sec": str(total),
            "cpu_sec": "1.0", "rows": "3000000"}


def _slow_main(monkeypatch, argv):
    rows = [_slow(s, q, t) for s, q, t in _FIELD]
    monkeypatch.setattr(slowsql.access, "for_conn", lambda conn, timeout=None: _SlowRunner(rows))
    monkeypatch.setattr(slowsql.cli, "apply_session_arg", lambda args: None)
    return slowsql.main(argv)


def test_slowsql_markdown_has_the_footer_then_the_audit_sentence(monkeypatch, capsys):
    assert _slow_main(monkeypatch, ["-c", "x"]) == 0
    out = capsys.readouterr().out
    assert "pg_query_audit" not in out.split("> 另有")[0], "审计查询不上榜"
    assert "COPY" not in out.split("> 另有")[0], "COPY 不上榜"
    foot = out.index("> 另有 2 条系统 SQL 未列入(合计 349 秒)。")
    assert out.index("| SQL_ID |") < foot < out.index("> 其中审计日志查询(pg_query_audit)1 条、合计 299 秒")


def test_slowsql_json_keeps_the_audit_sentence_on_stderr(monkeypatch, capsys):
    assert _slow_main(monkeypatch, ["-c", "x", "--format", "json"]) == 0
    cap = capsys.readouterr()
    assert [r["sql_id"] for r in json.loads(cap.out)] == ["2", "4"]
    assert cap.err.splitlines() == ["另有 2 条系统 SQL 未列入(合计 349 秒)。",
                                    cap.err.splitlines()[1]] and cap.err.splitlines()[1].startswith("其中审计日志查询")


def test_topsql_tail_and_archive_carry_the_audit_sentence(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))

    class R:
        def run(self, script, values=None):
            if script == "topsql.top_sql":
                return [{"unique_sql_id": s, "query": q, "calls": "1", "total_sec": str(t), "avg_ms": "1", "rows": "1"}
                        for s, q, t in sorted(_FIELD, key=lambda x: -x[2])][: values["limit"]]
            return []

    monkeypatch.setattr(topsql.access, "for_conn", lambda conn, timeout=None: R())
    monkeypatch.setattr(topsql.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(topsql.common.config, "resolved_name", lambda c: "x")
    assert topsql.main(["-c", "x", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    # 按耗时取前 2 条:UPDATE(300)、SELECT(100)上榜;Top SQL 榜满后把取到的其余行也数完(1.6.1 r2 count_all),
    # 审计(299)与排在后面的 COPY(50)都算进「另有 N 条」,条数不随 --limit 变
    assert out.index("> 取到的前 4 条里另有 2 条系统 SQL 未列入(合计 349 秒)") < out.index("> 其中审计日志查询(pg_query_audit)")
    saved = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.rglob("*.json")]
    audits = [d["system_sql"]["audit"] for d in saved if isinstance(d, dict) and d.get("system_sql")]
    assert audits and audits[0]["note"].startswith("其中审计日志查询") and audits[0]["count"] == 1
