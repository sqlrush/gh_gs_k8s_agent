"""技能实测转台账条目 · 记哪些(common/skillrecord/__init__.py 的 dims 选择)。

对齐 diagnose.py record 的约定:convert(skill, payload, *, dims=None)。
- 不带 --dims 只记概况与发现(连同附注、排除的系统 SQL、不可用这类说明);
- --dims <维度> 再加上这些维度表格的逐行明细,每个维度最多 10 行;逐分钟的活跃会话超过 10 行时取数值最大的
  10 分钟(仍按时间先后),峰值那分钟一定在;
- 维度名不分大小写、不计空格,可省掉括号里的限定(「top sql」= 「Top SQL（累计）」);「*」= 全部明细;
  点了没有明细的维度直接报错并列出能点的名字(不静默当成没有)。
每条带 severity:发现是技能判定的等级(原样,不改级),概况、表格行为 0;输出的条目里没有内部标记。
topsql 的榜单本身就是结论:前 5 名直接记,其后的名次算明细。这一版只登记 health / memanalyze / topsql。
样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import skillrecord  # noqa: E402

HEALTH = {
    "conn": "c", "target": "t", "checked_at": "2026-03-01 10:00:00",
    "dims": [
        {"dimension": "Connections", "available": True, "headline": "连接 950/1000（95%）",
         "headers": ["state", "会话数"], "rows": [["active", "30"], ["idle", "920"]]},
        {"dimension": "Storage Usage", "available": True, "headline": "最大库 s1 12 GB",
         "headers": ["名称", "类型", "占用"], "rows": [["s1", "库", "12 GB"]]},
    ],
    "findings": [{"dimension": "Connections", "code": "CONN_HIGH", "severity": 2, "metric": "连接使用率",
                  "value": "95%", "threshold": ">=90%", "evidence": "950/1000", "sql_id": "", "skill": ""}],
}

_MINUTES = [("10:%02d" % m, "%.2f" % (20 + m)) for m in range(12)]
_MINUTES[3] = ("10:03", "700.00")                                  # 峰值在第 4 分钟
MEM_HIST = {
    "conn": "c", "target": "历史回溯", "mode": "history", "overall": 2, "capability": {}, "catalog": {}, "notes": [],
    "window": {"begin": "2026-03-01 10:00:00", "end": "2026-03-01 10:12:00"},
    "dims": [{"dimension": "时段内的活跃会话", "available": True,
              "headline": "每分钟平均活跃会话最高 700.00（10:03，主要是 app-a 690.00）",
              "headers": ["分钟", "平均活跃会话（合计）", "主要应用（平均活跃会话）"],
              "rows": [[m, v, "app-a %s" % v] for m, v in _MINUTES]}],
    "findings": [],
}

TOP = [{"sql_id": str(1001 + n), "query": "SELECT %d" % n, "calls": 3, "total_sec": 1.5, "avg_ms": 500.0, "rows": 3,
        "cpu_sec": 1.0, "io_sec": 0.1, "rows_written": 0, "user": "u1"} for n in range(12)]


def _cats(items):
    return {(i["category"], i["metric"]) for i in items}


def test_default_is_headlines_and_findings_with_severity():
    items = skillrecord.convert("gaussdb-health", HEALTH)
    assert _cats(items) == {("Connections", "概况"), ("Storage Usage", "概况"), ("Connections", "连接使用率")}
    finding = next(i for i in items if i["metric"] == "连接使用率")
    assert finding["severity"] == 2 and finding["kind"] == "measured" and finding["objects"] == ["实例"]
    assert all(i["severity"] == 0 for i in items if i is not finding)
    assert all("detail" not in i for i in items)


def test_dims_add_rows_of_the_named_dimension_only():
    items = skillrecord.convert("gaussdb-health", HEALTH, dims=["connections"])
    rows = [i for i in items if i["category"] == "Connections" and i["metric"].startswith("会话数")]
    assert [(i["metric"], i["value"], i["severity"]) for i in rows] == [("会话数（active）", "30", 0),
                                                                        ("会话数（idle）", "920", 0)]
    assert not [i for i in items if i["category"] == "Storage Usage" and i["metric"] != "概况"]
    assert len(skillrecord.convert("gaussdb-health", HEALTH, dims=["*"])) == len(items) + 1


def test_dims_is_keyword_only():
    with pytest.raises(TypeError):
        skillrecord.convert("gaussdb-health", HEALTH, ["Connections"])


def test_minute_series_default_is_the_headline_and_dims_keep_the_peak():
    default = skillrecord.convert("gaussdb-memanalyze", MEM_HIST)
    assert [(i["metric"], i["value"]) for i in default] == [("概况", MEM_HIST["dims"][0]["headline"])]
    rows = [i for i in skillrecord.convert("gaussdb-memanalyze", MEM_HIST, dims=["时段内的活跃会话"])
            if i["metric"] == "平均活跃会话（合计）"]
    assert len(rows) == 10 and ("700.00", "2026-03-01 10:03:00") in [(i["value"], i["ts"]) for i in rows]
    assert [i["ts"] for i in rows] == sorted(i["ts"] for i in rows)
    assert {"2026-03-01 10:00:00", "2026-03-01 10:01:00"}.isdisjoint(i["ts"] for i in rows)   # 最低的两分钟让位


def test_unknown_dimension_is_an_error_listing_the_choices():
    with pytest.raises(skillrecord.RecordError) as exc:
        skillrecord.convert("gaussdb-health", HEALTH, dims=["Replication / Standby"])
    assert "Connections" in str(exc.value) and "Storage Usage" in str(exc.value)


def test_detail_dims_lists_what_is_held_back():
    assert skillrecord.detail_dims("gaussdb-health", HEALTH) == ["Connections", "Storage Usage"]
    assert skillrecord.detail_dims("gaussdb-topsql", TOP) == ["Top SQL（累计）"]


def test_topsql_keeps_the_top_five_and_dims_give_at_most_ten():
    items = skillrecord.convert("gaussdb-topsql", TOP)
    assert sorted({i["objects"][0] for i in items}) == ["1001", "1002", "1003", "1004", "1005"]
    assert {"calls", "total_sec", "avg_ms", "cpu_sec", "io_sec"} <= {i["metric"] for i in items}
    every = skillrecord.convert("gaussdb-topsql", TOP, dims=["top sql"])          # 不分大小写,括号限定可省
    assert len({i["objects"][0] for i in every}) == 10


def test_registered_converters_match_the_record_allowlist():
    """放行 record 的技能与有转换规则的技能一一对应:放行了却转不了、能转却没放行,都是漏登记。"""
    from common.evidence import skillrec
    assert skillrecord.supported() == sorted(skillrec.SKILLS)
    assert {"gaussdb-lockwait", "gaussdb-wdr", "gaussdb-explain", "gaussdb-sqltune", "gaussdb-changes",
            "gaussdb-waitevent", "gaussdb-vacuum", "gaussdb-procinfo", "gaussdb-slowsql"} <= set(skillrecord.supported())
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert("gaussdb-login", {})
    with pytest.raises(skillrecord.RecordError):                # 顶层类型不对不猜
        skillrecord.convert("gaussdb-slowsql", {"rows": []})
