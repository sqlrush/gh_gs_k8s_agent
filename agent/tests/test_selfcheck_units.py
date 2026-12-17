"""部署自检(gaussdb-login/scripts/selfcheck.py,2026-11-08 加)。

行方测试报告里一半的「失败 / 受限」是环境问题:新包没装进运行目录、白名单没导全、中间件跑不了多条语句、
受限账号没权限、监控开关没开、知识库目录不存在。自检要一次把它们都点出来,并说清该找谁。
"""
import importlib.util
import pathlib
import sys
from dataclasses import replace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.access import QueryError  # noqa: E402
from common.config import Connection  # noqa: E402
from common.grmp import routing  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402

_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.modules.pop("render", None)
sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("selfcheck_under_test", _SCRIPTS / "selfcheck.py")
sc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sc
_spec.loader.exec_module(sc)
sys.path.remove(str(_SCRIPTS))

import types  # noqa: E402

import pytest  # noqa: E402

import common.wl  # noqa: E402

# 白名单取数三项(v1.7.1)的统计来自 common/wl/doctor,有单独的单测(test_wl_integ_selfcheck_units.py);
# 这里的假中间件只模拟脚本清单,统一给一份「清单带正文、条目都能执行」的统计,本文件只看原有各项。
_WL_HEALTHY = {"total": 1, "by_type": {"SQL": 1}, "with_body": True, "runnable": 1, "not_runnable": {},
               "origin": {"ours": 1, "adhoc": 0, "site": 0}}


@pytest.fixture(autouse=True)
def _healthy_whitelist_stats(monkeypatch):
    fake = types.ModuleType("common.wl.doctor")
    fake.summarize = lambda runner: dict(_WL_HEALTHY)
    monkeypatch.setitem(sys.modules, "common.wl.doctor", fake)
    monkeypatch.setattr(common.wl, "doctor", fake, raising=False)

CONN = Connection(name="10-0-0-9-appdb", type="gaussdb", host="127.0.0.1", port=8769, database="appdb",
                  user="grmp", driver="grmp", data_ip="10.0.0.9", app="api", route_db="appdb",
                  compat="A")          # v1.5.1:导完本版增量后登录探针取得到兼容模式(取不到时自检报「！」)
GOOD_TOP = {"unique_sql_id": "1", "query": "select 1", "calls": "1", "total_sec": "1", "avg_ms": "1", "rows": "1",
            "cpu_sec": "0", "io_sec": "0", "rows_written": "0", "user_name": "app"}


class _Client:
    """行方接口一的假清单。dbname:哪些脚本声明了 dbName(默认 = 按本版划分,行方已按增量导入)。"""

    def __init__(self, names, dbname=None):
        self._names = list(names)
        self._dbname = set(routing.BUSINESS_DB_SCRIPTS if dbname is None else dbname)

    def list_operations(self):
        return [{"cmd_name": n} for n in self._names]

    def names(self):
        return set(self._names)

    def registered(self, n):
        return n in self._names

    def declares(self, n, p):
        return p == routing.PARAM and n in self._dbname and n in self._names


class _Runner:
    def __init__(self, names, broken=(), old_top=False, storage_null=False, multi=True, switches=None,
                 dbname=None, probe_db="appdb"):
        self.client = _Client(names, dbname)
        self.probe_db = probe_db
        self.broken, self.old_top, self.storage_null, self.multi = set(broken), old_top, storage_null, multi
        self.switches = switches or {"enable_stmt_track": "on", "track_functions": "all",
                                     "enable_resource_track": "on", "enable_wdr_snapshot": "on"}

    def run(self, script, values=None):
        if script in self.broken:
            raise QueryError("中间件返回 HTTP 400:agent诊断脚本执行失败")
        if script == "explain.multi_stmt_probe":
            if not self.multi:
                raise QueryError("中间件返回 HTTP 400:agent诊断脚本执行失败")
            return [{"ok": "1"}]
        if script == "health.storage":
            return [{"kind": "database", "name": "appdb", "bytes": "100"},
                    {"kind": "database", "name": "other", "bytes": "" if self.storage_null else "5"}]
        if script == "topsql.top_sql":
            row = dict(GOOD_TOP)
            if self.old_top:
                for k in ("cpu_sec", "io_sec", "rows_written", "user_name"):
                    row.pop(k)
            return [row]
        if script == "health.slow_sql":
            return [{"unique_sql_id": "1", "user_name": "app"}]
        if script == "config.settings":
            return [{"name": k, "setting": v} for k, v in self.switches.items()]
        if script == routing.PROBE:
            return [{"db": self.probe_db, "usr": "grmp"}]
        return [{"x": "1"}]


