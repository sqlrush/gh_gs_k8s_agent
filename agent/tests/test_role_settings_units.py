"""库级 / 用户级参数覆盖(config.db_role_settings,1.6.1)。不连库。

钉住:脚本本身(只读、postgres 库、用户名不靠 PG_ROLES)、解析(按第一个 = 拆)、作用范围(取不到名字不能写成「所有」)、
计划类 / 内存类点名、接进参数体检(含 JSON、降级、白名单没登记)与变更追溯(概要不被截掉、降级、首诊包不受影响)、
展示文字不构成参数修改建议。
"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-config" / "scripts"

for _m in ("audit", "baseline", "render", "config"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import baseline as B  # noqa: E402
import config as C  # noqa: E402
import render as R  # noqa: E402
from common import guc_policy as gp  # noqa: E402
from common import role_settings as RS  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.safe_call import SafeResult  # noqa: E402
from common.triage import changes as CH  # noqa: E402

SCRIPT = "config.db_role_settings"


def _o(setting, db="", role="", per_db=None, per_role=None):
    return {"db_name": db, "role_name": role, "per_db": "1" if (per_db if per_db is not None else bool(db)) else "0",
            "per_role": "1" if (per_role if per_role is not None else bool(role)) else "0", "setting": setting}


_ROWS = [
    _o("search_path=app, public", db="appdb"),
    _o("work_mem=1GB", role="report_user"),
    _o("enable_nestloop=off", db="appdb"),
    _o("statement_timeout=0", db="appdb", role="batch"),
]


def _setting(name, value, unit="", category="", source="configuration file"):
    return {"name": name, "setting": value, "unit": unit, "vartype": "", "boot_val": value, "reset_val": value,
            "context": "user", "source": source, "min_val": "", "max_val": "", "enumvals": "",
            "category": category, "short_desc": ""}


_ST = B.to_settings([_setting("work_mem", "65536", "kB", "Resource Usage / Memory"),
                     _setting("enable_nestloop", "on", "", "Query Tuning / Planner Method Configuration"),
                     _setting("search_path", "\"$user\",public", "", "Client Connection Defaults / Statement Behavior"),
                     _setting("statement_timeout", "0", "ms", "Client Connection Defaults / Statement Behavior")])


# ---------------------------------------------------------------- 脚本本身

def test_script_is_readonly_in_postgres_and_reads_the_shared_catalog():
    rec = Registry().find(SCRIPT)
    assert rec.readonly is True and rec.database_type == routing.POSTGRES and not routing.is_business(SCRIPT)
    sql = rec.script_content
    assert "pg_db_role_setting" in sql and "unnest(setconfig)" in sql
    assert "pg_get_userbyid(s.setrole)" in sql and "pg_roles" not in sql, "PG_ROLES 对非管理员只显示本人"
    assert "per_db" in sql and "per_role" in sql


def test_skill_names_the_script_in_full_so_it_ships():
    assert C.OVERRIDES_SCRIPT == RS.SCRIPT == SCRIPT
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-login" / "scripts"))
    from selfcheck import used_names
    assert SCRIPT in used_names(Registry())


# ---------------------------------------------------------------- 解析与归类

def test_parse_splits_on_the_first_equals_and_keeps_the_rest_of_the_value():
    items = RS.parse([_o("search_path=a=b, \"x,y\"", db="appdb"), _o("Work_Mem = 64MB", role="u"), _o("garbage")])
    assert [(o.name, o.value) for o in items] == [("work_mem", "64MB"), ("search_path", "a=b, \"x,y\"")]


def test_plan_and_memory_overrides_come_first():
    items = RS.parse(_ROWS)
    assert [(o.name, o.kind) for o in items][:2] == [("enable_nestloop", RS.PLAN), ("work_mem", RS.MEMORY)]


@pytest.mark.parametrize("name,category,kind", [
    ("enable_nestloop", "", RS.PLAN), ("enable_hashjoin", "Query Tuning / Planner Method Configuration", RS.PLAN),
    ("random_page_cost", "", RS.PLAN), ("query_dop", "", RS.PLAN),
    ("work_mem", "", RS.MEMORY), ("maintenance_work_mem", "", RS.MEMORY), ("query_mem", "", RS.MEMORY),
    ("enable_stmt_track", "", RS.OTHER),                  # 可观测性开关,不是计划类
    ("enable_seqscan_fake", "Statistics / Monitoring", RS.OTHER),
    ("search_path", "", RS.OTHER), ("statement_timeout", "", RS.OTHER),
])
def test_kind_of(name, category, kind):
    assert RS.kind_of(name, category) == kind


def test_scope_never_turns_an_unreadable_name_into_everyone():
    got = {o.name: o for o in RS.parse([
        _o("a=1", db="appdb"), _o("b=1", role="u1"), _o("c=1", db="appdb", role="u1"),
        _o("d=1", role="", per_role=True)])}
    db_only, role_only, both, hidden = got["a"], got["b"], got["c"], got["d"]
    assert RS.scope_text(db_only) == "库 `appdb`的所有用户"
    assert RS.scope_text(role_only) == "用户 `u1`（所有库）"
    assert RS.scope_text(both) == "用户 `u1` 在库 `appdb`上"
    assert "取不到" in RS.scope_text(hidden) and "所有" not in RS.scope_text(hidden).split("（")[0]


def test_secret_like_values_are_hidden():
    o, = RS.parse([_o("my_password=s3cr3t", role="u")])
    assert o.shown_value == "[已隐去]"
    assert "s3cr3t" not in RS.markdown_section((o,)) and "s3cr3t" not in "\n".join(RS.brief_lines((o,), 5))


# ---------------------------------------------------------------- 展示

def test_section_says_these_override_the_instance_and_names_plan_and_memory_ones():
    sec = RS.markdown_section(RS.parse(_ROWS), instance=lambda n: "`on`" if n == "enable_nestloop" else "")
    assert "覆盖实例级值" in sec and "新建连接" in sec and "重连" in sec
    assert "会话里 SET 的值只在那个会话里可见" in sec
    assert "用户在某库 > 用户 > 库 > 实例级配置" in sec
    plan = sec.index("**计划类参数被覆盖")
    assert "enable_nestloop=off" in sec[plan:] and "执行计划" in sec[plan:]
    assert "**内存类参数被覆盖" in sec and "work_mem=1GB" in sec
    assert "| 库 `appdb`的所有用户 | `enable_nestloop` | `off` | `on` | 计划类 |" in sec


def test_section_when_there_are_none_and_when_it_cannot_be_read():
    assert "没有库级或用户级参数覆盖" in RS.markdown_section(())
    gone = RS.markdown_section((), note="脚本 config.db_role_settings 在中间件白名单里没有登记")
    assert "取不到" in gone and "不等于没有覆盖" in gone and "没有库级或用户级参数覆盖" not in gone


def test_brief_lines_cap_and_say_there_is_no_timestamp():
    lines = RS.brief_lines(RS.parse(_ROWS), 2)
    assert len(lines) == 1 + 2 + 1
    assert "enable_nestloop=off" in lines[1] and "（计划类）" in lines[1]
    assert "没有设置时间" in lines[-1] and "还有 2 条" in lines[-1]
    assert RS.brief_lines((), 3) == []


def test_display_text_is_not_parameter_advice():
    """展示的是现状:不能让参数允许清单的守卫认成「建议修改某参数」。"""
    items = RS.parse(_ROWS)
    texts = [RS.markdown_section(items), RS.markdown_section(()), RS.markdown_section((), note="x"),
             "\n".join(RS.brief_lines(items, 10))]
    for t in texts:
        assert gp.violations(t) == [], gp.violations(t)


# ---------------------------------------------------------------- 接进参数体检

class _Runner:
    def __init__(self, overrides=None, fail=None):
        self.overrides, self.fail, self.calls = overrides if overrides is not None else _ROWS, fail, []

    def run(self, script, values=None):
        self.calls.append(script)
        if script == C.SETTINGS_SCRIPT:
            return [_setting(n, s.raw, s.unit, s.category) for n, s in _ST.items()]
        if script == SCRIPT:
            if self.fail:
                raise self.fail
            return self.overrides
        raise AssertionError(script)


def test_config_collects_overrides_with_categories_from_pg_settings():
    items, note = C.collect_overrides(_Runner(), _ST)
    assert note == "" and items[0].name == "enable_nestloop" and items[0].kind == RS.PLAN


def test_config_degrades_when_the_script_fails():
    items, note = C.collect_overrides(_Runner(fail=QueryError("permission denied for relation pg_db_role_setting")), _ST)
    assert items == () and "permission denied" in note
    out = R.report(_ST, [], [], overrides=items, overrides_note=note)
    assert "库级 / 用户级参数覆盖取不到" in out and "不等于没有覆盖" in out
    assert "未发现上述三类问题" in out, "参数体检本身照常"


def test_config_report_shows_overrides_with_the_instance_value():
    items, _ = C.collect_overrides(_Runner(), _ST)
    out = R.report(_ST, [], [], overrides=items, self_affected=["work_mem"])
    sec = out[out.index("## 库级 / 用户级参数覆盖"):]
    assert "`work_mem` | `1GB` | `65536`（64.0M）" in sec
    assert "本次取数会话自己也被覆盖了：`work_mem`" in sec
    assert out.index("## 体检结论") < out.index("## 库级 / 用户级参数覆盖")


def test_instance_value_is_the_global_one_not_what_the_tool_set_on_its_own_session():
    """取数层给自己的会话 SET statement_timeout:实例级值那一列要显示全局值(reset_val),换算也按它。"""
    st = B.to_settings([dict(_setting("statement_timeout", "30000", "ms"), reset_val="0", source="session")])
    o, = RS.parse([_o("statement_timeout=5min", db="appdb")])
    out = R.report(st, [], [], overrides=(o,))
    assert "| `statement_timeout` | `5min` | `0`（不限制） |" in out and "30" not in out.split("## 库级")[1]


def test_old_callers_without_overrides_get_no_section():
    assert "库级 / 用户级参数覆盖" not in R.report(_ST, [], [])


def test_self_affected_reads_pg_settings_source():
    st = B.to_settings([_setting("work_mem", "1048576", "kB", source="database"),
                        _setting("enable_nestloop", "on", source="default")])
    assert C._self_affected(st) == ["work_mem"]


class _OldWhitelist:
    def registered(self, name):
        return name != SCRIPT


def test_old_whitelist_degrades_with_the_whitelist_section_in_markdown_and_json():
    inner = _Runner(fail=AssertionError("没登记的脚本不该真的去跑"))
    inner.client = _OldWhitelist()
    guard = stale.Guard(inner)
    st, findings = C.collect(guard)
    items, note = C.collect_overrides(guard, st)
    assert items == () and SCRIPT in note
    assert [f.script for f in guard.found] == [SCRIPT] and guard.found[0].kind == stale.MISSING
    md = stale.prepend(R.report(st, findings, [], overrides=items, overrides_note=note), guard.found, "参数体检")
    assert md.index(stale.SECTION_TITLE) < md.index("## 体检结论")
    payload = json.loads(C._json(findings, items, note, guard.found))
    assert payload["db_role_overrides"] == {"unavailable": note}
    assert payload["whitelist"]["items"][0]["script"] == SCRIPT


def test_config_json_carries_the_overrides():
    items, _ = C.collect_overrides(_Runner(), _ST)
    payload = json.loads(C._json([], items, "", []))
    got = payload["db_role_overrides"]
    assert got["items"][0] == {"scope": "库 appdb的所有用户", "db": "appdb", "role": "", "per_db": True,
                               "per_role": False, "param": "enable_nestloop", "value": "off", "kind": RS.PLAN}
    assert "会话里 SET" in got["limit"] and "whitelist" not in payload


def test_config_main_end_to_end(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setattr(C.access, "for_conn", lambda conn, timeout=None: _Runner())
    monkeypatch.setattr(C.common.config, "resolved_name", lambda conn: "demo")
    monkeypatch.setattr(C.reports, "archive", lambda *a, **k: None)
    monkeypatch.setattr(C.reports, "announce", lambda *a, **k: None)
    assert C.main(["-c", "demo"]) == 0
    out = capsys.readouterr().out
    assert "## 库级 / 用户级参数覆盖" in out and "enable_nestloop=off" in out
    assert C.main(["-c", "demo", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["db_role_overrides"]["items"]


# ---------------------------------------------------------------- 接进变更追溯

class _ChRunner:
    def __init__(self, overrides=None, fail=None, ddl=0):
        self.overrides, self.fail, self.ddl = overrides, fail, ddl

    def run(self, script, values=None):
        if script == SCRIPT:
            if self.fail:
                raise self.fail
            return list(self.overrides or [])
        if script == "env.fingerprint":
            return [{"start_time": "2026-12-01 00:00:00", "stats_reset": "2026-12-01 00:00:00"}]
        if script == "change.recent_ddl":
            return [{"object_type": "r", "schema_name": "app", "object_name": "tbl_%02d_%s" % (i, "x" * 40),
                     "creator": "release_bot", "mtime": "2026-12-04 09:00:00"} for i in range(self.ddl)]
        return []


def test_changes_lists_overrides_before_the_ddl_so_the_summary_cap_keeps_them():
    rep = CH.collect_changes(_ChRunner(_ROWS, ddl=40), hours=24)
    assert rep.overrides_measured and rep.role_overrides[0].name == "enable_nestloop"
    assert rep.has_changes is True            # DDL 让它为真;覆盖本身不算「变更」
    md = CH.render_changes_markdown(rep)
    assert len(md.encode("utf-8")) <= CH.SUMMARY_MAX_BYTES
    assert "库级 / 用户级参数覆盖（当前生效，没有设置时间）" in md and "enable_nestloop=off" in md
    assert md.index("enable_nestloop=off") < md.index("### DDL 对象目录")
    assert "statement_timeout" not in md, "概要只列前几条(计划类、内存类在前)"
    assert "statement_timeout=0" in CH.render_changes_markdown(rep, detail=True)
    assert rep.to_dict()["db_role_overrides"][0]["param"] == "enable_nestloop"


def test_overrides_alone_are_not_counted_as_a_change():
    rep = CH.collect_changes(_ChRunner(_ROWS), hours=24)
    assert rep.has_changes is False and rep.role_overrides


def test_changes_says_none_when_there_are_none():
    md = CH.render_changes_markdown(CH.collect_changes(_ChRunner([]), hours=24))
    assert "库级 / 用户级参数覆盖：没有" in md


def test_changes_degrades_when_the_script_fails():
    rep = CH.collect_changes(_ChRunner(fail=QueryError("脚本 config.db_role_settings 未登记")), hours=24)
    assert not rep.overrides_measured and rep.role_overrides == ()
    md = CH.render_changes_markdown(rep)
    assert "库级 / 用户级参数覆盖" not in md and "config.db_role_settings:单项降级" in md
    assert "db_role_overrides" not in rep.to_dict()


def test_triage_pack_results_without_the_script_render_nothing_extra():
    res = {"env.fingerprint": SafeResult(script="env.fingerprint", ok=True, rows=()),
           "change.recent_ddl": SafeResult(script="change.recent_ddl", ok=True, rows=()),
           "change.recent_stats": SafeResult(script="change.recent_stats", ok=True, rows=())}
    rep = CH.build_changes_report(res, hours=24)
    assert not rep.overrides_measured and "库级 / 用户级参数覆盖" not in CH.render_changes_markdown(rep)
