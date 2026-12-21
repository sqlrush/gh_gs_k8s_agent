"""申请前先用此前按申请登记的条目(common/wl/propose_ext.py、runcache.entries_run,v1.7.3 rc7),
以及合并查询末尾的 LIMIT、没有 FROM 的单行查询算有界(sqlparse._clause_bounds、propose_check._bounded)。

登记条目(ext.*)与申请相关、本会话还没执行过:退回一次,叫先执行它;本会话已执行过登记条目:退回一次,叫先按它的输出
下结论。每个会话只退回一次,之后原样重交放行;与申请无关的登记条目不拦。对象名、SQL 都是合成输入。
"""
import json
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import propose, propose_check, propose_ext, runcache, settings, sqlparse  # noqa: E402
from common.wl.propose_check import ProposedParam  # noqa: E402

S = settings.load({"GSDB_WL_USER_ID": "999999999"})
LIMIT = ProposedParam("limit", "Integer", "返回行数上限", "50")
FK_ENTRY = ("SELECT k.conname, c.relname AS child_table, a.attname AS fk_column FROM pg_constraint k "
            "JOIN pg_class p ON p.oid = k.confrelid JOIN pg_namespace pn ON pn.oid = p.relnamespace "
            "JOIN pg_class c ON c.oid = k.conrelid JOIN pg_attribute a ON a.attrelid = k.conrelid "
            "WHERE k.contype = 'f' AND pn.nspname = '{{schema_name}}' AND p.relname = '{{table_name}}' LIMIT 200")
OBJ_ENTRY = "SELECT m.member_id, b.bill_no FROM shop.t_member m JOIN shop.t_bill b ON b.member_id = m.member_id LIMIT 100"
TRIGGERS = ("SELECT c.relname AS table_name, t.tgname AS trigger_name FROM pg_trigger t JOIN pg_class c "
            "ON c.oid = t.tgrelid WHERE NOT t.tgisinternal LIMIT {{limit}}")


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


def _catalog(*bodies):
    """按申请登记的条目(名字 ext.<slug>_<6 位十六进制>),编号从 8001 起。"""
    ops = [Operation(str(8001 + i), "ext.reg%d_%06x" % (i, 0xabc120 + i), "SQL", sql,
                     params=tuple(OperationParam(n, "String", True, "") for n in sqlparse.placeholders(sql)))
           for i, sql in enumerate(bodies)]
    return cat.build(ops, S, local={}, owners={})


def _inp(sql=TRIGGERS, gap="批量删除 shop.t_member 很慢，还不知道表上有没有逐行触发器", session="s1", **kw):
    base = dict(purpose="shop 模式下各表的用户触发器（table_name、trigger_name）",
                decides="table_name 是触发器所在的表；trigger_name 有值说明这张表删除时会逐行执行触发器，没有行则排除触发器方向",
                impact="能确认或排除逐行触发器这一方向")
    base.update(kw)
    return propose.ProposalInput(sql=sql, params=(LIMIT,), instance="10.0.0.1", session=session, gap=gap, **base)


# ---------------------------------------------------------------- 有界:合并查询末尾的 LIMIT、没有 FROM 的单行查询

def test_limit_after_union_bounds_the_whole_result():
    union = ("SELECT c.relname AS name FROM pg_class c WHERE c.relkind = 'r' UNION ALL "
             "SELECT t.tgname FROM pg_trigger t LIMIT {{limit}}")
    p = sqlparse.parse(union)
    assert p.limited and p.clause("limit") == "{{limit}}" and propose_check._bounded(p) is None
    assert propose_check._bounded(sqlparse.parse(union.replace(" LIMIT {{limit}}", ""))) is not None


def test_select_without_from_is_a_single_row():
    sql = ("SELECT (SELECT string_agg(conname, ',') FROM pg_constraint WHERE contype = 'f') AS fk_names, "
           "(SELECT count(*) FROM pg_trigger) AS n_triggers")
    assert propose_check._bounded(sqlparse.parse(sql)) is None
    assert propose_check._bounded(sqlparse.parse("SELECT relname FROM pg_class")) is not None


# ---------------------------------------------------------------- 相关:业务对象、少见的系统目录、按参数取点名的对象

def test_entry_reading_the_same_business_object_is_related():
    entries = _catalog(OBJ_ENTRY).entries
    sql = "SELECT max(member_id) AS max_member_id FROM shop.t_member"
    found = propose_ext.related(entries, sqlparse.parse(sql), ("要表里最大的 member_id",))
    assert [e.id for e, _why in found] == ["8001"] and "shop.t_member" in found[0][1]