def _run(monkeypatch, tmp_path, runner, capsys, kb=True, kb_reason=""):
    """kb=True:目录在;kb_reason 非空 = 目录在但没接上(空库、kb.yaml 无效,1.5.5 起自检说准原因)。"""
    import common.kbsection as kbsection
    kb_dir = tmp_path / "kb"
    if kb:
        kb_dir.mkdir()
    monkeypatch.setattr(kbsection, "kb_status", lambda: (not kb_reason, kb_reason))
    monkeypatch.setenv("GSDB_KB_DIR", str(kb_dir))
    monkeypatch.setenv("GSDB_SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(sc.config, "resolve", lambda name=None: CONN)
    monkeypatch.setattr(sc.access, "runner_for", lambda conn: runner)
    rc = sc.main([])
    return rc, capsys.readouterr().out


def test_a_healthy_environment_passes(monkeypatch, tmp_path, capsys):
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    assert rc == 0 and "全部正常" in out and sc.package_version() in out


def test_a_complete_whitelist_still_says_bodies_are_not_checked(monkeypatch, tmp_path, capsys):
    """2026-11-19 补测:清单接口只回脚本名与参数、没有正文。只改正文的增量(如 || 改 concat)没导时这一项照样 ✓,
    现场会以为修复已经生效 —— 在 ✓ 的说明后面点明这一点和最新一份增量的文件名(取自 deltas,不写死)。级别保持 ✓。"""
    from common.grmp import deltas
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    line = next(ln for ln in out.splitlines() if ln.startswith("| 白名单 |"))
    assert "| ✓ |" in line and rc == 0 and "全部正常" in out, "级别不变,导全了不会一直显示 !"
    assert "脚本正文是否为最新本项看不出(中间件清单接口不返回正文)" in line
    assert "%s 的第一部分" % deltas.ALIGN in line and "整段执行无害" in line


def test_the_bank_environment_is_explained_item_by_item(monkeypatch, tmp_path, capsys):
    names = [n for n in Registry().names() if not n.startswith("health.xlog")]      # 白名单没导全
    runner = _Runner(names, broken={"health.slow_sql"}, old_top=True, storage_null=True, multi=False,
                     switches={"enable_stmt_track": "on", "track_functions": "none"})
    rc, out = _run(monkeypatch, tmp_path, runner, capsys, kb=False)
    assert rc == 1
    assert "缺 " in out and "health.xlog_position" in out and "中间件团队" in out
    assert "scripts-align.sql" in out and "第二部分(补登记)只执行这" in out, \
        "2026-11-30 起不再按顺序导增量:执行对齐 SQL,第二部分只补缺的(点名)"
    assert "按补充说明「SQL 白名单」一节导入增量" not in out
    assert "多条语句" not in out, "v1.4.13 起不再交付两语句脚本,自检不再探测"
    assert "health.slow_sql 执行失败" in out and "中间件日志" in out
    # v1.5.9:点名属于哪份增量,给最省事的对齐做法
    assert "topsql.top_sql:中间件上还是旧版本" in out and "user_name" in out
    assert "本版最近一次在 scripts-delta-" in out and "scripts-align.sql" in out
    assert "1 个库 / 表空间没有权限查看" in out and "运维 DBA" in out
    assert "track_functions" in out and "存储过程排行" in out
    assert "知识库目录" in out and "不存在" in out


def test_without_a_session_it_says_to_log_in_first(monkeypatch, tmp_path, capsys):
    from common.config import ConfigError

    def _no(name=None):
        raise ConfigError("本对话未登录")
    monkeypatch.setenv("GSDB_SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(sc.config, "resolve", _no)
    assert sc.main([]) == 1
    assert "先用 gaussdb-login 登录再自检" in capsys.readouterr().out


def test_gsql_mode_skips_the_middleware_whitelist(monkeypatch, tmp_path, capsys):
    direct = replace(CONN, driver="gsql")
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path))
    monkeypatch.setenv("GSDB_SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(sc.config, "resolve", lambda name=None: direct)
    monkeypatch.setattr(sc.access, "runner_for", lambda conn: _Runner([]))
    assert sc.main([]) == 0
    assert "| 白名单 |" not in capsys.readouterr().out


def test_an_empty_list_is_explained_as_an_instance_attribute_mismatch(monkeypatch, tmp_path, capsys):
    """2026-11-08 行方批量登录 92 个库,2 个拿到空清单:白名单不配在目标库上,是中间件按实例属性匹配脚本时没匹配上。"""
    rc, out = _run(monkeypatch, tmp_path, _Runner([]), capsys)
    assert rc == 1 and "脚本清单为空" in out and "集中式" in out and "灌" not in out


# ---- 现场形态:技能目录下只有 common 与各技能,没有 scripts/(2026-11-17 现场照片)

def test_a_missing_script_registry_does_not_stop_the_report(monkeypatch, tmp_path, capsys):
    """现场安装时只放了 common/ 与技能目录、漏了 scripts/:读不到本地脚本定义,原来整份报告在「白名单核对」抛
    RegistryError 退出,后面的脚本试跑、监控开关都没跑。现在这两项标「无法比对」并说清下一步,其余照常跑完。"""
    monkeypatch.setenv("GRMP_REGISTRY", str(tmp_path / "skills" / "scripts" / "registry"))
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry(_ROOT / "scripts" / "registry").names()), capsys)
    assert "| 白名单 | ！ | 无法比对" in out and "| 白名单切库标注 | ！ | 无法比对" in out
    assert "scripts/" in out and "common/ 同一层" in out and "部署方" in out
    assert "已切到「appdb」" in out, "业务库切换不依赖本地脚本定义,照常检查"
    assert "health.overview 正常" in out and "参数 enable_stmt_track" in out, "后面各项照常跑完"
    assert "Traceback" not in out and rc == 0, "只是比对不了,不算功能不可用"


