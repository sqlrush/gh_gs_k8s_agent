"""技能实测转台账条目 · health(common/skillrecord/health.py)。

钉住:数字原样取自 health 的 --format json(不换算、不求和、不推断);每条都有对象、指标、数值、时间口径;
客户端地址不进台账;此刻巡检用 checked_at,时段体检里时段类维度用评估时段、「当前值」维度写明不是时段内的。
样例数据是通用的假名字,不对应任何回放题。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402

ALL = [skillrecord.ALL_DIMS]   # 这里钉的是每格怎么转,连逐行明细一起要
from common.skillrecord import health  # noqa: E402

AT = "2026-03-01 10:00:00"


def _dim(name, headers, rows, findings=(), headline="", available=True):
    d = {"dimension": name, "available": available, "headline": headline or name + " 概况",
         "headers": headers, "rows": rows}
    if findings:
        d["findings"] = list(findings)
    return d


def _finding(dim, code, metric, value, sql_id="", skill="", threshold=">0", evidence="依据"):
    return {"dimension": dim, "code": code, "severity": 2, "metric": metric, "value": value,
            "threshold": threshold, "evidence": evidence, "sql_id": sql_id, "skill": skill}


REPL_F = _finding("Replication / Standby", "REPL_LAG", "备库 sb_b replay 延迟", "2.0G", threshold=">64.0M")
CONN_F = _finding("Connections", "ACTIVE_HIGH", "活跃会话数", "180")
LOCK_F = _finding("Locks", "LOCK_WAIT_LONG", "等待方最长语句运行时间", "300.0s", skill="gaussdb-lockwait")

NOW = {
    "conn": "api/10-0-0-1-db", "target": "", "checked_at": AT, "overall": 2,
    "dims": [
        _dim("Overview", ["cache_hit%", "connections", "max_conn", "in_recovery", "最老事务"],
             [["99.10", "420", "1000", "false", "12s"]]),
        _dim("Connections", ["state", "会话数"], [["idle", "240"], ["active", "180"]], [CONN_F],
             headline="共 420：active 180、idle 240、IIT 0"),
        _dim("Replication / Standby",
             ["standby", "client", "state", "sync", "replay_lag", "发送段", "写入段", "落盘段", "回放段", "其中网络", "卡在"],
             [["sb_a", "192.0.2.11/32", "Streaming", "Sync", "300.0K", "0B", "100.0K", "0B", "200.0K", "50.0K", "备机回放(阈值内)"],
              ["sb_b", "192.0.2.12/32", "Streaming", "Async", "2.0G", "300.0K", "500.0K", "0B", "2.0G", "300.0K", "备机回放"]],
             [REPL_F]),
        _dim("WAL / Write Sources", ["来源", "对象", "写入", "大字段(TOAST)", "说明"],
             [["xlog", "每秒生成", "20.00 MB/s", "", "采样 5.0 秒"],
              ["表(采样期间)", "s1.t_log", "插入 100 / 更新 0 / 删除 0", "", ""]]),
        _dim("Slow SQL", ["sql_id", "calls", "avg_ms", "total_s", "cpu_s", "query"],
             [["1001", "9", "2500.00", "22.50", "17.00", "CALL s1.p_batch(1)"]]),
        _dim("Checkpoint / WAL / Archiving", ["指标", "值"], [["checkpoint req 占比", "1.33%"], ["archive_mode", "on"]]),
        _dim("Storage Usage", ["类型", "名称", "占用"], [["库", "db1", "100.0G"]], available=False,
             headline="不可用：没有权限"),
    ],
    "findings": [REPL_F, CONN_F, LOCK_F],
}


def _by(items, category, metric, obj=None):
    out = [i for i in items if i["category"] == category and i["metric"] == metric
           and (obj is None or obj in i["objects"])]
    assert out, (category, metric, obj)
    return out[0]


@pytest.fixture(scope="module")
def items():
    return skillrecord.convert("gaussdb-health", NOW, dims=ALL)


def test_every_item_has_object_metric_value_and_time_scope(items):
    assert items
    for i in items:
        assert i["objects"] and i["metric"] and i["value"] not in (None, "") and i["scope"], i
        assert i["kind"] == "measured" and i["source"].startswith("gaussdb-health")
        assert i["value"] is not None and str(i["value"]) in i["summary"] and i["scope"] in i["summary"]


def test_connection_numbers_are_taken_verbatim(items):
    conn = _by(items, "Overview", "connections")
    assert conn["value"] == "420" and conn["objects"] == ["实例"] and conn["ts"] == AT
    assert "此刻（检查于 %s）" % AT in conn["summary"]
    assert _by(items, "Overview", "max_conn")["value"] == "1000"
    assert _by(items, "Connections", "会话数（active）")["value"] == "180"
    assert _by(items, "Connections", "会话数（idle）")["value"] == "240"
    assert not [i for i in items if i["category"] == "Connections" and i["value"] == "420"]   # 不自己求和


def test_replication_segments_per_standby_without_client_address(items):
    lag = _by(items, "Replication / Standby", "回放段", "sb_b")
    assert lag["value"] == "2.0G" and lag["objects"] == ["sb_b"]
    assert _by(items, "Replication / Standby", "replay_lag", "sb_a")["value"] == "300.0K"
    assert _by(items, "Replication / Standby", "卡在", "sb_b")["value"] == "备机回放"
    assert not any("192.0.2." in str(i) for i in items)                                   # 客户端地址不进台账
    assert not any("10-0-0-1" in str(i) for i in items)                                   # 连接名(带地址)也不进


def test_wal_rate_and_write_sources(items):
    rate = _by(items, "WAL / Write Sources", "写入（xlog）", "每秒生成")
    assert rate["value"] == "20.00 MB/s" and "采样 5.0 秒" in rate["summary"]
    assert _by(items, "WAL / Write Sources", "写入（表(采样期间)）", "s1.t_log")["value"] == "插入 100 / 更新 0 / 删除 0"


def test_findings_keep_metric_value_threshold_and_name_the_object(items):
    repl = [i for i in items if i["metric"] == "备库 sb_b replay 延迟"]
    assert len(repl) == 1 and repl[0]["value"] == "2.0G" and repl[0]["objects"] == ["sb_b"]
    assert "REPL_LAG" in repl[0]["summary"] and ">64.0M" in repl[0]["summary"]
    lock = next(i for i in items if i["metric"] == "等待方最长语句运行时间")
    assert lock["source"] == "gaussdb-health（gaussdb-lockwait）" and lock["objects"] == ["实例"]
    slow = _by(items, "Slow SQL", "avg_ms", "1001")
    assert slow["value"] == "2500.00" and "CALL s1.p_batch(1)" in slow["summary"]


def test_unavailable_dimension_is_recorded_as_unavailable_not_as_zero(items):
    storage = [i for i in items if i["category"] == "Storage Usage"]
    assert [i["metric"] for i in storage] == ["不可用"] and "没有权限" in storage[0]["value"]


SPAN = {
    "conn": "c", "target": "", "mode": "span", "overall": 1,
    "window": {"begin_ts": "2026-03-01 09:30:00", "end_ts": "2026-03-01 10:00:00"},
    "dims": [
        _dim("Window Load", ["指标", "值"], [["DB time", "7000.00 秒"], ["平均活跃会话", "40.10"]]),
        _dim("Window Active Sessions by App", ["时间（分钟）", "采样时刻数", "客户端活跃会话（平均）", "主要应用（平均活跃会话）"],
             [["03-01 09:45", "6", "41.00", "app-a 20.00、app-b 10.00"],
              ["03-01 09:46", "6", "46.50", "app-a 25.00、app-b 11.00"]],
             headline="落表样本覆盖 03-01 09:45 – 09:46；中位数 43.75、峰值 46.50（09:46，主要是 app-a 25.00）"),
        _dim("Window Top SQL", ["sql_id", "窗口内调用", "窗口内耗时(s)", "平均(ms)", "新出现", "query"],
             [["2002", "1000", "12.00", "12.00", "是", "SELECT 1 FROM s1.t"]]),
        _dim("Connections", ["state", "会话数"], [["active", "50"]], headline="【当前值，不是时段内的】共 50：active 50"),
    ],
    "findings": [],
}


def test_span_mode_uses_the_evaluation_window_and_marks_current_values():
    items = skillrecord.convert("gaussdb-health", SPAN, dims=ALL)
    load = _by(items, "Window Load", "DB time")
    assert load["value"] == "7000.00 秒" and load["ts"] == "2026-03-01 10:00:00"
    assert "时段 2026-03-01 09:30:00 – 2026-03-01 10:00:00" in load["summary"]
    peak = _by(items, "Window Active Sessions by App", "客户端活跃会话（平均）")
    minutes = [i for i in items if i["metric"] == "客户端活跃会话（平均）"]
    assert [(i["value"], i["ts"]) for i in minutes] == [("41.00", "2026-03-01 09:45:00"), ("46.50", "2026-03-01 09:46:00")]
    assert "app-a 25.00" in minutes[1]["summary"] and peak["objects"] == ["实例"]
    headline = _by(items, "Window Active Sessions by App", "概况")
    assert "峰值 46.50（09:46" in headline["value"]
    top = _by(items, "Window Top SQL", "平均(ms)", "2002")
    assert top["value"] == "12.00" and "新出现=是" in top["summary"]
    cur = _by(items, "Connections", "会话数（active）")
    assert cur["ts"] == "" and cur["scope"].startswith("此刻") and "当前值" in cur["scope"]


def test_unknown_skill_and_bad_payload_are_clear_errors():
    with pytest.raises(skillrecord.RecordError, match="gaussdb-nosuch"):
        skillrecord.convert("gaussdb-nosuch", {})
    with pytest.raises(skillrecord.RecordError, match="gaussdb-health"):
        skillrecord.convert("gaussdb-health", ["not", "a", "dict"])
    assert health.convert({"dims": [], "findings": []}) == []


def test_historical_transaction_columns_survive_record():
    name = "Long & Idle Transactions"
    history = _dim(name, ["节点", "会话", "事务开始", "最后采到", "至少持续(秒)"],
                   [["dn1", "42", "2026-02-28 23:57:00", "2026-03-01 00:10:00", "780"]])
    rows = skillrecord.convert("gaussdb-health", dict(SPAN, dims=[history]), dims=(name,))
    metric = next(x for x in rows if x["metric"] == "至少持续(秒)（dn1）")
    assert metric["value"] == "780" and "42" in metric["objects"]
    for word in ("dn1", "23:57:00", "00:10:00"):
        assert word in metric["summary"]