def test_entry_sharing_an_uncommon_catalog_is_related():
    entries = _catalog(FK_ENTRY).entries
    sql = "SELECT conname, confdeltype FROM pg_constraint WHERE contype = 'f' LIMIT {{limit}}"
    found = propose_ext.related(entries, sqlparse.parse(sql), ("外键的删除动作",))
    assert found and "pg_constraint" in found[0][1]


def test_entry_parameterized_by_a_named_object_is_related():
    entries = _catalog(FK_ENTRY).entries
    found = propose_ext.related(entries, sqlparse.parse(TRIGGERS), ("批量删除 shop.t_member 很慢",))
    assert found and "schema_name" in found[0][1] and "shop.t_member" in found[0][1]
    assert propose_ext.related(entries, sqlparse.parse(TRIGGERS), ("批量删除很慢",)) == []   # 没点名对象:只共用 pg_class 不算


def test_unrelated_entry_is_not_listed():
    entries = _catalog(OBJ_ENTRY).entries
    sql = "SELECT datname, numbackends FROM pg_stat_database LIMIT {{limit}}"
    assert propose_ext.related(entries, sqlparse.parse(sql), ("连接数在哪个库上",)) == []


# ---------------------------------------------------------------- 退回一次

def test_unrun_related_entry_holds_once_per_session():
    catalog = _catalog(FK_ENTRY)
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(_inp(), S, catalog)
    assert str(caught.value) == propose_ext.ERROR
    text = "\n".join(caught.value.problems)
    assert "#8001" in text and "run --id 8001 --param schema_name=" in text and propose_ext.ONCE in text
    again = _inp(decides=_inp().decides + "；行数多时先看 table_name")      # 改了说明、同一会话:不再退回
    assert propose.submit(again, S, catalog)["status"] == "new"


def test_entry_already_run_in_session_asks_to_conclude_first():
    catalog = _catalog(FK_ENTRY)
    runcache.save("s2", "8001", catalog.entries[0].name, {"schema_name": "shop", "table_name": "t_member"},
                  [{"conname": "fk_a"}], "2026-12-21 02:00:00")
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(_inp(session="s2"), S, catalog)
    text = "\n".join(caught.value.problems)
    assert "本会话已执行过" in text and "#8001" in text and "本次未核对" in text
    assert runcache.entries_run("s2") == ("8001",) and runcache.entries_run("other") == ()


def test_no_proposed_entries_means_no_hold():
    assert propose.submit(_inp(), S, cat.build([], S, local={}, owners={}))["status"] == "new"
    unrelated = _catalog(OBJ_ENTRY)
    enabled = TRIGGERS.replace(" LIMIT", " AND t.tgenabled <> 'D' LIMIT")      # 另一条 SQL(不按同指纹复用)
    out = propose.submit(_inp(sql=enabled, session="s3", gap="批量删除很慢，还不知道表上有没有逐行触发器"), S, unrelated)
    assert out["status"] == "new"


# ---------------------------------------------------------------- 通用系统视图归到基础目录(VIEW_BASES)

INDEX_ENTRY = ("SELECT c.relname AS index_name, i.indisunique, i.indnatts FROM pg_index i "
               "JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid "
               "JOIN pg_namespace n ON n.oid = t.relnamespace "
               "WHERE n.nspname = '{{schema_name}}' AND t.relname = '{{table_name}}' LIMIT 200")
STATISTIC_ENTRY = ("SELECT c.relname, s.staattnum, s.stadistinct FROM pg_statistic s JOIN pg_class c "
                   "ON c.oid = s.starelid WHERE c.relname = '{{table_name}}' LIMIT 200")
INDEXES = "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'shop' LIMIT {{limit}}"


def test_reach_maps_system_views_to_their_base_catalog():
    assert propose_ext.reach(["pg_catalog.pg_indexes"]) == {"pg_indexes": "", "pg_index": "pg_indexes"}
    assert propose_ext.reach(["pg_stats"], ["attname", "n_distinct"]) == {"pg_stats": "", "pg_statistic": "pg_stats"}
    assert propose_ext.reach(["pg_stats"], ["attname", "most_common_vals"]) == {"pg_stats": ""}   # 视图独有的列
    assert propose_ext.reach(["pg_index", "pg_indexes"]) == {"pg_index": "", "pg_indexes": ""}   # 本身就读基础目录
    assert propose_ext.reach(["shop.t_member", "pg_class"]) == {"shop.t_member": "", "pg_class": ""}