def test_an_unexpected_error_in_one_check_only_marks_that_check(monkeypatch, tmp_path, capsys):
    def boom(runner, *_tally):
        raise RuntimeError("意外")
    monkeypatch.setattr(sc, "check_scripts", boom)
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    assert "| 关键脚本试跑 | ✕ | 自检这一项出错:意外" in out and rc == 1
    assert "参数 enable_stmt_track" in out and "| 白名单 | ✓" in out, "其余各项照常输出"


# ---- 切到业务库(dbName,2026-11-11)

def test_routing_is_reported_when_the_session_switched(monkeypatch, tmp_path, capsys):
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    assert "已切到「appdb」" in out and "与本版一致" in out


def test_a_switch_that_did_not_happen_is_a_failure(monkeypatch, tmp_path, capsys):
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names(), probe_db="postgres"), capsys)
    assert rc == 1 and "中间件没按 dbName 切库" in out


def test_an_old_whitelist_explains_how_to_get_the_switch(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sys.modules[__name__], "CONN", replace(CONN, route_db=""))     # 旧白名单:登录时切不过去
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names(), dbname=()), capsys)
    assert "本行白名单还没有带 dbName 的脚本" in out and "--database <业务库>" in out


def test_marks_that_differ_from_this_version_are_listed(monkeypatch, tmp_path, capsys):
    dbname = (set(routing.BUSINESS_DB_SCRIPTS) - {"sqltune.indexes"}) | {"topsql.snap_statement"}
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names(), dbname=dbname), capsys)
    assert "1 条该切库的没带 dbName(sqltune.indexes)" in out
    assert "1 条读 SQL 历史 / WDR 快照 / 实例级视图的带了 dbName(topsql.snap_statement)" in out
    assert "scripts-align.sql" in out and "第二部分不用执行" in out and "按本版增量白名单导入后一致" not in out


def test_a_gap_no_delta_explains_still_gets_the_align_sql_instead_of_an_export_request(monkeypatch, tmp_path, capsys):
    names = [n for n in Registry().names() if n != "health.overview"]          # 全量里就有,不是哪份增量新增的
    rc, out = _run(monkeypatch, tmp_path, _Runner(names), capsys)
    assert "health.overview" in out and "scripts-align.sql" in out and "导出交给我方核对" not in out


def test_old_scripts_this_version_no_longer_calls_are_not_listed(monkeypatch, tmp_path, capsys):
    """2026-11-12 回归:v1.4.13 不再调用的 7 条 *_schema 两语句脚本,行方可以保留(增量不生成删除),
    它们在 20261111 里登记成带 dbName —— 自检不能因此一直报「切库标注不一致、找中间件团队」,导完增量也消不掉。"""
    old = "explain.plan_text_schema"
    assert old not in Registry().names()
    dbname = set(routing.BUSINESS_DB_SCRIPTS) | {old}
    rc, out = _run(monkeypatch, tmp_path, _Runner(list(Registry().names()) + [old], dbname=dbname), capsys)
    assert old not in out and "与本版一致" in out and "| 白名单切库标注 | ！" not in out


