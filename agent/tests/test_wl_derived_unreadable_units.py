"""v1.7.3 rc7 两处补强(合成输入):

1. 申请的判读规则里,聚合算出的输出列要写出聚合含义(最大、最小、行数、合计、平均,或对应英文词)
   —— propose_check.unexplained_aggregates;没写到的并进「还缺：…」一起退回,同一列不重复列。
2. 检索时视图有条目能读、但草稿要的列没有一条条目取得到的,也记成「读不到」(match.unreadable_column_views);
   render 时「还差什么」里写「视图.列」或只属于一族视图的长列名,也认作点名了这个视图(missing_hold.named_in)。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, missing_hold, propose_check, settings, sqlparse  # noqa: E402

AGG = ("SELECT s.last_value, (SELECT max(order_id) FROM app.t_order) AS top_id, "
       "(SELECT count(*) FROM app.t_order) AS n_rows FROM app.seq_order s LIMIT {{limit}}")
INDEXES = ("SELECT n.nspname AS schema_name, c.relname AS index_name, i.indisunique FROM pg_index i "
           "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
           "WHERE c.relname = '{{name}}'")


def _problems(decides, sql=AGG):
    return propose_check.explanation_problems("序列当前值与表里最大主键、行数", "还不知道序列是否落后于表里的数据",
                                              decides, "能确认或排除序列落后这一根因", sqlparse.parse(sql), sql)


def test_aggregate_columns_must_say_how_they_are_computed():
    vague = "last_value 小于 top_id 说明序列落后；n_rows 用来核对数据规模"
    found = _problems(vague)
    assert len(found) == 1 and "top_id（由 max(…) 算出" in found[0] and "n_rows（由 count(…) 算出" in found[0]
    told = "top_id 是表里 order_id 的最大值，last_value 小于它说明序列落后；n_rows 是表的行数，用来核对数据规模"
    assert _problems(told) == []
    english = "top_id = max(order_id)，last_value 小于它说明序列落后；n_rows 即 count，为 0 表示空表"
    assert _problems(english) == []


def test_quoted_words_do_not_explain_and_missing_columns_are_listed_once():
    quoted = "last_value 小于 top_id 说明序列落后，'最大' 不算；n_rows 是表的行数"
    assert "top_id（由 max(…) 算出" in _problems(quoted)[0]
    only_last = _problems("last_value 小于表里的最大主键说明序列落后，否则排除")
    assert "还缺：top_id、n_rows" in only_last[0] and "（由" not in only_last[0]


def test_dotted_view_column_and_long_column_name_point_at_the_view():
    assert missing_hold.named_in("索引当前是否可用（pg_index.indisvalid=false）还没核对") == {"index": ["indisvalid"]}
    assert missing_hold.named_in("索引的 indisvalid 本次未核对") == {"index": ["indisvalid"]}
    assert missing_hold.named_in("还缺 relname 与 state") == {}


def _catalog():
    ops = [Operation("118", "tune.indexes", "SQL", INDEXES, params=(OperationParam("name", "String", True, "索引名"),))]
    return cat.build(ops, settings.load({}), local={}, owners={})


def test_view_with_unreadable_columns_is_recorded():
    entries = _catalog().entries
    wants_valid = sqlparse.parse("SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid")
    assert match.unreadable_column_views(entries, wants_valid) == ["pg_index"]
    readable = sqlparse.parse("SELECT c.relname, i.indisunique FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid")
    assert match.unreadable_column_views(entries, readable) == []
