"""L0 · 按现象检索(common/wl/terms.py、symptoms.py 与 match / cmds 里的接法)。

只给 --need(报错原文、症状描述)时:术语表与英文词 → 词根 → 与列字典里的视图名、列名比 → 相关系统视图排名;
拿前几个视图去配白名单条目;都配不上时下一步指向申请,申请写法按排名第一的视图拟只读草稿(带 LIMIT)。
"""
import pathlib
import re
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))

from common.grmp.client import Operation  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import cmds, match, propose_check, settings, sqlparse, symptoms, terms  # noqa: E402
from test_wl_cli_units import _run, env  # noqa: E402,F401  (env 是 pytest 夹具)


def _cat(*ops):
    return cat.build([Operation(i, n, "SQL", body) for i, n, body in ops], settings.load({}), local={}, owners={})


CATALOG = _cat(("601", "查看备库冲突", "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts"),
               ("801", "adhoc.activity", "SELECT * FROM pg_stat_activity"),
               ("803", "adhoc.settings", "SELECT name, setting, unit, source FROM pg_settings"))


# ---------------------------------------------------------------- 术语表

def test_terms_are_general_and_cover_main_dba_areas():
    assert len(terms.TERMS) >= 100 and len(terms.EN_TERMS) >= 30
    for word in ("锁", "等待", "冲突", "复制", "备库", "回放", "会话", "连接", "事务", "内存", "审计", "登录", "统计",
                 "膨胀", "清理", "检查点", "日志", "临时文件", "序列", "函数", "索引", "表空间", "权限", "参数"):
        assert word in terms.TERMS, word
    for roots in list(terms.TERMS.values()) + list(terms.EN_TERMS.values()):
        assert roots and all(re.match(r"^[a-z][a-z0-9_]*$", r) for r in roots), roots


def test_concepts_from_chinese_and_english():
    roots = symptoms.roots_of("备库查询被取消：canceling statement due to conflict with recovery")
    assert {"standby", "cancel", "confl"} <= set(roots)
    assert "recovery" not in roots                       # 「conflict with recovery」按固定说法整体认,不再拆词
    assert "due" not in roots and "with" not in roots


def test_longer_term_wins_and_ascii_terms_are_whole_words():
    concepts = symptoms.concepts_of("死锁")
    assert concepts == (terms.TERMS["死锁"],)                         # 不再另拆出「锁」
    assert "io" not in symptoms.roots_of("permission denied for relation x")
    assert "io" in symptoms.roots_of("IO 很高")


def test_error_phrases_are_read_as_a_whole():
    concepts = symptoms.concepts_of("FATAL: remaining connection slots are reserved")
    assert terms.EN_PHRASES["connection slots"] in concepts and ("slot",) not in concepts
    assert symptoms.concepts_of("ERROR: out of memory") == (terms.EN_PHRASES["out of memory"],)


def test_long_roots_match_inside_column_names():
    got = symptoms.related_views("frozenxid")
    assert {"pg_database", "pg_class"} <= {v.view for v in got}


def test_unknown_english_words_are_stemmed():
    assert "checkpoint" in symptoms.roots_of("checkpoints are occurring too frequently")
    assert "cancel" in symptoms.roots_of("canceling")


# ---------------------------------------------------------------- 相关视图排名(按列字典)

@pytest.mark.parametrize("need,view,within", [
    ("备库上查询被取消，报 canceling statement due to conflict with recovery", "pg_stat_database_conflicts", 3),
    ("FATAL: sorry, too many clients already", "pg_stat_activity", 1),
    ("连接数满了", "pg_stat_activity", 2),
    ("检查点太频繁", "pg_stat_bgwriter", 1),
    ("临时文件很多", "pg_stat_database", 1),
    ("死元组多，表膨胀", "pg_stat_user_tables", 3),
    ("锁等待严重，很多会话卡住", "pg_locks", 5),
    ("复制延迟很大", "pg_stat_replication", 3),
    ("登录失败次数多", "dbe_perf.user_login", 1),
    ("存储过程执行变慢", "pg_stat_user_functions", 2),
    ("ERROR: deadlock detected", "pg_locks", 2),
    ("idle in transaction 的会话很多", "pg_stat_activity", 1),
    ("FATAL: remaining connection slots are reserved for non-replication superuser connections", "pg_stat_activity", 2),
    ("共享缓冲命中率低", "pg_stat_database", 2),
    ("WAL 日志堆积", "pg_replication_slots", 1),
    ("事务ID回卷 wraparound 告警", "pg_database", 2),
    ("统计信息过期，执行计划变差", "pg_stat_user_tables", 3),
    ("IO 很高，物理读多", "pg_stat_database", 1),
    ("游标未关闭", "pg_cursors", 1),
    ("参数配置不合理", "pg_settings", 2),
])
def test_related_views_rank(need, view, within):
    got = [v.view for v in symptoms.related_views(need)]
    assert view in got[:within], got