class _Names:
    def __init__(self, names):
        self._names = list(names)

    def names(self):
        return list(self._names)


def test_used_names_skips_common_once_it_sits_in_the_skills_dir(tmp_path):
    """部署后 common/ 在技能目录里;common/grmp/routing.py 的切库名单是数据,不是调用(11-11 测试环境查出误报)。"""
    (tmp_path / "common" / "grmp").mkdir(parents=True)
    (tmp_path / "common" / "grmp" / "routing.py").write_text("NAMES = {\"perf.locks\", \"sqltune.indexes\"}\n", encoding="utf-8")
    (tmp_path / "gaussdb-x" / "scripts").mkdir(parents=True)
    (tmp_path / "gaussdb-x" / "scripts" / "x.py").write_text("runner.run(\"sqltune.indexes\")\n", encoding="utf-8")
    used = sc.used_names(_Names(["perf.locks", "sqltune.indexes"]), tmp_path)
    assert used == {"sqltune.indexes"}


def test_used_names_is_the_same_in_the_deployed_layout_and_equals_the_delivery(tmp_path):
    """按部署布局(技能目录下放 common/)算出的「用到的」与仓库布局一致,也正好是交付白名单的那些条。"""
    import re
    import shutil
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    for d in (_ROOT / "skills").iterdir():
        if d.is_dir():
            shutil.copytree(d, tmp_path / d.name, ignore=ignore)
    shutil.copytree(_ROOT / "common", tmp_path / "common", ignore=ignore)
    reg = Registry()
    sql = (_ROOT.parent / "docs" / "delivery" / "scripts.sql").read_text(encoding="utf-8")
    # 宽口径条目(v1.7.1,dynamic: true)随交付 DML 一起给、但没有技能按全名调用:可选导入,不算「本版用到的」
    from grmp_middleware.grmp_register import dynamic_scripts
    dynamic = set(dynamic_scripts(reg.root))
    delivered = {n for n in reg.names() if re.search(r"%s" % re.escape(n), sql)} - dynamic
    assert sc.used_names(reg, tmp_path) == sc.used_names(reg) == delivered
    assert not dynamic & sc.used_names(reg), "技能代码里不该出现宽口径条目的全名"



def test_a_kb_dir_that_is_there_but_not_attached_says_why(monkeypatch, tmp_path, capsys):
    """2026-12-01 v1.5.5:诊断报告未接入时不再逐份说,改由自检说准原因(与诊断时同一个判定)。"""
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys, kb=True, kb_reason="知识库是空的")
    assert "知识库目录" in out and "未接入(知识库是空的)" in out


# ---------------------------------------------------------------- 一段结论 / --brief(2026-12-01 v1.5.5,Harbor A01)
# 健康检查全部查不了时,模型按提示词顺手跑了自检,把整张表转述给用户(764 字)。表格上面先给一段结论,
# --brief 只出这段:用不了的几项按「找谁」合成一句、同一原因只说一次、不复述中间件的报错原文。

_ALL_PROBES = {p[0] for p in sc.PROBES} | {"config.settings"}


def _run_brief(monkeypatch, tmp_path, runner, capsys, *extra):
    import common.kbsection as kbsection
    (tmp_path / "kb").mkdir(exist_ok=True)
    monkeypatch.setattr(kbsection, "kb_status", lambda: (True, ""))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.setenv("GSDB_SKILLS_DIR", str(tmp_path))
    monkeypatch.setattr(sc.config, "resolve", lambda name=None: CONN)
    monkeypatch.setattr(sc.access, "runner_for", lambda conn: runner)
    rc = sc.main(["--brief", *extra])
    return rc, capsys.readouterr().out


def test_brief_on_an_instance_where_every_script_fails_is_one_short_conclusion(monkeypatch, tmp_path, capsys):
    rc, out = _run_brief(monkeypatch, tmp_path, _Runner(Registry().names(), broken=_ALL_PROBES), capsys)
    assert rc == 1
    assert "| 检查项 |" not in out, "--brief 不出表格"
    body = out.split("\n\n", 1)[1].strip()
    assert body.startswith("结论:") and body.count("\n") == 0, "一段话"
    assert "健康检查总览" in body and "Top SQL" in body and body.count("用不了") == 1, "同一原因、同一个找谁合成一句"
    assert "找中间件团队 / 运维 DBA" in body and "中间件日志" in body
    assert sc.BANK_OPAQUE not in body and "HTTP 400" not in body, "不复述报错原文"
    assert "另有 1 项部分受限:数据库监控开关" in body
    assert len(body) < 300, len(body)


