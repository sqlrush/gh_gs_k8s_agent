"""宽口径条目包的登记与导出(v1.7.1):YAML 带 `dynamic: true` 的条目由白名单通用取数技能按编号动态调用。

  · load_script 认这个键(布尔),写成字符串直接拒(写成 "false" 在真值判断下是 True);
  · grmp_register 导出交付 DML 时,dynamic 条目不按「没有技能调用」拒绝或剔除;没标 dynamic 的照旧;
  · 交付包:带了 gaussdb-whitelist 的包把 dynamic 条目的定义随包带上(只用标准库解析),没带的包不带。
"""
import importlib.util
import pathlib

import pytest

from common.grmp import script as sc
from grmp_middleware import grmp_register as reg

_ROOT = pathlib.Path(__file__).resolve().parents[1]
ADHOC = '''name: adhoc.activity
description: 会话视图全量取数(带行数上限)
dynamic: true
sql: |
  SELECT pid, usename, state FROM pg_stat_activity LIMIT {{limit}}
params:
  - key: limit
    type: Integer
    description: 行数上限
'''
UNUSED = '''name: perf.only_in_tests
description: 自测用
sql: |
  SELECT 1 AS one
'''


def _registry(tmp_path, adhoc=ADHOC):
    root = tmp_path / "registry"
    (root / "adhoc").mkdir(parents=True)
    (root / "perf").mkdir()
    (root / "adhoc" / "activity.yaml").write_text(adhoc, encoding="utf-8")
    (root / "perf" / "only_in_tests.yaml").write_text(UNUSED, encoding="utf-8")
    return root


def test_load_script_accepts_a_boolean_dynamic_and_refuses_a_string(tmp_path):
    root = _registry(tmp_path)
    rec = sc.load_script(root / "adhoc" / "activity.yaml")
    assert rec.script_name == "adhoc.activity" and len(sc.SCRIPT_CONFIG_COLUMNS) == 21, "dynamic 不进 21 列"
    bad = root / "adhoc" / "bad.yaml"
    bad.write_text(ADHOC.replace("dynamic: true", 'dynamic: "false"'), encoding="utf-8")
    with pytest.raises(sc.ScriptError) as exc:
        sc.load_script(bad)
    assert "dynamic 必须是布尔值" in str(exc.value)


def test_dynamic_entries_are_exempt_from_the_no_skill_call_rule(tmp_path):
    root = _registry(tmp_path)
    assert reg.dynamic_scripts(root) == ["adhoc.activity"]
    assert reg.scripts_no_skill_calls(root) == ["perf.only_in_tests"]
    plain = _registry(tmp_path / "plain", ADHOC.replace("dynamic: true\n", ""))
    assert reg.scripts_no_skill_calls(plain) == ["adhoc.activity", "perf.only_in_tests"]


def test_export_keeps_dynamic_entries_and_drops_unused_ones(tmp_path, capsys):
    root = _registry(tmp_path)
    out = tmp_path / "scripts.sql"
    rc = reg.main(["--registry", str(root), "--db", str(tmp_path / "s.db"), "--no-api", "--exclude-unused",
                   "--dml-out", str(out)])
    assert rc == 0, capsys.readouterr().err
    dml = out.read_text(encoding="utf-8")
    assert "adhoc.activity" in dml and "perf.only_in_tests" not in dml
    rc = reg.main(["--registry", str(root), "--db", str(tmp_path / "t.db"), "--no-api", "--dml-out", str(out)])
    assert rc == 1 and "perf.only_in_tests" in capsys.readouterr().err, "没标 dynamic 的照旧拒绝导出"


def _assemble():
    spec = importlib.util.spec_from_file_location("wl_integ_assemble", _ROOT.parent / "delivery" / "assemble.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_delivery_brings_dynamic_definitions_only_with_the_whitelist_skill(tmp_path):
    agent = tmp_path / "agent"
    root = _registry(tmp_path)
    (agent / "scripts").mkdir(parents=True)
    root.rename(agent / "scripts" / "registry")
    asm = _assemble()
    assert asm.dynamic_scripts(agent, ("gaussdb-health", "gaussdb-whitelist")) == ["adhoc.activity"]
    assert asm.dynamic_scripts(agent, ("gaussdb-health",)) == []
