from common.wl import settings


def test_foreign_key_query_is_a_scoped_draft_only():
    from common.wl.fk_probe import draft
    policy = settings.load({"GSDB_WL_MODE": "full"})
    q = "查询引用 demo.invoice 的外键约束和子表信息"
    data = draft(q, policy)
    assert data and "pg_index" in data and "indkey" in data and "conkey" in data
    assert "schema_name:String:模式名:demo" in data and "table_name:String:表名:invoice" in data
    assert not draft("查询 demo.invoice 的索引", policy)
    assert not draft(q + " 和 a.b", policy)
    assert not draft(q + "，不要申请", policy)
    assert not draft(q, settings.load({"GSDB_WL_MODE": "run"}))
