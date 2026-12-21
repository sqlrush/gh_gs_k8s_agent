"""L0 · 匹配黄金集(common/wl/match.py):「要什么 + 草稿」→ 期望的首选条目与结论。

清单:本行样例(测试方案 2.1)、宽口径条目(adhoc)、我方技能自用条目、陷阱与执行计划条目,用 catalog.build 建索引。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, settings  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402


def _op(i, name, body, params=(), kind="SQL"):
    return Operation(id=i, name=name, cmd_type=kind, cmd=body,
                     params=tuple(OperationParam(n, t, True, d) for n, t, d in params))


OPS = [
    _op("527", "查看慢 sql", "SELECT pid, usename, state, query_start, query FROM pg_stat_activity "
        "WHERE state <> 'idle' AND now() - query_start > interval '{{threshold_seconds}} seconds'",
        [("threshold_seconds", "Integer", "运行秒数阈值")]),
    _op("56", "查看数据库相关信息 1", "SELECT datname, encoding, datcollate, datconnlimit FROM pg_database"),
    _op("57", "查看数据库相关信息 1", "SELECT datname, pg_database_size(datname) AS size_bytes FROM pg_database"),
    _op("601", "查看备库冲突", "SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, "
        "confl_deadlock FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'", [("db_name", "String", "库名")]),
    _op("602", "查看时段等待事件", "SELECT event, count(*) AS samples FROM gs_asp WHERE sample_time BETWEEN "
        "'{{begin_time}}' AND '{{end_time}}' GROUP BY event", [("begin_time", "DateTime", ""), ("end_time", "DateTime", "")]),
    _op("603", "查看表级 IO", "SELECT * FROM pg_statio_user_tables"),
    _op("605", "查看函数调用统计", "SELECT schemaname, funcname, calls, total_time FROM pg_stat_user_functions "
        "WHERE schemaname = '{{schema}}'", [("dbName", "String", ""), ("schema", "String", "模式名")]),
    _op("701", "巡检采集脚本", "print(1)", kind="PYTHON"),
    _op("9001", "终止会话", "SELECT pg_terminate_backend({{pid}})", [("pid", "Integer", "")]),
    _op("9002", "重置统计", "SELECT pg_stat_reset()"),
    _op("9007", "自定义函数", "SELECT app_admin.fix_data({{id}})", [("id", "Integer", "")]),
    _op("9009", "执行计划", "EXPLAIN {{sql}}", [("sql", "String", "")]),
    _op("801", "adhoc.activity", "SELECT * FROM pg_stat_activity LIMIT {{limit}}", [("limit", "Integer", "行数上限")]),
    _op("802", "adhoc.locks", "SELECT * FROM pg_locks LIMIT {{limit}}", [("limit", "Integer", "行数上限")]),
    _op("803", "adhoc.settings", "SELECT name, setting, unit, source FROM pg_settings"),
    _op("804", "adhoc.replication", "SELECT * FROM pg_stat_replication"),
    _op("805", "adhoc.user_tables", "SELECT * FROM pg_stat_user_tables LIMIT {{limit}}",
        [("dbName", "String", ""), ("limit", "Integer", "")]),
    _op("1", "health.bgwriter", "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter;"),
    _op("2", "session.by_user", "select pid, usename, state, application_name from pg_stat_activity "
        "where usename = '{{username}}';", [("username", "String", "")]),
]
LOCAL = {
    "health.bgwriter": LocalDef("health.bgwriter", OPS[-2].cmd, "health", "检查点统计"),
    "session.by_user": LocalDef("session.by_user", OPS[-1].cmd, "session", "按用户列会话"),
    "adhoc.activity": LocalDef("adhoc.activity", OPS[12].cmd, "adhoc", "会话视图全量"),
    "adhoc.locks": LocalDef("adhoc.locks", OPS[13].cmd, "adhoc", "锁视图全量"),
    "adhoc.settings": LocalDef("adhoc.settings", OPS[14].cmd, "adhoc", "参数全量"),
    "adhoc.replication": LocalDef("adhoc.replication", OPS[15].cmd, "adhoc", "复制状态"),
    "adhoc.user_tables": LocalDef("adhoc.user_tables", OPS[16].cmd, "adhoc", "表统计"),
}
OWNERS = {"health.bgwriter": "gaussdb-health"}
CATALOG = cat.build(OPS, settings.load({}), local=LOCAL, owners=OWNERS)

D, S, P, U, N = match.DIRECT, match.SUPERSET, match.PARTIAL, match.USE_SKILL, match.NOT_RUNNABLE

GOLDEN = [
    ("备库冲突", "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = 'orders'",
     "601", D),
    ("备库冲突全部列", "SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock "
     "FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'", "601", D),
    ("快照冲突", "SELECT confl_snapshot FROM pg_stat_database_conflicts WHERE datname = 'x'", "601", D),
    ("各库冲突排序", "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = 'a' "
     "ORDER BY confl_snapshot DESC", "601", S),
    ("库编码", "SELECT datname, encoding FROM pg_database", "56", D),
    ("库连接上限", "SELECT datname, datconnlimit FROM pg_database WHERE datconnlimit > 0", "56", S),
    ("库大小", "SELECT datname, size_bytes FROM pg_database", "57", D),
    ("最大的库", "SELECT datname, size_bytes FROM pg_database ORDER BY size_bytes DESC LIMIT 1", "57", S),
    ("读盘最多的表", "SELECT relname, heap_blks_read FROM pg_statio_user_tables ORDER BY heap_blks_read DESC", "603", S),
    ("某表 IO", "SELECT * FROM pg_statio_user_tables WHERE relname = 't_order'", "603", S),
    ("表 IO 全量", "SELECT * FROM pg_statio_user_tables", "603", D),
    ("运行很久的会话", "SELECT pid, state, query_start FROM pg_stat_activity WHERE state <> 'idle'", "801", S),
    ("空闲事务按应用分组", "SELECT application_name, count(*) FROM pg_stat_activity WHERE state = 'idle in transaction' "
     "GROUP BY application_name", "801", S),
    ("锁等待", "SELECT pid, mode, granted FROM pg_locks WHERE NOT granted", "802", S),
    ("锁全量", "SELECT * FROM pg_locks LIMIT 100", "802", D),
    ("参数来源", "SELECT name, setting, source FROM pg_settings WHERE source <> 'default'", "803", S),
    ("参数值", "SELECT name, setting FROM pg_settings", "803", D),
    ("复制状态", "SELECT application_name, state, sync_state FROM pg_stat_replication", "804", D),
    ("复制延迟", "SELECT application_name, replay_lsn FROM pg_stat_replication WHERE state = 'streaming'", "804", S),
    ("死元组", "SELECT relname, n_dead_tup FROM pg_stat_user_tables ORDER BY n_dead_tup DESC", "805", S),
    ("函数调用", "SELECT funcname, calls FROM pg_stat_user_functions WHERE schemaname = 'app'", "605", D),
    ("函数耗时排序", "SELECT funcname, total_time FROM pg_stat_user_functions WHERE schemaname = 'app' "
     "ORDER BY total_time DESC", "605", S),
    ("时段等待", "SELECT event, count(*) AS samples FROM gs_asp WHERE sample_time BETWEEN '2026-12-16 10:00:00' AND "
     "'2026-12-16 11:00:00' GROUP BY event", "602", D),
    ("检查点", "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter", "1", U),
    ("检查点次数", "SELECT checkpoints_req FROM pg_stat_bgwriter", "1", U),
    ("终止会话", "SELECT pg_terminate_backend(123)", "9001", N),
    ("重置统计", "SELECT pg_stat_reset()", "9002", N),
    ("修数据", "SELECT app_admin.fix_data(1)", "9007", N),
    ("冲突缺列", "SELECT datname, confl_snapshot, numbackends FROM pg_stat_database_conflicts WHERE datname = 'a'",
     "601", P),
    ("各库冲突", "SELECT datname, confl_lock FROM pg_stat_database_conflicts", "601", D),
    ("某段时间等待", "SELECT event, count(*) AS samples FROM gs_asp GROUP BY event", "602", D),
    ("某用户会话", "SELECT pid, state FROM pg_stat_activity WHERE usename = 'app'", "2", D),
    ("锁模式统计", "SELECT mode, count(*) FROM pg_locks GROUP BY mode", "802", S),
    ("最大连接数参数", "SELECT setting FROM pg_settings WHERE name = 'max_connections'", "803", S),
    ("同步状态", "SELECT application_name, sync_state FROM pg_catalog.pg_stat_replication", "804", D),
    ("会话视图同义", "SELECT pid, state FROM dbe_perf.session_stat_activity", "801", D),
    ("检查点次数同义", "SELECT checkpoints_timed FROM dbe_perf.bgwriter_stat", "1", U),
    ("复制缺时间", "SELECT application_name, reply_time_x FROM pg_stat_replication_x", None, None),
    ("账号连接上限", "SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = 'app_user'", None, None),
    ("审计记录", "SELECT time, type, result FROM pg_query_audit('2026-12-16 00:00:00', '2026-12-16 01:00:00')", None, None),
]


@pytest.mark.parametrize("need,draft,top,verdict", GOLDEN, ids=[g[0] for g in GOLDEN])
def test_golden(need, draft, top, verdict):
    _d, cands = match.search(CATALOG.entries, need, draft)
    if top is None:
        assert not cands or cands[0].verdict in (P, N) or cands[0].score < 0.5, [c.to_dict() for c in cands[:2]]
        return
    assert cands, need
    assert cands[0].entry.id == top, [(c.entry.id, c.verdict, c.score) for c in cands[:3]]
    assert cands[0].verdict == verdict


@pytest.mark.parametrize("need,top", [
    ("备库查询被取消 冲突", "601"), ("库大小", "57"), ("会话 活动", "801"), ("锁", "802"), ("检查点", "1"),
    ("函数调用统计", "605"), ("表级 IO", "603"), ("参数", "803"),
])
def test_keyword_only(need, top):
    _d, cands = match.search(CATALOG.entries, need, "")
    assert cands and top in [c.entry.id for c in cands[:3]], [(c.entry.id, c.score) for c in cands[:5]]
    hit = next(c for c in cands if c.entry.id == top)
    assert hit.verdict in (D, S, U) and (hit.reason or hit.verdict in (D, U))     # 按现象找到相关视图时可以是直接可用


def test_unparseable_draft_falls_back_to_keywords():
    _d, cands = match.search(CATALOG.entries, "备库冲突", "SELECT datname, confl_lock FROM pg_stat_database_conflicts W'")
    assert cands and cands[0].entry.id == "601" and ("关键词" in cands[0].reason or cands[0].covered)   # 或按现象配上


def test_superset_hint_runs_on_t():
    _d, cands = match.search(CATALOG.entries, "读盘最多",
                             "SELECT relname, heap_blks_read FROM pg_statio_user_tables ORDER BY heap_blks_read DESC")
    assert cands[0].local_sql_hint == "SELECT relname, heap_blks_read FROM t ORDER BY heap_blks_read DESC"


def test_hint_drops_conditions_already_bound_by_params():
    _d, cands = match.search(CATALOG.entries, "冲突排序", GOLDEN[3][1])
    assert "WHERE" not in cands[0].local_sql_hint and "ORDER BY confl_snapshot DESC" in cands[0].local_sql_hint


def test_hint_marks_pg_only_syntax():
    _d, cands = match.search(CATALOG.entries, "久的会话", "SELECT pid FROM pg_stat_activity WHERE now() - query_start "
                             "> interval '5 minutes'")
    top = cands[0]
    assert top.entry.id == "801" and "SQLite 不支持" in top.local_sql_hint


def test_duplicate_names_both_candidates():
    _d, cands = match.search(CATALOG.entries, "查看数据库相关信息", "", top=10)
    assert {"56", "57"} <= {c.entry.id for c in cands}


def test_to_dict_has_no_body():
    _d, cands = match.search(CATALOG.entries, "备库冲突", GOLDEN[0][1])
    text = repr([c.to_dict() for c in cands])
    assert "confl_deadlock FROM" not in text and "WHERE datname" not in text


def test_top_is_capped():
    _d, cands = match.search(CATALOG.entries, "pg stat activity locks settings database", "", top=50)
    assert len(cands) <= match.MAX_TOP


def test_search_does_not_modify_entries():
    before = list(CATALOG.entries)
    match.search(CATALOG.entries, "x", "SELECT 1")
    assert list(CATALOG.entries) == before


def _without_bodies():
    """清单不带正文:我方 / 宽口径条目有本地正文,本行条目正文未知。"""
    ops = [Operation(o.id, o.name, o.cmd_type, o.cmd if o.name in LOCAL else None, params=o.params) for o in OPS]
    return cat.build(ops, settings.load({}), local=LOCAL, owners=OWNERS)


@pytest.mark.parametrize("need,draft,sid", [
    ("备库查询被取消的冲突类型", GOLDEN[0][1], "601"),
    ("数据库相关信息里的库大小", "SELECT datname, size_bytes FROM pg_database", "57"),   # 正文未知时只能靠名称
    ("函数调用统计", "SELECT funcname, calls FROM pg_stat_user_functions WHERE schemaname = 'app'", "605"),
])
def test_unknown_body_entries_still_listed_with_reason(need, draft, sid):
    """设计 4.3:不可执行的条目也列出来并标明原因 —— 草稿比不了正文时按关键词认(模型才能如实说「有一条像的,但不执行」)。"""
    _d, cands = match.search(_without_bodies().entries, need, draft, top=10)
    hit = next((c for c in cands if c.entry.id == sid), None)
    assert hit is not None, [(c.entry.id, c.score) for c in cands]
    assert hit.verdict == N and "内容未知" in hit.reason


def test_exact_fingerprint_still_ranks_first():
    _d, cands = match.search(CATALOG.entries, "检查点", "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter")
    assert cands[0].entry.id == "1" and cands[0].score == 1.0


def test_param_bound_filter_is_a_note_not_a_gap():
    """条目要求按参数过滤(一次一个库名)、草稿没写这个条件:照样直接可用,说明里写「一次只取一个取值」,不叫人去申请。"""
    _d, cands = match.search(CATALOG.entries, "各库冲突", "SELECT datname, confl_lock FROM pg_stat_database_conflicts")
    top = cands[0]
    assert top.entry.id == "601" and top.verdict == D and not top.missing
    assert "一次只取一个取值" in top.reason and "propose" not in top.how


def test_parsed_entry_without_sources_is_not_padded_in_by_keywords():
    ops = [Operation("77", "生成报告", "SQL", "SELECT generate_wdr_report(1, 2, 'all', 'node') AS report_line"),
           Operation("78", "表级统计", "SQL", "SELECT relname, n_live_tup FROM pg_stat_user_tables LIMIT {{limit}}",
                     params=(OperationParam("limit", "Integer", True, ""),))]
    c = cat.build(ops, settings.load({}), local={}, owners={})
    _d, cands = match.search(c.entries, "生成报告里的冲突统计", "SELECT datname, confl_lock FROM pg_stat_database_conflicts")
    assert [x.entry.id for x in cands] == []


def test_uncovered_sources_and_next_step():
    d, cands = match.search(CATALOG.entries, "账号上限", "SELECT rolname, rolconnlimit FROM pg_roles")
    unc = match.uncovered_sources(CATALOG.entries, d)
    assert unc == ["pg_roles"] and "直接 propose" in match.next_step(cands, unc, True)
    d2, cands2 = match.search(CATALOG.entries, "冲突", GOLDEN[0][1])
    assert match.uncovered_sources(CATALOG.entries, d2) == []
    assert match.next_step(cands2, [], True).startswith("用首选的直接可用")


# ---------------------------------------------------------------- rc3:同类视图、「要什么」里的表名列名、下一步

@pytest.mark.parametrize("name,want", [
    ("gs_stat_activity", "pg_stat_activity"), ("dbe_perf.stat_database", "pg_stat_database"),
    ("dbe_perf.global_stat_database", "pg_stat_database"), ("dbe_perf.statio_user_tables", "pg_statio_user_tables"),
    ("dbe_perf.global_statio_user_indexes", "pg_statio_user_indexes"), ("pg_stat_get_activity", "pg_stat_activity"),
    ("pg_catalog.pg_stat_activity", "pg_stat_activity"), ("dbe_perf.session_stat_activity", "pg_stat_activity"),
    ("dbe_perf.wait_events", "dbe_perf.wait_events"), ("PG_STAT_BGWRITER", "pg_stat_bgwriter"),
])
def test_canon_groups_same_kind_views(name, want):
    assert match.canon(name) == want


def test_gs_stat_draft_matches_pg_stat_entry():
    _d, cands = match.search(CATALOG.entries, "会话", "SELECT pid, state FROM gs_stat_activity")
    assert cands[0].entry.id == "801" and cands[0].verdict == D and cands[0].covered


def test_need_terms():
    src, cols = match.need_terms("查 pg_database 的 datconnlimit，以及 dbe_perf.stat_database 里 numbackends")
    assert src == ("pg_database", "dbe_perf.stat_database") and cols == ("datconnlimit", "numbackends")


def test_need_text_names_table_and_column_without_draft():
    """没给草稿时,「要什么」里点名的表名、列名当数据来源 / 列来配。"""
    _d, cands = match.search(CATALOG.entries, "各库的连接上限 datconnlimit（pg_database）", "")
    assert cands[0].entry.id == "56" and cands[0].covered and cands[0].verdict in (D, S)


def test_next_step_points_to_proposal_when_top_candidates_only_partial():
    sql = "SELECT datname, confl_snapshot, numbackends FROM pg_stat_database_conflicts WHERE datname = 'a'"
    d, cands = match.search(CATALOG.entries, "冲突", sql)
    assert cands[0].verdict == P and not cands[0].covered
    step = match.next_step(cands, match.uncovered_sources(CATALOG.entries, d), True)
    assert "部分覆盖" in step and "propose" in step and "不必换说法" not in step
    assert match.wants_proposal(cands, [], True)


def test_next_step_use_skill_only_when_it_covers():
    covered = match.search(CATALOG.entries, "检查点", "SELECT checkpoints_timed FROM pg_stat_bgwriter")[1]
    assert "先用 gaussdb-health" in match.next_step(covered, [], True)
    partial = match.search(CATALOG.entries, "检查点", "SELECT checkpoints_timed, buffers_alloc FROM pg_stat_bgwriter")[1]
    assert partial[0].verdict == U and not partial[0].covered
    assert "先用" not in match.next_step(partial, [], True) and "propose" in match.next_step(partial, [], True)
