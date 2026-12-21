"""申请的判读规则要逐列写到 SQL 的输出列(common/wl/propose_check.unmentioned_outputs,v1.7.3 rc6)。

人工审核登记时要知道每一列怎么看:--decides 没写到的输出列逐个列出来退回。别名、或它取自的原列名都算写到;
单引号里的是取值,不算。原样输出的定位列(WHERE 里筛选的键,…name、pid、…oid 这类标识)不要求;
聚合、函数算出的列即使名字像标识也要写。没起别名的表达式列要求先加别名。SQL 与名字都是合成输入。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import propose, propose_check, settings, sqlparse  # noqa: E402

SEQ = ("SELECT s.last_value, s.is_cycled, t.max_order_id, t.cnt FROM app.seq_order s CROSS JOIN "
       "(SELECT max(order_id) AS max_order_id, count(*) AS cnt FROM app.t_order) t LIMIT {{limit}}")
INDEX = ("SELECT n.nspname, t.relname AS table_name, c.relname AS index_name, i.indisvalid, c.relkind "
         "FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
         "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname = 'app' LIMIT {{limit}}")


def _missing(decides, sql):
    return propose_check.unmentioned_outputs(decides, sql, sqlparse.parse(sql))


def test_lists_every_output_column_the_rule_skips():
    decides = "last_value 小于 max_order_id 时序列落后于表数据，会重复发号；否则排除"
    assert _missing(decides, SEQ) == ["is_cycled", "cnt"]


def test_a_complete_rule_passes():
    decides = ("last_value 小于 max_order_id（表里 order_id 的最大值）时序列落后；is_cycled 为 false 时取到最大值就报错 "
               "；cnt 为 0 说明表空、不用比")
    assert _missing(decides, SEQ) == []


def test_alias_or_source_column_both_count():
    sql = "SELECT last_value AS seq_value, is_cycled FROM app.seq_order LIMIT {{limit}}"
    assert _missing("last_value 落后于表里最大值即重复发号；is_cycled 为 false 时到顶不回绕", sql) == []
    assert _missing("seq_value 落后于表里最大值即重复发号；is_cycled 为 false 时到顶不回绕", sql) == []


def test_table_prefix_and_letter_case_do_not_count_as_missing():
    sql = "SELECT C.RELNAME, max(c.reltuples) AS \"TopRows\", c.relpages FROM pg_class c GROUP BY 1, 3 LIMIT 10"
    assert _missing("toprows 大于 1e6 是大表；C.RELPAGES 乘 8KB 就是占用", sql) == []      # 大小写不同
    assert _missing("c.reltuples 的最大值大于 1e6 是大表；c.relpages 乘 8KB 就是占用", sql) == []  # 带表别名前缀
    assert _missing("c.reltuples 的最大值大于 1e6 是大表", sql) == ["relpages"]

def test_label_columns_need_no_rule_but_measures_do():
    decides = "indisvalid 为 false 的索引无效，查询会退化成顺序扫描"
    assert _missing(decides, INDEX) == ["relkind"]               # nspname 是筛选键,table_name / index_name 是名字
    derived = "SELECT relname, max(reltuples) AS top_oid FROM pg_class GROUP BY relname LIMIT 10"
    assert _missing("relname 逐个看", derived) == ["top_oid"]       # 算出来的列名字像标识也要写


def test_quoted_values_do_not_count_as_mentions():
    sql = "SELECT state, wait_event FROM pg_stat_activity LIMIT 100"
    assert _missing("state='active' 且 'wait_event' 有值即在等待", sql) == ["wait_event"]


def test_unnamed_expressions_are_reported():
    sql = "SELECT relname, relpages * 8192 FROM pg_class LIMIT 10"
    assert _missing("relname 逐个看", sql) == [propose_check.UNNAMED_OUTPUT % 2 + "（没有列名：加 AS 别名）"]


def test_check_refuses_with_the_missing_columns():
    inp = propose.ProposalInput(sql=SEQ, purpose="序列当前值与表里最大主键对比",
                                gap="还不知道序列是否落后于表数据导致主键冲突",
                                decides="last_value 小于 max_order_id 时序列落后于表数据，会重复发号；否则排除",
                                impact="能确认或排除序列落后这一根因", params=(propose_check.parse_param(
                                    "limit:Integer:行数上限:10")[0],), instance="10.0.0.1", session="s1")
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.check(inp, settings.load({}))
    found = [p for p in caught.value.problems if "逐列写到" in p]
    assert found and "还缺：is_cycled、cnt" in found[0]