def test_the_full_report_puts_the_same_conclusion_above_the_table(monkeypatch, tmp_path, capsys):
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names(), broken={"health.slow_sql"}), capsys)
    assert rc == 1 and "| 检查项 |" in out
    concl = next(ln for ln in out.splitlines() if ln.startswith("结论:"))
    assert out.index(concl) < out.index("| 检查项 |")
    assert concl.startswith("结论:健康检查 Slow SQL用不了:中间件没带回数据库的原始报错")


def test_brief_on_a_healthy_environment_says_so_in_one_line(monkeypatch, tmp_path, capsys):
    rc, out = _run_brief(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    assert rc == 0 and out.strip().endswith("结论:全部正常。") and "| 检查项 |" not in out


def test_failures_with_different_owners_are_separate_sentences():
    items = [sc.Item("白名单", sc.FAIL, "缺 3 条", sc.MIDDLEWARE), sc.Item("GSDB_SKILLS_DIR", sc.FAIL, "没设", sc.DEPLOY),
             sc.Item("Top SQL", sc.FAIL, "topsql.top_sql 执行失败:permission denied for schema dbe_perf",
                     sc.MIDDLEWARE)]
    text = sc.conclusion(items)
    assert text.startswith("结论:白名单、Top SQL用不了:原因各不相同,见完整自检;找中间件团队。")
    assert "GSDB_SKILLS_DIR用不了:没设;找部署方" in text


# ---------------------------------------------------------------- 白名单没对齐(v1.5.9,12-03 现场)
# 认出「没登记」「还是旧版本」时写明哪条脚本、属于哪份增量、最省事怎么对齐;健康检查认出过的,自检一并说。

class _StaleRunner(_Runner):
    def run(self, script, values=None):
        if script == "health.overview":
            return [{"in_recovery": "[B@276fe535", "numbackends": "3"}]
        return super().run(script, values)


def test_a_probe_that_returns_java_objects_names_the_script_its_delta_and_the_fix(monkeypatch, tmp_path, capsys):
    from common.grmp import stale
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    rc, out = _run(monkeypatch, tmp_path, _StaleRunner(Registry().names()), capsys)
    line = next(ln for ln in out.splitlines() if ln.startswith("| 健康检查总览 |"))
    assert "| ✕ |" in line and "health.overview:中间件上还是旧版本 —— 列 in_recovery 取回来是 [B@276fe535" in line
    assert "scripts-align.sql —— 第一部分(按脚本名更新正文)整段执行" in line
    assert [f.script for f in stale.recall(CONN.data_ip)] == ["health.overview"], "记下来,登录读得到"


def test_a_stale_script_found_by_an_earlier_health_check_is_reported_with_its_delta(monkeypatch, tmp_path, capsys):
    from common.grmp import stale
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    stale.remember(CONN.data_ip, [stale.Finding("health.unused_index", stale.STALE,
                                                "列 indisprimary 取回来是 [B@276fe535", "2026-12-03 10:20")])
    rc, out = _run(monkeypatch, tmp_path, _Runner(Registry().names()), capsys)
    line = next(ln for ln in out.splitlines() if ln.startswith("| 脚本正文(之前取数时发现) |"))
    assert "| ✕ |" in line and "2026-12-03 10:20 取数时发现:health.unused_index:中间件上还是旧版本" in line
    assert "本版最近一次在 scripts-delta-20261125.sql 里更新它" in line and "| 中间件团队 |" in line
    assert rc == 1 and "脚本正文(之前取数时发现)用不了" in out, "结论里也点到"


def test_missing_scripts_are_tied_to_the_delta_that_adds_them(monkeypatch, tmp_path, capsys):
    names = [n for n in Registry().names() if n != "memanalyze.sql_sort_hash"]
    rc, out = _run(monkeypatch, tmp_path, _Runner(names), capsys)
    line = next(ln for ln in out.splitlines() if ln.startswith("| 白名单 |"))
    assert "memanalyze.sql_sort_hash(本版在 scripts-delta-20261201.sql 里新增)" in line
