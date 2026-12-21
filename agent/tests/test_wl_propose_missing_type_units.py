"""申请的 SQL 不转换成本库内核没有的类型(common/wl/propose_check.missing_type_problems,v1.7.3 rc10)。

openGauss 系内核没有 regnamespace、regrole:`值::类型`、`CAST(值 AS 类型)`、`类型 '值'` 三种写法都在结构检查里退回,
说明改成关联哪张目录表、按哪列过滤;按词法认,字符串、注释里出现的不算,别名叫这个名字、其他对象标识类型(regclass 等)
照常放行。模式、表、角色名都是编的。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import propose, propose_check, settings  # noqa: E402

JOINED = ("SELECT c.relname, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
          "WHERE n.nspname = 's_demo' LIMIT {{limit}}")


def _problems(sql):
    return propose_check.missing_type_problems(sql)


@pytest.mark.parametrize("sql, kind", [
    ("SELECT relname FROM pg_class WHERE relnamespace = 's_demo'::regnamespace LIMIT 5", "regnamespace"),
    ("SELECT relname FROM pg_class WHERE relowner = 'r_demo'::REGROLE LIMIT 5", "regrole"),
    ("SELECT relname FROM pg_class WHERE relnamespace = 's_demo' :: regnamespace LIMIT 5", "regnamespace"),
    ("SELECT relname FROM pg_class WHERE relnamespace = 's_demo'::pg_catalog.regnamespace LIMIT 5", "regnamespace"),
    ("SELECT relname FROM pg_class WHERE relnamespace = 's_demo'::\"regnamespace\" LIMIT 5", "regnamespace"),
    ("SELECT relname FROM pg_class WHERE relowner = CAST('r_demo' AS regrole) LIMIT 5", "regrole"),
    ("SELECT relname FROM pg_class WHERE relnamespace = CAST(coalesce(NULL, CAST('s_demo' AS text)) AS regnamespace) "
     "LIMIT 5", "regnamespace"),
    ("SELECT relname FROM pg_class WHERE relnamespace = regnamespace 's_demo' LIMIT 5", "regnamespace"),
])
def test_casts_to_a_missing_type_are_refused(sql, kind):
    found = _problems(sql)
    assert len(found) == 1 and kind in found[0], found
    table, column = propose_check.MISSING_TYPES[kind]
    assert table in found[0] and column in found[0]


def test_each_missing_type_is_reported_once():
    sql = ("SELECT c.relname FROM pg_class c WHERE c.relnamespace = 's_demo'::regnamespace "
           "AND c.relowner = 'r_demo'::regrole AND c.relnamespace <> 's_other'::regnamespace LIMIT 5")
    found = _problems(sql)
    assert [p.split(" 类型")[0].rsplit(" ", 1)[-1] for p in found] == ["regnamespace", "regrole"]


@pytest.mark.parametrize("sql", [
    "SELECT '::regnamespace' AS note_col, relname FROM pg_class LIMIT 5",                 # 字符串里
    "SELECT relname FROM pg_class /* x::regrole */ LIMIT 5",                              # 块注释里
    "SELECT relname FROM pg_class -- CAST(x AS regnamespace)\nLIMIT 5",                   # 行注释里
    "SELECT relnamespace AS regnamespace FROM pg_class LIMIT 5",                          # 只是别名
    "SELECT relname FROM pg_class WHERE oid = 's_demo.t_demo'::regclass",                 # 本库有的对象标识类型
    "SELECT proname FROM pg_proc WHERE oid = 'f_demo'::regproc LIMIT 5",
    JOINED,                                                                               # 改成关联目录表的写法
])
def test_other_spellings_pass(sql):
    assert _problems(sql) == []


def test_cast_types_lists_every_target_type_in_order():
    sql = "SELECT a::text, CAST(b AS integer), c::pg_catalog.regclass, d::text FROM t_demo LIMIT 5"
    assert propose_check.cast_types(sql) == ["text", "integer", "regclass"]


def _input(sql):
    return propose.ProposalInput(
        sql=sql, purpose="列出模式 s_demo 下的表名与种类", gap="还不知道模式 s_demo 下有哪些表",
        decides="relname 是表名，relkind 为 r 的是普通表，其余种类不计入", impact="能确认要查的表是否都在这个模式下",
        params=(propose_check.parse_param("limit:Integer:行数上限:10")[0],), instance="10.0.0.1", session="s1")


def test_check_refuses_before_the_plan_precheck():
    sql = "SELECT c.relname, c.relkind FROM pg_class c WHERE c.relnamespace = 's_demo'::regnamespace LIMIT {{limit}}"
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.check(_input(sql), settings.load({}))
    assert any("regnamespace" in p and "pg_namespace" in p for p in caught.value.problems)


def test_check_passes_the_joined_spelling():
    parsed, _exec_db = propose.check(_input(JOINED), settings.load({}))
    assert parsed.ok
