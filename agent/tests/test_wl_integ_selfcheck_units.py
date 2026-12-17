"""部署自检的白名单取数三项(v1.7.1):清单带不带正文、可执行条目数、不予执行条目数(按原因),另有开关与宽口径条目包。

统计来自 gaussdb-whitelist 的同一份 doctor(common/wl/doctor.summarize(runner)),这里用桩核对自检怎么说:
  · 带正文 → ✓;不带正文 → ！(本行自有条目因正文不可见不予执行,我方与宽口径条目不受影响,找中间件团队让清单返回 cmd);
  · 可执行 0 条 → ！并找中间件团队;不予执行按原因列数目;统计本身出错只记这一项 ✕,报告照常;
  · 宽口径条目包没导全 → ！,点名缺的几条、在哪份增量里新增、可选导入;开关写错 → ！找部署方;
  · 白名单取数模块读不到(技能包没装全)→ ！找部署方。
"""
import importlib.util
import pathlib
import sys
import types

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.modules.pop("render", None)
sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("selfcheck_wl_under_test", _SCRIPTS / "selfcheck.py")
sc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sc
_spec.loader.exec_module(sc)
sys.path.remove(str(_SCRIPTS))

import common.wl  # noqa: E402

INFO = {"total": 210, "by_type": {"SQL": 170, "API": 40, "PYTHON": 0}, "with_body": True, "runnable": 150,
        "not_runnable": {"不是 SQL": 40, "执行计划类": 8, "只读判定不过": 2, "正文未知": 0},
        "origin": {"ours": 163, "adhoc": 20, "site": 27}}


class _Client:
    def __init__(self, names):
        self.names = set(names)

    def registered(self, name):
        return name in self.names


class _Runner:
    def __init__(self, names=()):
        self.client = _Client(names)


class _Registry:
    def __init__(self, names):
        self._names = list(names)

    def names(self):
        return list(self._names)


ADHOC = ["adhoc.activity", "adhoc.locks", "adhoc.db_conflicts"]


def _doctor(monkeypatch, info=None, error=None):
    def summarize(runner):
        if error:
            raise error
        return dict(info or INFO)
    fake = types.ModuleType("common.wl.doctor")
    fake.summarize = summarize
    monkeypatch.setitem(sys.modules, "common.wl.doctor", fake)
    monkeypatch.setattr(common.wl, "doctor", fake, raising=False)


def _items(monkeypatch, info=None, names=ADHOC, registry=ADHOC + ["health.overview"], error=None):
    _doctor(monkeypatch, info, error)
    return {i.what: i for i in sc.check_wl(_Runner(names), _Registry(registry))}


def test_a_full_whitelist_is_all_ticks(monkeypatch):
    items = _items(monkeypatch)
    assert [i.mark for i in items.values()] == [sc.OK] * 5
    assert "可执行 150 条(清单共 210 条;按来源:我方登记 163、宽口径 20、本行自有 27)" in items["白名单可执行条目"].detail
    refused = items["白名单不予执行条目"].detail
    assert refused.startswith("共 50 条(不是 SQL 40 条、执行计划类 8 条、只读判定不过 2 条)") and "正文未知" not in refused
    assert items["宽口径条目包"].detail == "3 条都已导入"
    assert items["白名单取数开关"].detail.startswith("模式 full")


def test_no_bodies_is_a_partial_limit_and_nothing_runnable_too(monkeypatch):
    items = _items(monkeypatch, dict(INFO, with_body=False))
    body = items["白名单清单正文"]
    assert body.mark == sc.WARN and body.owner == sc.MIDDLEWARE
    assert "本行自有条目因正文不可见不予执行" in body.detail and "我方登记与宽口径条目不受影响" in body.detail
    assert "GRMP 在命令清单接口返回 cmd" in body.detail
    empty = _items(monkeypatch, dict(INFO, runnable=0, not_runnable={}))
    assert empty["白名单可执行条目"].mark == sc.WARN and empty["白名单可执行条目"].owner == sc.MIDDLEWARE
    assert empty["白名单不予执行条目"].detail == "没有"


