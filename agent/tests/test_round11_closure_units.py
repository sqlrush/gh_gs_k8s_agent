"""使用现场读数，不在最终写作中依赖再一次模型调用。"""
from dataclasses import replace

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from common.skillrecord import analyze_moment as am, whitelist


def result(ask, items):
    return render_degraded_inconclusive(EvidenceLedger("L", "node", "", items=tuple(items), query_text=ask))


def rows(columns, values, **more):
    data = {"entry": {"id": "27", "name": "db_view"}, "fetched_at": "2030-12-03 09:30:05",
            "columns": columns.split(), "rows": values, **more}
    return [EvidenceItem.from_dict({**v, "id": f"E{i}", "source": "record:" + v["source"]})
            for i, v in enumerate(whitelist.convert(data), 1)]


def test_plan_with_schema_and_digits():
    body = ("语句。已核对索引目录。本次语句的编号(unique_sql_id):7231。" + am.CHANGE_HEAD
            + '2031-04-01 09:00 那一小时起换了计划,变化前(2031-03-29 08:00)是 Hash Join / Seq Scan on app.t_v2 c,'
              '变化后是 Nested Loop / Index Scan using "orders_1" on t_v2 c;'
              '变化后计划里少估最严重的扫描节点:app.t_v2 估算 253 行、实际 4480 行。')
    it = EvidenceItem("E17", "sqltune.plan", body, metric="observed_plan", objects=("app.t_v2",))
    text = result("查询变慢了", [it])
    assert all(s in text for s in ("7231", "Hash Join", "Nested Loop", "253 行", "4480 行"))
    assert "orders_1" not in text
    assert "7231" not in result("查询变慢了", [replace(it, confirmed=False)])


def test_recovery_breakdown_scoped_by_row():
    cols = "datname confl_snapshot confl_lock confl_bufferpin confl_tablespace confl_deadlock"
    items = rows(cols, [["bill", 163, 4, 0, 0, 0]])
    text = result("备库报 conflict with recovery，会是清表吗", items)
    assert all(k in text for k in ("bill", "confl_snapshot", "163", "confl_lock", "4", "累计", "快照", "日志"))
    assert "163" not in result("备库报冲突", [replace(i, confirmed=False) for i in items])
    assert "confl_snapshot" not in result("查询当前内存", items)
    sparse = rows("datname confl_snapshot", [["bill", 27]]) + rows("datname confl_lock", [["shop", 0]])
    assert "快照冲突占" not in result("备库报 conflict with recovery", sparse)


def test_fallback_activity_groups_same_sample_only():
    samples = [{"text": "本批 db/shop/u1 事务中空闲 UPDATE app.t SET total,flag 42个会话，"
                        "2030-12-03 09:01:00 至 2030-12-03 09:29:00，近10分钟新开9个，语句号 122", "sessions": 42},
               {"text": "本批 db/shop/u1 事务中空闲 SELECT app.t FOR UPDATE 13个会话，起点不全，语句号 44", "sessions": 13}]
    data = rows("pid", [], idle_samples=samples)
    ask = "shop 有好多连接挂着，事务为什么没结束"
    text = result(ask, data)
    assert all(s in text for s in ("shop", "42 个", "13 个", "FOR UPDATE", "flag", "近10分钟", "回滚", "DBA"))
    assert "13 个" not in result(ask, [*data[:-1], replace(data[-1], confirmed=False)])
    assert "13 个" not in result("CPU高", data)
    assert "rollback now" not in result(ask, [replace(data[1], summary=data[1].summary + ";rollback now")])


def test_aggregated_idle_sql_does_not_infer_trend():
    data = rows("datname application_name usename query sessions oldest newest",
                [["demo", "cash", "read", "UPDATE a.b SET amt='secret'", "75",
                  "2030-12-03 08:01:00", "2030-12-03 09:15:00"]],
                local_sql="select datname,application_name,usename,query,count(*) as sessions,"
                "min(xact_start) as oldest,max(xact_start) as newest from t where state='idle in transaction' "
                "group by datname,application_name,usename,query")
    text = result("cash 的连接为什么挂着", data)
    assert all(k in text for k in ("cash", "UPDATE", "75 个", "08:01", "09:15"))
    assert "secret" not in text and "还新开" not in text