def test_nothing_related_for_plain_text():
    assert symptoms.related_views("你好，帮我看看") == ()
    assert symptoms.related_views("") == ()


def test_one_view_per_family_and_preferred_names():
    got = symptoms.related_views("锁等待严重，很多会话卡住")
    fams = [symptoms.family(v.view) for v in got]
    assert len(fams) == len(set(fams))
    assert "pg_stat_activity" in [v.view for v in got]                 # 不显示成 dbe_perf.session_stat_activity
    assert all(v.roots for v in got) and got == tuple(sorted(got, key=lambda v: -v.score))


def test_draft_sql_lists_columns_and_stays_short():
    top = symptoms.related_views("检查点太频繁")[0]
    sql = symptoms.draft_sql(top)
    assert sql.startswith("SELECT checkpoints_timed, checkpoints_req") and sql.endswith("FROM pg_stat_bgwriter")
    wide = symptoms.RelatedView("statement_history", 10.0, ("lock",))
    cols = sqlparse.parse(symptoms.draft_sql(wide)).columns
    assert len(cols) <= symptoms.DRAFT_COLUMNS and any("lock" in c for c in cols)
    assert symptoms.draft_sql(symptoms.RelatedView("no_such_view", 1.0, ())) == ""


# ---------------------------------------------------------------- 拿相关视图去配条目

def test_symptom_matches_entry_reading_related_view():
    res = match.search_full(CATALOG.entries, "备库上查询被取消 canceling statement due to conflict with recovery", "")
    assert res.by_symptom and res.candidates[0].entry.id == "601" and res.candidates[0].covered
    step = match.next_step(res.candidates, match.uncovered_related(CATALOG.entries, res.related), False)
    assert step.startswith("用首选的直接可用")


def test_symptom_without_readable_view_points_to_proposal():
    res = match.search_full(CATALOG.entries, "检查点太频繁", "")
    gap = match.uncovered_related(CATALOG.entries, res.related)
    assert res.by_symptom and gap and gap[0] == "pg_stat_bgwriter"
    step = match.next_step(res.candidates, gap, False)
    assert "没有能读 pg_stat_bgwriter" in step and "propose" in step
    assert match.wants_proposal(res.candidates, gap, False)


def test_proposal_draft_from_top_view_passes_structure_check():
    tmpl = cmds.propose_template(symptoms.draft_sql(symptoms.related_views("检查点太频繁")[0]))
    sql = re.search(r'"sql": "([^"]+)"', tmpl).group(1)
    assert sql.endswith("FROM pg_stat_bgwriter LIMIT {{limit}}") and "limit:Integer" in tmpl
    params = [propose_check.parse_param("limit:Integer:返回行数上限:200")[0]]
    assert propose_check.structure_problems(sql, sqlparse.parse(sql), params, "postgres") == []


def test_named_table_or_draft_sql_skips_symptom_matching():
    res = match.search_full(CATALOG.entries, "检查点太频繁", "SELECT checkpoints_timed FROM pg_stat_bgwriter")
    assert not res.related and not res.by_symptom
    named = match.search_full(CATALOG.entries, "pg_settings 里检查点相关参数", "")
    assert not named.by_symptom


def test_readers_follow_synonyms():
    assert match.readers(CATALOG.entries, "dbe_perf.session_stat_activity") == ["801"]
    assert match.readers(CATALOG.entries, "pg_stat_bgwriter") == []


# ---------------------------------------------------------------- 命令输出

def test_cli_search_lists_related_views(env):
    code, out, text, _e = _run(["search", "--need", "备库查询被取消 conflict with recovery", "--format", "json"])
    assert code == 0 and out["related_views"][0]["view"]
    hit = next(v for v in out["related_views"] if v["view"] == "pg_stat_database_conflicts")
    assert hit["entries"] == ["601"] and hit["roots"]
    code, _o, text, _e = _run(["search", "--need", "备库查询被取消 conflict with recovery"])
    assert "与现象相关的系统视图（按词根匹配" in text and "pg_stat_database_conflicts（词根" in text


def test_cli_search_gap_gives_view_draft(env):
    code, out, _t, _e = _run(["search", "--need", "检查点太频繁", "--format", "json"])
    assert code == 0 and out["uncovered_sources"] == [v["view"] for v in out["related_views"][:3]]
    assert "propose" in out["next"] and "FROM pg_stat_bgwriter LIMIT {{limit}}" in out["propose_template"]
