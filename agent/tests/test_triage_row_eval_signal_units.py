"""v1.7.3 rc8:首诊的知识库检索特征里认「函数体里的表达式被逐行求值」(common/triage/kb_terms.row_eval_signals)。

起因(通用):首诊特征常常只有业务表名,讲同一现象的先例排不上来。PL 函数体里的表达式以「SELECT 函数(变量, …)」的形式
单独进语句统计,调用次数是同账号带 FROM 语句的好几倍时,说明外层语句在对每一行调用函数。名称都是合成输入。
守这几条:触发;有 FROM 不触发;探活与常量 / 绑定参数 / 无参函数不触发;倍数不够不触发;跨账号不触发;
榜单里没有这类语句不触发;特征词只进检索特征,不进检索用的原话。
"""
from types import SimpleNamespace

import pytest

from common.triage import kb_terms
from common.triage.sql_delta import SqlDeltaItem

OUTER = "SELECT a.c1, a.c2 FROM s1.t_a a WHERE a.k = $1 AND a.c3 = s1.f_x($2, ?, ?)"
INNER = "SELECT f_cut(v_src, v_sep, v_pos)"
OUTER_CALLS = 1000


def sql(sid, query, user="u1", calls=OUTER_CALLS, maintenance=False):
    return SqlDeltaItem(sql_id=sid, query_sample=query, user_name=user, cur_calls=calls, base_calls=None,
                        cur_db_ms=100.0, base_db_ms=None, delta_db_ms=None, cur_avg_ms=0.1, base_avg_ms=None,
                        calls_ratio=None, avg_time_ratio=None, driver="cumulative", delta_share_pct=None,
                        is_new_sql=False, is_maintenance=maintenance)


def board(inner=INNER, inner_user="u1", ratio=kb_terms.ROW_EVAL_RATIO):
    return [sql("1", OUTER), sql("2", inner, user=inner_user, calls=int(OUTER_CALLS * ratio)),
            sql("3", "SELECT b.c1 FROM s1.t_b b WHERE b.k = $1", user="u2", calls=OUTER_CALLS * 100)]


def test_expression_called_many_times_more_than_its_account_statements_gives_signals():
    assert kb_terms.row_eval_signals(board()) == kb_terms.ROW_EVAL_SIGNALS
    assert kb_terms.row_eval_signals(board(ratio=kb_terms.ROW_EVAL_RATIO * 4)) == kb_terms.ROW_EVAL_SIGNALS


def test_ratio_below_threshold_does_not_trigger():
    assert kb_terms.row_eval_signals(board(ratio=kb_terms.ROW_EVAL_RATIO - 0.1)) == ()


@pytest.mark.parametrize("inner", [
    "SELECT f_cut(v_src) FROM s1.t_a",          # 有 FROM:是普通查询
    "SELECT 1",                                  # 探活
    "SELECT now()",                              # 无参函数
    "select version()",
    "SELECT f_cut($1, $2)",                      # 绑定参数
    "SELECT f_cut('a', 2)",                      # 常量
    "SELECT f_cut(v_src, ?)",                    # 归一化后的常量
    "SELECT f_cut(null, true)",                  # 字面量关键字
    "SELECT f_cut(g(v_src))",                    # 嵌套调用:看不出是不是函数变量
    "SELECT f_cut(v_src) + 1",                   # 不止一个函数调用
])
def test_not_an_expression_of_function_variables(inner):
    assert kb_terms.row_eval_signals(board(inner=inner, ratio=1000)) == ()


def test_other_account_does_not_count():
    """表达式是另一个账号的:同账号里没有带 FROM 的语句可比,不触发(别的账号调用多少说明不了逐行)。"""
    assert kb_terms.row_eval_signals(board(inner_user="u3", ratio=1000)) == ()
    assert kb_terms.row_eval_signals(board(inner_user="", ratio=1000)) == ()


def test_board_without_such_statement():
    assert kb_terms.row_eval_signals([sql("1", OUTER), sql("3", "SELECT b.c1 FROM s1.t_b b", user="u2")]) == ()
    assert kb_terms.row_eval_signals([]) == ()


def _features(sqls):
    tm = SimpleNamespace(dominant_wait_class="OTHER", onset_shape="unknown", top_events=[])
    locks = SimpleNamespace(root_sessions=[], has_cycle=False)
    return kb_terms.extract_features(tm, locks, sqls, None)


def test_signals_go_to_kb_features_only():
    feats = _features(board())
    assert set(kb_terms.ROW_EVAL_SIGNALS) <= set(feats["signals"])
    assert not set(kb_terms.ROW_EVAL_SIGNALS) & set(feats["objects"])
    question = "早上起数据库 CPU 一直很高,查询变慢"
    assert kb_terms.kb_text(question, feats) == question            # 检索用的话仍是原话,特征词另走检索特征


def test_maintenance_rows_are_left_out():
    rows = [sql("1", OUTER), sql("2", INNER, calls=OUTER_CALLS * 10, maintenance=True)]
    assert "按行求值" not in _features(rows)["signals"]