def test_missing_adhoc_entries_are_named_with_their_delta(monkeypatch):
    monkeypatch.setattr(sc.stale, "delta_of", lambda f: "scripts-delta-20261216.sql")
    item = _items(monkeypatch, names=ADHOC[:1])["宽口径条目包"]
    assert item.mark == sc.WARN and item.owner == sc.MIDDLEWARE
    assert "未导入 2 条(共 3 条):adhoc.db_conflicts、adhoc.locks" in item.detail
    assert "(本版在 scripts-delta-20261216.sql 里新增)" in item.detail and sc.WL_OPTIONAL in item.detail


def test_no_adhoc_definitions_means_no_adhoc_line(monkeypatch):
    assert "宽口径条目包" not in _items(monkeypatch, registry=["health.overview"])


def test_a_statistics_error_is_one_cross_and_the_rest_still_reports(monkeypatch):
    items = _items(monkeypatch, error=RuntimeError("清单取不到"))
    assert items["白名单清单正文"].mark == sc.FAIL and "清单取不到" in items["白名单清单正文"].detail
    assert items["白名单取数开关"].mark == sc.OK


def test_misspelled_switches_are_flagged_for_the_deployer(monkeypatch):
    monkeypatch.setenv("GSDB_WL_BUDGET", "3,4")
    item = _items(monkeypatch)["白名单取数开关"]
    assert item.mark == sc.WARN and item.owner == sc.DEPLOY and "3,4,2" in item.detail


def test_a_missing_whitelist_module_is_a_deploy_warning(monkeypatch):
    monkeypatch.setitem(sys.modules, "common.wl.doctor", None)
    monkeypatch.delattr(common.wl, "doctor", raising=False)
    (item,) = sc.check_wl(_Runner(), _Registry([]))
    assert item.mark == sc.WARN and item.owner == sc.DEPLOY and "没装全" in item.detail


def test_main_adds_the_whitelist_items_in_middleware_mode():
    text = (_SCRIPTS / "selfcheck.py").read_text(encoding="utf-8")
    assert 'items += _safe("白名单取数", check_wl, runner, registry)' in text


def test_the_real_delta_data_names_where_the_adhoc_pack_was_added(monkeypatch):
    """不打桩:common/grmp/deltas.py 登记了 1.7.1 的增量,自检据它说宽口径条目在哪份里新增。"""
    from common.grmp import deltas
    from common.grmp.registry import Registry
    adhoc = sorted(n for n in Registry().names() if n.startswith(sc.ADHOC_PREFIX))
    assert len(adhoc) == 20
    newest = next(d for d in deltas.DELTAS if set(adhoc) <= set(d.added))
    item = _items(monkeypatch, names=adhoc[:5], registry=adhoc)["宽口径条目包"]
    assert "未导入 15 条(共 20 条)" in item.detail and "(本版在 %s 里新增)" % newest.file in item.detail


def test_the_business_db_trial_treats_unimported_adhoc_entries_as_optional():
    from dataclasses import replace as _replace
    from common.config import Connection
    from common.grmp import routing
    from common.grmp.registry import Registry
    adhoc = sorted(n for n in routing.BUSINESS_DB_SCRIPTS if n.startswith(sc.ADHOC_PREFIX))
    assert adhoc, "宽口径业务库条目在切库名单里"

    class Client:
        def registered(self, name):
            return not name.startswith(sc.ADHOC_PREFIX)

    class Runner:
        client = Client()

        def run(self, name, values=None):
            return [{"x": "1"}]

    conn = Connection(name="c", type="gaussdb", host="h", port=1, database="d", user="u", driver="grmp", route_db="d")
    rows = {r[0]: r for r in sc.trial_business(_replace(conn, compat="A"), Runner(), Registry())}
    for name in adhoc:
        assert rows[name][1] == sc.SKIP and rows[name][2] == sc.ADHOC_NOT_IMPORTED, rows[name]
