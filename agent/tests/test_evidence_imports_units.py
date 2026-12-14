"""导入守卫(v1.7.0):证据门各模块之间不能有循环导入。

证据门拆成了 grounding / grounding_claims / paramchange / config_cause / param_rollback / config_attribution 等几个文件,
彼此相互引用;哪个模块先被导入都必须能导入成功(巡检入口、诊断入口、单测各自的导入顺序不同)。
所以每个模块都在一个干净的新进程里单独导入一次,再用巡检、诊断两个入口脚本的 --help 走一遍真实的启动路径。
"""
import os
import pathlib
import subprocess
import sys

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_ENTRIES = ("skills/gaussdb-inspect/scripts/inspect.py", "skills/gaussdb-diagnose/scripts/diagnose.py")


def _modules():
    names = ["common.evidence." + p.stem for p in sorted((_AGENT / "common" / "evidence").glob("*.py"))
             if p.stem != "__init__"]
    return ["common.evidence", *names, "common.inspect.flow", "common.skillrecord"]


def _env(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GSDB_", "INSPECT_"))}
    env.update(GSDB_HOME=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    return env


def test_every_evidence_module_imports_first_in_a_clean_process(tmp_path):
    failed = []
    for name in _modules():
        run = subprocess.run([sys.executable, "-c", "import importlib; importlib.import_module(%r)" % name],
                             cwd=str(_AGENT), env=_env(tmp_path), capture_output=True, text=True, timeout=60)
        if run.returncode:
            failed.append("%s: %s" % (name, (run.stderr.strip().splitlines() or ["?"])[-1]))
    assert not failed, "单独导入失败(多半是循环导入):\n" + "\n".join(failed)


def test_inspect_and_diagnose_entries_start(tmp_path):
    for rel in _ENTRIES:
        run = subprocess.run([sys.executable, str(_AGENT / rel), "--help"], cwd=str(tmp_path), env=_env(tmp_path),
                             capture_output=True, text=True, timeout=60)
        assert run.returncode == 0, "%s 启动失败:%s" % (rel, run.stderr[-600:])
