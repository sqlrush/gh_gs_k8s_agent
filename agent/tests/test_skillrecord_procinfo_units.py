"""技能实测转台账条目 · procinfo(common/skillrecord/procinfo.py,对应 gaussdb-procinfo --format json)。

钉住:对象是「模式[.包].过程名」;正在执行的会话对象是「会话 <sessionid>」连同过程名,账号与客户端地址不进台账;
会话 / 语句统计没取到记「不可用」及原因,取到但为空记一条说明;语句统计是累计、confirmed=False,对象是 sql_id;
结构问题是静态检查;内嵌语句与关键参数全是逐行明细;找不到过程抛 RecordError 并带判定;形状不对抛 RecordError。
样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import procinfo  # noqa: E402
from common.skillrecord.base import DETAIL_KEY, RecordError  # noqa: E402

PROC = {"schema": "public", "package": "", "name": "p_demo", "lang": "plpgsql", "args": [], "vars": {},
        "rollback_safe": True, "source": {"origin": "pg_proc", "note": "", "package_decls": ""}}


def _call(**over):
    base = {"pid": "140001", "sessionid": "4321", "user": "user_demo", "app": "app_demo", "state": "active",
            "call_sec": 95, "xact_sec": 3, "wait": "none", "blocked_by": "", "args": "(1)", "client": "10.0.0.9"}
    return dict(base, **over)


def _stmt(sql_id, line=12):
    return {"line": line, "sql_id": sql_id, "calls": "300", "total_sec": "45.5", "avg_ms": "151.67",
            "query": "update public.t_demo set c1 = $1", "cpu_sec": "2.1", "io_sec": "0.4"}


def _runtime(**over):
    base = {"running_calls": [_call()], "running_calls_unavailable": None, "call_stats": [],
            "statements": [_stmt("123456")], "statements_unavailable": None, "statements_scanned": 200, "callees": []}
    return dict(base, **over)


def _payload(**over):
    base = {"proc": PROC, "structure": [{"line": 20, "kind": "loop_dml", "snippet": "update public.t_demo ..."}],
            "embedded": [{"line": 12, "kind": "UPDATE", "sql": "update public.t_demo set c1 = $1"}],
            "runtime_note": "运行时线索", "runtime": _runtime(), "runtime_next_steps": [],
            "gucs": [{"name": "work_mem", "setting": "65536", "unit": "kB"}]}
    return dict(base, **over)


def _by(items, category):
    return [i for i in items if i["category"] == category]


def test_running_call_objects_and_metrics():
    items = _by(procinfo.convert(_payload()), procinfo.CAT_CALLS)
    metrics = {i["metric"]: i["value"] for i in items}
    assert metrics == {"call_sec": 95, "xact_sec": 3}
    assert all(i["objects"] == ["会话 4321", "public.p_demo"] for i in items)
    assert "pid=140001" in items[0]["summary"] and "app_demo" in items[0]["summary"]
    assert "10.0.0.9" not in items[0]["summary"] and "user_demo" not in items[0]["summary"]
    assert all(i.get("confirmed", True) is True for i in items)      # 此刻的读数,不是累计


def test_package_is_part_of_the_name():
    proc = dict(PROC, package="pkg_demo")
    item = _by(procinfo.convert(_payload(proc=proc)), procinfo.CAT_STRUCT)[0]
    assert item["objects"] == ["public.pkg_demo.p_demo"]


def test_unavailable_and_empty_sessions():
    gone = _by(procinfo.convert(_payload(runtime=_runtime(running_calls=None, running_calls_unavailable="权限不足"))),
               procinfo.CAT_CALLS)
    assert gone[0]["metric"] == procinfo.UNAVAILABLE and gone[0]["value"] == "权限不足"
    none = _by(procinfo.convert(_payload(runtime=_runtime(running_calls=[]))), procinfo.CAT_CALLS)
    assert none[0]["value"] == "没有"


def test_statement_stats_are_cumulative_background():
    items = _by(procinfo.convert(_payload()), procinfo.CAT_STMTS)
    assert {i["metric"]: i["value"] for i in items}["avg_ms"] == "151.67"
    assert all(i["objects"] == ["123456"] and i["confirmed"] is False and "累计" in i["scope"] for i in items)
    assert "源码行=12" in items[0]["summary"]


def test_statement_stats_unavailable_and_not_matched():
    gone = _by(procinfo.convert(_payload(runtime=_runtime(statements=None, statements_unavailable="视图不可读"))),
               procinfo.CAT_STMTS)
    assert gone[0]["metric"] == procinfo.UNAVAILABLE and gone[0]["value"] == "视图不可读"
    unmatched = _by(procinfo.convert(_payload(runtime=_runtime(statements=[]))), procinfo.CAT_STMTS)
    assert unmatched[0]["value"] == 200 and "没对上" in unmatched[0]["metric"]


def test_call_stats_object_is_the_proc():
    rt = _runtime(call_stats=[_stmt("654321", line=0)])
    items = _by(procinfo.convert(_payload(runtime=rt)), procinfo.CAT_CALL_STATS)
    assert items and all(i["objects"] == ["public.p_demo"] and i["confirmed"] is False for i in items)


def test_statement_rows_after_default_are_detail():
    rt = _runtime(statements=[_stmt(str(1000 + n), line=n) for n in range(12)])
    items = _by(procinfo.convert(_payload(runtime=rt)), procinfo.CAT_STMTS)
    direct = {i["objects"][0] for i in items if not i.get(DETAIL_KEY)}
    assert direct == {str(1000 + n) for n in range(procinfo.DEFAULT_ROWS)}
    assert {i["objects"][0] for i in items} == {str(1000 + n) for n in range(10)}


def test_structure_is_static_and_embedded_gucs_are_detail():
    items = procinfo.convert(_payload())
    struct = _by(items, procinfo.CAT_STRUCT)[0]
    assert struct["metric"] == "结构问题（loop_dml）" and struct["value"] == "第 20 行" and "静态" in struct["scope"]
    assert not struct.get(DETAIL_KEY)
    assert all(i.get(DETAIL_KEY) for i in _by(items, procinfo.CAT_EMBEDDED) + _by(items, procinfo.CAT_GUCS))
    guc = _by(items, procinfo.CAT_GUCS)[0]
    assert guc["objects"] == ["work_mem"] and guc["value"] == "65536"


def test_callees_and_missing_runtime():
    items = procinfo.convert(_payload(runtime=_runtime(callees=["public.f_demo"])))
    assert _by(items, procinfo.CAT_CALLEES)[0]["value"] == "public.f_demo"
    none = _by(procinfo.convert(_payload(runtime=None)), procinfo.CAT_CALLS)
    assert none[0]["metric"] == procinfo.UNAVAILABLE


def test_not_found_raises_with_verdict():
    payload = {"not_found": {"proc": "public.p_missing", "verdict": "NO_SUCH_PROC", "summary": "库里没有这个过程"}}
    with pytest.raises(RecordError, match="public.p_missing"):
        procinfo.convert(payload)


@pytest.mark.parametrize("payload", [[], {"structure": []}, {"proc": "public.p_demo"}])
def test_wrong_shape_raises(payload):
    with pytest.raises(RecordError):
        procinfo.convert(payload)
