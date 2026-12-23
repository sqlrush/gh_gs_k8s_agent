"""白名单核对:解析交付 DML、两种已登记读法、六类比对结果。"""
from __future__ import annotations

import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from release import whitelist as wl  # noqa: E402

DELIVERY = _ROOT / "docs" / "delivery"
COLS = ('id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, deployment_form, '
        'execute_node_type, cluster_deployment_mode, script_content, parameter_config, scene, is_valid, create_user, '
        'create_time, last_modify_user, last_modify_time, is_asyn, "extend", compliance_mode, uuid')


def _insert(name, body, params='[]', scene="AGENT"):
    return ("INSERT INTO grmp.script_config (%s) VALUES (grmp.script_config_seq.nextval, 'SQL', '%s', 'postgres', 1, "
            "'ALL', NULL, NULL, NULL, 'centralization', '%s', '%s', '%s', 1, '999999999', now(), '999999999', NULL, 0, "
            "NULL, 'ALL', uuid());\n" % (COLS, name, body.replace("'", "''"), params, scene))


def test_the_shipped_full_dml_parses_to_184_scripts():
    scripts = wl.parse_dml((DELIVERY / "scripts.sql").read_text(encoding="utf-8"))
    # v1.4.13:新增 2、8 条两段 SQL 的脚本不再交付;v1.5.2 新增 sqltune.plan_yaml(133);
    # v1.5.5(2026-12-01)删 lockwait.asp_pairs / asp_sessions / asp_status 三条(生产环境禁止查询 ASP 内存视图),
    # 时段锁回看改为只读落表 gs_asp 的 lockwait.hist_status / hist_pairs / hist_sessions 三条(新名字,133);
    # 内存分析新增 memanalyze.session_ctx_top / sql_sort_hash(按会话拆内存上下文、SQL 排序 / 哈希统计,135);
    # v1.6.0(2026-12-04)新增 20 条只读白名单(16 postgres + 4 appbusiness,155);
    # v1.6.1(2026-12-08)新增 4 条(3 postgres + 1 appbusiness,159);
    # v1.7.0(2026-12-11)新增 4 条(都是 postgres,163);管控 API 登记在另一份 scripts-api.sql,不在这里
    # v1.7.1(2026-12-16)新增 20 条宽口径只读条目 adhoc.*(14 postgres + 6 appbusiness,183;可选导入)
    assert len(scripts) == 184 and "health.hist_long_xact" in scripts
    assert not [n for n in scripts if n.startswith("lockwait.asp_")]
    assert all(re.match(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$", n) for n in scripts)
    # 业务库类的脚本参数最前面是路由参数 dbName(行方写法 String,2026-11-11):核对时一并比,能看出行方导没导本版增量
    assert scripts["procinfo.source_adm"].params == (("dbName", "String"), ("name", "STRING"))


def test_md5_matches_the_self_checks_shipped_in_the_delta_files():
    """增量文件末尾的自检 SQL 写着「库里 md5(script_content) 应等于这个值」—— 拿它当标准答案,口径必须一模一样。"""
    # 同一条脚本可能在几份增量里先后更新过:以**最新**那份写的为准(更早的那份描述的是当时的正文)
    scripts = wl.parse_dml((DELIVERY / "scripts.sql").read_text(encoding="utf-8"))
    latest = {}
    for f in sorted(DELIVERY.glob("scripts-delta-*.sql"), reverse=True):
        for name, md5 in re.findall(r"\('([a-z_]+\.[a-z_0-9]+)', '([0-9a-f]{32})'\)", f.read_text(encoding="utf-8")):
            latest.setdefault(name, md5)
    assert len(latest) >= 12
    for name, md5 in latest.items():
        if name not in scripts:          # 早期增量里有、本版不再交付的(v1.4.13 起 8 条两段 SQL 的脚本)
            continue
        assert scripts[name].md5 == md5, name


def test_quotes_newlines_and_parentheses_inside_the_body_survive():
    body = "SELECT '(x)', 'it''s'\nFROM t WHERE a = '{{name}}';\n"
    s = wl.parse_dml(_insert("t.one", body, '[{"key":"name","value":"","type":"STRING","autoAcquire":false}]'))
    import hashlib
    assert s["t.one"].md5 == hashlib.md5(body.encode()).hexdigest()
    assert s["t.one"].params == (("name", "STRING"),)


def test_other_scenes_are_ignored_and_a_duplicate_in_the_delivery_file_is_an_error():
    assert set(wl.parse_dml(_insert("a.b", "x\n") + _insert("c.d", "y\n", scene="OTHER"))) == {"a.b"}
    with pytest.raises(wl.WhitelistError, match="两次"):
        wl.parse_dml(_insert("a.b", "x\n") + _insert("a.b", "x\n"))


def _expected():
    return wl.parse_dml(_insert("a.ok", "1\n") + _insert("a.missing", "2\n") + _insert("a.content", "3\n")
                        + _insert("a.params", "4\n", '[{"key":"k","type":"INTEGER"}]') + _insert("a.dup", "5\n")
                        + _insert("a.invalid", "6\n"))


def test_compare_names_every_kind_of_problem():
    exp = _expected()
    md5 = {n: s.md5 for n, s in exp.items()}
    reg = wl.from_rows([
        ("a.ok", md5["a.ok"], "[]", 1),
        ("a.content", "0" * 32, "[]", 1),
        ("a.params", md5["a.params"], '[{"key":"k","value":"9","type":"STRING","autoAcquire":true}]', 1),
        ("a.dup", md5["a.dup"], "[]", 1), ("a.dup", md5["a.dup"], "[]", 1),
        ("a.invalid", md5["a.invalid"], "[]", 0),
        ("z.extra", "x", "[]", 1),
    ])
    rep = wl.compare(exp, reg)
    got = {f.name: f.status for f in rep.findings}
    assert got == {"a.ok": wl.OK, "a.missing": wl.MISSING, "a.content": wl.CONTENT, "a.params": wl.PARAMS,
                   "a.dup": wl.DUPLICATE, "a.invalid": wl.INVALID}
    assert not rep.passed and rep.extra == ["z.extra"], "多出来的只列出,不算失败"
    assert rep.counts()[wl.MISSING] == 1


def test_align_advice_names_only_the_missing_scripts_for_the_second_part():
    """推断不出导到哪一份时(2026-11-30):第一部分整段执行,第二部分点名只补未登记的;重名 / 未生效单独说要手工处理。"""
    F = wl.Finding
    text = wl.align_advice([F("a.content", wl.CONTENT), F("b.missing", wl.MISSING), F("a.missing", wl.MISSING),
                            F("a.dup", wl.DUPLICATE)])
    assert "docs/delivery/scripts-align.sql" in text and "第一部分(按脚本名更新)整段执行" in text
    assert "第二部分(补登记)只执行这 2 条:a.missing、b.missing" in text
    assert "a.dup" in text and "手工处理" in text and "交给我方核对" in text.split("不用")[-1]
    assert "第二部分不用执行" in wl.align_advice([F("a.params", wl.PARAMS)])
    assert wl.align_advice([]) == "" and "scripts-align.sql" not in wl.align_advice([F("a.invalid", wl.INVALID)])


def test_value_and_autoacquire_do_not_count_as_a_param_change():
    exp = wl.parse_dml(_insert("a.p", "1\n", '[{"key":"k","value":"","type":"INTEGER","autoAcquire":false}]'))
    reg = wl.from_rows([("a.p", exp["a.p"].md5, '[{"key":"k","value":"30","type":"INTEGER","autoAcquire":true}]', "1")])
    assert wl.compare(exp, reg).passed


def test_export_csv_with_comma_or_tab():
    exp = _expected()
    for sep in (",", "\t"):
        lines = [sep.join(["script_name", "content_md5", "parameter_config", "is_valid"])]
        for n, s in exp.items():
            params = '"[{""key"":""k"",""type"":""INTEGER""}]"' if n == "a.params" else "[]"
            if n != "a.dup":
                lines.append(sep.join([n, s.md5, params, "1"]))
        lines.append(sep.join(["a.dup", exp["a.dup"].md5, "[]", "1"]))
        rep = wl.compare(exp, wl.from_csv("\n".join(lines) + "\n"))
        assert rep.passed, (sep, rep.problems)


def test_a_csv_without_the_expected_header_says_how_to_export():
    with pytest.raises(wl.WhitelistError, match="SELECT"):
        wl.from_csv("name,sum\na.b,x\n")


def test_json_round_trip_for_release_yaml():
    exp = _expected()
    assert wl.from_json(wl.to_json(exp)) == exp


def test_optional_adhoc_entries_are_listed_separately_but_checked_when_imported():
    """v1.7.1 宽口径条目可选导入:没导的不算未登记、不让核对失败;导了的照常比正文与参数。"""
    exp = wl.parse_dml(_insert("health.one", "SELECT 1;\n") + _insert("adhoc.activity", "SELECT 2;\n")
                       + _insert("adhoc.locks", "SELECT 3;\n"))
    one, act, locks = exp["health.one"], exp["adhoc.activity"], exp["adhoc.locks"]
    rep = wl.compare(exp, [wl.Registered(one.name, one.md5, one.params, True)])
    assert rep.passed and rep.optional_missing == ["adhoc.activity", "adhoc.locks"] and rep.required == 1
    assert rep.counts()[wl.OPTIONAL] == 2 and rep.counts()[wl.MISSING] == 0
    bad = wl.compare(exp, [wl.Registered(one.name, one.md5, one.params, True),
                           wl.Registered(act.name, "0" * 32, act.params, True)])
    assert not bad.passed and [(f.name, f.status) for f in bad.problems] == [("adhoc.activity", wl.CONTENT)]
    assert bad.optional_missing == ["adhoc.locks"]
    deltas = [{"file": "scripts-delta-20261216.sql", "added": {"adhoc.activity": "x", "adhoc.locks": "y"}, "changed": {}}]
    note = wl.optional_note(rep.optional_missing, deltas)
    assert note.startswith("可选条目未导入 2 条(adhoc.activity、adhoc.locks") and "可按需导入 scripts-delta-20261216.sql" in note
    assert wl.optional_note([], deltas) == ""
    assert wl.suggest(deltas, [], []) == ([], ""), "只缺可选条目时没有要导的增量"
    missing = wl.Finding("health.two", wl.MISSING)
    both = [{"file": "d1.sql", "added": {"health.two": "z"}, "changed": {}}] + deltas
    assert wl.suggest(both, [missing], []) == (["d1.sql"], ""), "只新增可选条目的增量不列进必须导完的清单"
