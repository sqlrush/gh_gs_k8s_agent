"""技能实测转台账条目 · changes(common/skillrecord/changes.py,对应 gaussdb-changes --format json)。

钉住:各类变更条数直接记、0 也记,没取到(null)记「不可用」不当成 0;实例启动 / 统计重置时刻按那一刻给口径;
DDL 与统计 / 回收按行自带时刻给口径、对象是「模式.名字」,账号只进摘要;GUC 差异的口径是快照区间、对象是参数名;
参数覆盖是此刻状态;每类前 DEFAULT_ROWS 行直接记、其后是逐行明细;白名单发现带严重度;数字原样;
形状不对抛 RecordError;客户端地址不进台账。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import changes  # noqa: E402
from common.skillrecord.base import DETAIL_KEY, RecordError  # noqa: E402


def _payload(**over):
    base = {"hours": 6, "start_time": "2030-01-02 03:00:00", "stats_reset": "2030-01-02 03:00:05",
            "restarted_within_window": False, "ddl_count": 0, "stats_count": 0, "config_diff_count": 0,
            "ddl_items": [], "stats_items": [], "config_diffs": [], "timeline": [], "skipped_items": [],
            "stale_findings": [], "new_index_scans": {}, "hints": ["解读提示,不是实测"]}
    return dict(base, **over)


def _by(items, category, metric=None):
    return [i for i in items if i["category"] == category and (metric is None or i["metric"] == metric)]


def test_zero_counts_are_measured_and_null_counts_are_unavailable():
    items = changes.convert(_payload(stats_count=None, skipped_items=["统计/回收更新没取到(超时)"]))
    ddl = _by(items, changes.CAT_OVERVIEW, "DDL 条数")
    assert ddl and ddl[0]["value"] == 0 and ddl[0]["objects"] == ["实例"]
    assert "近 6 小时回溯窗口" in ddl[0]["scope"] and ddl[0]["ts"] == ""
    assert not _by(items, changes.CAT_OVERVIEW, "统计/回收更新表数")
    unavailable = [i["value"] for i in _by(items, changes.CAT_OVERVIEW, changes.UNAVAILABLE)]
    assert "统计/回收更新表数没取到" in unavailable and "统计/回收更新没取到(超时)" in unavailable


def test_start_and_reset_moments_use_their_own_time():
    items = changes.convert(_payload(restarted_within_window=True))
    start = [i for i in items if i["metric"].startswith("实例启动时刻")][0]
    assert "期间重启过" in start["metric"] and start["value"] == "2030-01-02 03:00:00"
    assert start["ts"] == "2030-01-02 03:00:00"
    reset = _by(items, changes.CAT_OVERVIEW, "统计重置时刻")[0]
    assert reset["ts"] == "2030-01-02 03:00:05"


def test_ddl_row_object_time_and_account_only_in_summary():
    row = {"object_type": "i", "schema_name": "public", "object_name": "idx_demo", "creator": "dba_demo",
           "ctime": "2030-01-02 04:10:00", "mtime": "2030-01-02 04:12:00", "is_primary": "0"}
    item = _by(changes.convert(_payload(ddl_count=1, ddl_items=[row])), changes.CAT_DDL)[0]
    assert item["objects"] == ["public.idx_demo"]
    assert (item["metric"], item["value"], item["ts"]) == ("修改时刻", "2030-01-02 04:12:00", "2030-01-02 04:12:00")
    assert "账号=dba_demo" in item["summary"] and "创建时刻=2030-01-02 04:10:00" in item["summary"]
    assert "dba_demo" not in item["objects"]


def test_ddl_without_mtime_falls_back_to_ctime():
    row = {"object_type": "r", "schema_name": "public", "object_name": "t_demo", "ctime": "2030-01-02 04:10:00"}
    item = _by(changes.convert(_payload(ddl_items=[row])), changes.CAT_DDL)[0]
    assert (item["metric"], item["value"]) == ("创建时刻", "2030-01-02 04:10:00")


def test_stats_rows_keep_raw_values_and_latest_time_scope():
    row = {"schema_name": "public", "table_name": "t_demo", "total_bytes": "81920", "n_live_tup": "1200",
           "n_dead_tup": "30", "last_analyze": "2030-01-02 04:00:00", "last_autoanalyze": "2030-01-02 04:20:00",
           "last_vacuum": "", "last_autovacuum": "", "reltuples": "0", "relpages": "1", "curpages": "40"}
    items = _by(changes.convert(_payload(stats_items=[row])), changes.CAT_STATS)
    metrics = {i["metric"]: i["value"] for i in items}
    assert metrics["n_live_tup"] == "1200" and metrics["reltuples"] == "0" and metrics["curpages"] == "40"
    assert "last_vacuum" not in metrics
    assert {i["ts"] for i in items} == {"2030-01-02 04:20:00"}
    assert all(i["objects"] == ["public.t_demo"] and not i.get(DETAIL_KEY) for i in items)


def test_guc_diff_object_is_param_and_scope_is_snapshot_range():
    row = {"param_name": "work_mem", "old_val": "4096", "new_val": "65536", "unit": "kB", "context": "user"}
    item = _by(changes.convert(_payload(config_diff_count=1, config_diffs=[row])), changes.CAT_GUC)[0]
    assert item["objects"] == ["work_mem"] and item["metric"] == "新值" and item["value"] == "65536"
    assert "旧值=4096" in item["summary"] and "快照之间" in item["scope"] and item["ts"] == ""


def test_overrides_are_current_state_and_role_is_not_an_object():
    row = {"scope": "用户 role_demo（所有库）", "db": "", "role": "role_demo", "per_db": False, "per_role": True,
           "param": "statement_timeout", "value": "0", "kind": "其他"}
    item = _by(changes.convert(_payload(db_role_overrides=[row])), changes.CAT_OVERRIDES)[0]
    assert item["objects"] == ["statement_timeout"] and item["value"] == "0"
    assert "role_demo" in item["summary"] and "没有设置时间" in item["scope"]


def test_rows_after_default_are_detail_up_to_limit():
    rows = [{"param_name": "p_%d" % n, "old_val": "1", "new_val": str(n)} for n in range(15)]
    items = _by(changes.convert(_payload(config_diffs=rows)), changes.CAT_GUC)
    direct = [i for i in items if not i.get(DETAIL_KEY)]
    assert [i["objects"][0] for i in direct] == ["p_0", "p_1", "p_2"][:changes.DEFAULT_ROWS]
    assert len(items) == 10                                # DETAIL_ROW_LIMIT
    assert all(i.get(DETAIL_KEY) for i in items[changes.DEFAULT_ROWS:])


def test_new_index_scans_and_unavailable_reason():
    items = changes.convert(_payload(new_index_scans={"public.idx_demo": "0"},
                                     new_index_scans_unavailable="一个模式没取到(超时)"))
    scans = _by(items, changes.CAT_INDEX_SCANS)
    assert scans[0]["objects"] == ["public.idx_demo"] and scans[0]["value"] == "0"
    assert "自统计重置以来" in scans[0]["scope"]
    assert scans[1]["metric"] == changes.UNAVAILABLE


def test_stale_findings_keep_severity_and_hints_are_not_recorded():
    f = {"dimension": "白名单", "code": "WL_STALE", "severity": 2, "metric": "脚本版本", "value": "旧",
         "threshold": "新", "evidence": "白名单里的脚本是旧版本", "sql_id": "", "skill": ""}
    items = changes.convert(_payload(stale_findings=[f]))
    found = [i for i in items if i["severity"] == 2]
    assert found and found[0]["metric"] == "脚本版本"
    assert not any("解读提示" in i["summary"] for i in items)


def test_address_like_values_stay_out_of_summary():
    row = {"object_type": "r", "schema_name": "public", "object_name": "t_demo", "creator": "10.0.0.1",
           "mtime": "2030-01-02 04:12:00"}
    item = _by(changes.convert(_payload(ddl_items=[row])), changes.CAT_DDL)[0]
    assert "10.0.0.1" not in item["summary"]


@pytest.mark.parametrize("payload", [[], {"not": "changes"}, {"hours": 6, "ddl_items": "x"}])
def test_wrong_shape_raises(payload):
    with pytest.raises(RecordError):
        changes.convert(payload)