def test_view_over_the_entrys_catalog_is_related():
    entries = _catalog(INDEX_ENTRY).entries
    found = propose_ext.related(entries, sqlparse.parse(INDEXES), ("看各索引的定义",))
    assert [e.id for e, _why in found] == ["8001"]
    assert found[0][1] == "与这条申请共用数据来源 pg_index（pg_indexes 建在它上面）"
    fk = "SELECT constraint_name, table_name FROM information_schema.table_constraints LIMIT {{limit}}"
    found = propose_ext.related(_catalog(FK_ENTRY).entries, sqlparse.parse(fk), ("外键约束",))
    assert found and "pg_constraint（information_schema.table_constraints 建在它上面）" in found[0][1]


def test_same_view_on_both_sides_names_only_the_view():
    entries = _catalog("SELECT indexname, tablename FROM pg_indexes WHERE schemaname = '{{schema_name}}' LIMIT 200").entries
    found = propose_ext.related(entries, sqlparse.parse(INDEXES), ("看各索引的定义",))
    assert found and found[0][1] == "与这条申请共用数据来源 pg_indexes"


def test_view_only_columns_keep_the_proposal_apart():
    entries = _catalog(STATISTIC_ENTRY).entries
    mcv = "SELECT attname, most_common_vals, most_common_freqs FROM pg_stats WHERE tablename = 't_member' LIMIT {{limit}}"
    assert propose_ext.related(entries, sqlparse.parse(mcv), ("看高频值",)) == []
    nd = "SELECT attname, n_distinct FROM pg_stats WHERE tablename = 't_member' LIMIT {{limit}}"
    found = propose_ext.related(entries, sqlparse.parse(nd), ("看列的不同值个数",))
    assert found and "pg_statistic（pg_stats 建在它上面）" in found[0][1]


def test_generic_catalogs_still_do_not_relate():
    entries = _catalog(INDEX_ENTRY).entries
    sql = "SELECT tablename, tableowner FROM pg_tables WHERE schemaname = 'shop' LIMIT {{limit}}"
    assert propose_ext.related(entries, sqlparse.parse(sql), ("看表的属主",)) == []


def test_view_proposal_holds_once_with_the_base_catalog_reason():
    catalog = _catalog(INDEX_ENTRY)
    inp = _inp(sql=INDEXES, session="s4", gap="还不知道 shop 模式下各索引建在哪些列上",
               purpose="shop 模式下各索引的定义（indexname、indexdef）",
               decides="indexdef 写出索引建在哪些列上；indexname 是索引名，没有行说明这个模式下没有索引",
               impact="能确认索引覆盖的列")
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(inp, S, catalog)
    text = "\n".join(caught.value.problems)
    assert "#8001" in text and "pg_index（pg_indexes 建在它上面）" in text and propose_ext.ONCE in text


# ---------------------------------------------------------------- 同一对象不再受理(v1.7.3 rc9,executed_same)
# 本会话已成功执行过的登记条目与申请覆盖同一对象时,每次都退回;不是同一对象的照旧只退回一次。

ROLE_ENTRY = "SELECT r.rolname, r.rolcanlogin, r.rolconnlimit FROM pg_roles r WHERE r.rolname = '{{role_name}}' LIMIT 50"
MEMBERS = ("SELECT m.roleid, m.member, m.admin_option FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
           "WHERE r.rolname = '%s' LIMIT {{limit}}")
MEMBER_TEXT = dict(purpose="角色的成员关系（roleid、member、admin_option）",
                   decides="roleid 是所属的上级角色；member 是成员角色；admin_option 为 t 说明能再授出，没有行说明没有继承关系",
                   impact="能确认这个角色从哪些角色继承权限")
MAX_MEMBER = "SELECT max(member_id) AS max_member_id FROM shop.t_member LIMIT {{limit}}"
MAX_TEXT = dict(purpose="表里最大的 member_id（max_member_id）",
                decides="max_member_id 是 shop.t_member 里 member_id 的最大值，和取号位置比大小",
                impact="能确认取号是否落在已有编号之内")


def _ran(session, catalog, values, index=0):
    e = catalog.entries[index]
    runcache.save(session, e.id, e.name, values, [{"x": 1}], "2026-12-21 02:00:00")


