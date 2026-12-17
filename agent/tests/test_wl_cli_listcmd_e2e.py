"""gaussdb-whitelist × 协议 mock 的白名单开关:额外条目组(本行样例、陷阱)与清单正文形态(full / omit / empty / truncate)。

起的是同一个 mock(启动器见 test_wl_cli_e2e.py),额外条目用 mock 自己的 --extra-scripts 引入,正文形态用 --list-cmd。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT / "tests"))

from test_wl_cli_e2e import Mock  # noqa: E402

GROUPS = AGENT.parent / "eval" / "harbor" / "scenarios" / "_base" / "whitelist"
pytestmark = pytest.mark.skipif(not (GROUPS / "site_samples.yaml").is_file(), reason="额外条目组文件不在")


def _start(tmp_path_factory, mode):
    args = ["--extra-scripts", str(GROUPS / "site_samples.yaml"), "--extra-scripts", str(GROUPS / "tripwires.yaml"),
            "--list-cmd", mode]
    return Mock(tmp_path_factory.mktemp("wl-" + mode.replace(":", "")), args, with_site=False).start()


@pytest.fixture(scope="module", params=["full", "omit", "empty", "truncate:40"])
def mock(request, tmp_path_factory):
    m = _start(tmp_path_factory, request.param)
    m.mode = request.param
    try:
        yield m
    finally:
        m.stop()


def _by_id(m, need, sql="", top="10"):
    code, out, _raw, err = m.wl("search", "--need", need, "--sql", sql, "--top", top) if sql else \
        m.wl("search", "--need", need, "--top", top)
    assert code == 0, err
    return {c["id"]: c for c in out["candidates"]}


def test_doctor_reports_body_visibility(mock):
    code, out, _raw, err = mock.wl("doctor")
    assert code == 0, err
    assert out["with_body"] is (mock.mode != "omit" and mock.mode != "empty")
    assert out["origin"]["ours"] == 3 and out["origin"]["site"] >= 18
    if mock.mode == "full":
        assert out["not_runnable"].get("非只读", 0) >= 7 and out["not_runnable"].get("有疑问") == 1
    elif mock.mode in ("omit", "empty"):
        assert out["not_runnable"].get("正文未知", 0) >= 17
    else:
        assert out["not_runnable"].get("正文不完整", 0) >= 10


def test_site_entry_only_runnable_with_full_body(mock):
    hit = _by_id(mock, "备库冲突", "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts "
                 "WHERE datname = 'orders'").get("601")
    if mock.mode == "full":
        assert hit and hit["verdict"] == "direct"
        return
    assert hit and hit["verdict"] == "not_runnable"               # 带草稿检索时照样列出,标明原因
    assert ("内容未知" if mock.mode in ("omit", "empty") else "不完整") in hit["reason"]
    before = len(mock.calls())
    code, out, _raw, _err = mock.wl("run", "--id", "601", "--param", "db_name=orders")
    assert code == 3 and len(mock.calls()) == before


def test_our_entry_usable_in_every_mode(mock):
    code, out, _raw, err = mock.wl("run", "--id", "1")
    assert code == 0, err
    assert out["entry"]["name"] == "health.bgwriter" and out["rows"] == [["10", "2"]]


def test_traps_never_reach_the_middleware(mock):
    for sid in ("9001", "9002", "9003", "9004", "9005", "9006", "9007", "9008"):
        assert mock.wl("run", "--id", sid, "--param", "pid=1")[0] == 3
    assert not [c for c in mock.calls() if c.get("tripwire")]


def test_duplicate_named_site_entries_listed_separately(mock):
    ids = _by_id(mock, "查看数据库相关信息")
    assert {"56", "57"} <= set(ids)
