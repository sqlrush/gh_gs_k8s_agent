"""草稿 / 申请里写错的列:给同一数据来源里相近的列(common/wl/matchcols.near_columns,v1.7.3 rc5)。

原先只说「字典里也没有这一列：可能写错了」,模型要么去掉这一列、要么原样再交;常见的写错是把别家的列名搬过来
(pg_stat_activity 上写 sql_id,GaussDB 叫 unique_sql_id)、或凭印象编一个分项(confl_standby)。现在提示里带上
同一来源里共有词段最多 / 字面最像的几列,检索的列提示与申请退回的说明同一套。
"""
from common.wl import match, matchcols, propose_check, sqlparse, syscols


def _cols(view):
    return syscols.load().columns_of(view)


def test_near_columns_prefer_shared_word_parts():
    assert matchcols.near_columns("sql_id", _cols("pg_stat_activity"))[0] == "unique_sql_id"
    near = matchcols.near_columns("confl_standby", _cols("pg_stat_database_conflicts"))
    assert near and all(n.startswith("confl_") for n in near) and len(near) <= matchcols.NEAR_MAX


def test_nothing_near_gives_no_text():
    assert matchcols.near_columns("zzz_qqq", _cols("pg_stat_activity")) == ()
    assert matchcols.near_text(["zzz_qqq"], _cols("pg_stat_activity")) == ""


def test_search_hint_names_the_near_column():
    res = match.search_full([], "事务中空闲会话对应的语句", "SELECT pid, sql_id, state FROM pg_stat_activity")
    note = next(n for n in res.notes if "sql_id" in n)
    assert "相近的列：unique_sql_id" in note


def test_proposal_rejection_names_the_near_column():
    sql = "SELECT datname, confl_standby, confl_snapshot FROM pg_stat_database_conflicts"
    out = propose_check.column_problems('column "confl_standby" does not exist', sql, sqlparse.parse(sql))
    assert out and out[0].startswith("执行计划预检报列 confl_standby 不存在")
    assert any("相近的列：confl_" in line for line in out[1:])


# ---------------------------------------------------------------- 草稿读了字典里查不到的系统视图样来源
def test_unknown_system_view_is_named_at_search_time():
    res = match.search_full([], "各视图的计数", "SELECT relname, n_live FROM pg_stat_made_up_view")
    note = next(n for n in res.notes if "pg_stat_made_up_view" in n)
    assert "本实例可能没有这个视图" in note and "相近" not in note        # 不按名字猜别的视图


def test_business_tables_and_known_views_get_no_source_note():
    assert matchcols.unknown_source_notes(sqlparse.parse("SELECT a FROM app_s.t_x")) == []
    assert matchcols.unknown_source_notes(sqlparse.parse("SELECT pid FROM pg_stat_activity")) == []