def _rejected(inp, catalog):
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(inp, S, catalog)
    return str(caught.value), "\n".join(caught.value.problems)


def test_same_role_after_the_entry_ran_is_refused_every_time():
    catalog = _catalog(ROLE_ENTRY)
    _ran("r1", catalog, {"role_name": "role_a", "dbName": "db_a"})
    inp = _inp(sql=MEMBERS % "role_a", session="r1", gap="role_a 还查不到继承来的权限，本次未核对成员关系", **MEMBER_TEXT)
    for _ in range(2):                                     # 原样重交也不放行
        error, text = _rejected(inp, catalog)
        assert error == propose_ext.SAME_ERROR
        assert "#8001" in text and "role_a" in text and "本次未核对" in text and propose_ext.SAME_NOTE in text


def test_same_business_object_after_the_entry_ran_is_refused():
    catalog = _catalog(OBJ_ENTRY)
    _ran("r2", catalog, {})
    inp = _inp(sql=MAX_MEMBER, session="r2", gap="还不知道表里最大的 member_id", **MAX_TEXT)
    error, text = _rejected(inp, catalog)
    assert error == propose_ext.SAME_ERROR and "读的正是 shop.t_member" in text
    assert propose.same_object_problems(catalog, inp, sqlparse.parse(MAX_MEMBER))      # 再交一次仍有问题


def test_another_role_is_held_once_then_accepted():
    catalog = _catalog(ROLE_ENTRY)
    _ran("r3", catalog, {"role_name": "role_a"})
    inp = _inp(sql=MEMBERS % "role_b", session="r3", gap="role_b 还查不到继承来的权限，本次未核对成员关系", **MEMBER_TEXT)
    error, _text = _rejected(inp, catalog)
    assert error == propose_ext.ERROR                     # 照旧:退回一次叫先按条目输出下结论
    assert propose.submit(inp, S, catalog)["status"] == "new"


def test_schema_alone_does_not_make_another_table_the_same_object():
    catalog = _catalog(FK_ENTRY)
    _ran("r4", catalog, {"schema_name": "shop", "table_name": "t_member"})
    sql = ("SELECT c.relname AS table_name, t.tgname AS trigger_name FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
           "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'shop' AND NOT t.tgisinternal LIMIT {{limit}}")
    found = propose_ext.executed_same(catalog.entries, runcache.runs("r4"), sqlparse.parse(sql), sql)
    assert found == []
    hit = sql.replace("n.nspname = 'shop'", "c.relname = 't_member'")
    found = propose_ext.executed_same(catalog.entries, runcache.runs("r4"), sqlparse.parse(hit), hit)
    assert [e.id for e, _why in found] == ["8001"] and "t_member" in found[0][1]


def test_entry_not_run_yet_or_only_named_in_texts_is_not_refused():
    catalog = _catalog(OBJ_ENTRY)
    inp = _inp(sql=MAX_MEMBER, session="r5", gap="还不知道表里最大的 member_id", **MAX_TEXT)
    assert propose.same_object_problems(catalog, inp, sqlparse.parse(MAX_MEMBER)) == []      # 没执行过:只退回一次
    _ran("r6", catalog, {})
    texts_only = _inp(session="r6", gap="已从条目 #8001 拿到 shop.t_member 的会员编号，还不知道表上有没有逐行触发器")
    assert propose.same_object_problems(catalog, texts_only, sqlparse.parse(TRIGGERS)) == []


def test_routing_limit_numeric_and_flag_arguments_are_not_objects():
    assert propose_ext._object_args({"dbName": "db_shop", "limit": "100", "role_name": "42", "slot_name": "t",
                                     "table_name": "ab"}) == []
    assert propose_ext._object_args({"schema_name": "shop", "table_name": "t_member"}) == ["t_member"]
    assert propose_ext._object_args({"schema_name": "shop", "limit": "5"}) == ["shop"]


def test_cache_files_without_arguments_still_list_the_entry():
    catalog = _catalog(OBJ_ENTRY)
    _ran("r7", catalog, {"role_name": "role_a"})
    assert runcache.runs("r7") == (("8001", {"role_name": "role_a"}),) and runcache.entries_run("r7") == ("8001",)
    path = next((runcache.state_dir() / runcache.SUBDIR).glob("r7-*.json"))
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({k: v for k, v in data.items() if k != "values"}), encoding="utf-8")   # 早先的缓存文件
    assert runcache.runs("r7") == (("8001", {}),)
