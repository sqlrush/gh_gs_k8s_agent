"""插件加载自检(docker/plugincheck.mjs):镜像构建与冒烟时按 opencode 的方式 import 入口插件及其依赖。

opencode 1.18.27 加载插件失败(缺文件、语法错)时不留日志、整个插件静默失效 —— 入口插件 tool-scope.js 依赖的文件
缺一个(例如新文件没提交、按标签构建的镜像里就没有),权限核对、时限与证据门全部失效,冒烟对话照样能答。
镜像里用 opencode 自带的 Bun 跑(BUN_BE_BUN=1);这里用 node 跑同一个脚本,核对它能拦住缺文件、语法错与非函数导出。
"""
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))
import podctl  # noqa: E402
_PLUGINS = _ROOT / "docker" / "opencode-plugins"
_CHECK = _ROOT / "docker" / "plugincheck.mjs"
_DOCKERFILE = _ROOT / "docker" / "Dockerfile"
_SMOKE = _ROOT / "scripts" / "smoke-image.sh"


def _entries():
    return [url.rsplit("/", 1)[1] for url in podctl.OPENCODE_PLUGINS]


def _run(plugin_dir, entries=None, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k != "GSDB_PLUGINS"}
    if entries is not None:
        env["GSDB_PLUGINS"] = " ".join((plugin_dir / name).as_uri() for name in entries)
    env.update(env_extra or {})
    return subprocess.run(["node", str(_CHECK)], capture_output=True, text=True, timeout=20, env=env)


@pytest.fixture()
def plugin_copy(tmp_path):
    dst = tmp_path / "opencode-plugins"
    shutil.copytree(_PLUGINS, dst, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def test_every_entry_in_podctl_exists_and_the_working_tree_set_loads():
    entries = _entries()
    assert entries and all((_PLUGINS / name).is_file() for name in entries)
    result = _run(_PLUGINS, entries)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("插件加载核对通过") and all(name in result.stdout for name in entries)


@pytest.mark.parametrize("missing", ["diagnosis-turn.js", "turn-closing.js", "skill-trim.js", "denial-digest.js"])
def test_a_missing_dependency_of_an_entry_fails_the_check(plugin_copy, missing):
    (plugin_copy / missing).unlink()
    result = _run(plugin_copy, _entries())
    assert result.returncode == 1
    assert "插件加载失败:tool-scope.js" in result.stderr and missing in result.stderr


def test_a_syntax_error_in_a_dependency_fails_the_check(plugin_copy):
    with open(plugin_copy / "skill-trim.js", "a", encoding="utf-8") as f:
        f.write("\nexport const broken = (\n")
    result = _run(plugin_copy, _entries())
    assert result.returncode == 1 and "插件加载失败:tool-scope.js" in result.stderr


def test_an_entry_exporting_a_non_function_fails_because_opencode_calls_every_export(plugin_copy):
    with open(plugin_copy / "tool-scope.js", "a", encoding="utf-8") as f:
        f.write("\nexport const LIMIT = 3\n")
    result = _run(plugin_copy, _entries())
    assert result.returncode == 1 and "LIMIT" in result.stderr


def test_without_an_entry_list_and_without_podctl_the_check_refuses_to_pass(plugin_copy):
    result = _run(plugin_copy, None, {"PATH": os.environ.get("PATH", "")})
    if pathlib.Path("/opt/agent/podctl.py").is_file():
        pytest.skip("本机有 /opt/agent/podctl.py(镜像里),清单能读到")
    assert result.returncode == 2 and "podctl.OPENCODE_PLUGINS" in result.stderr


def test_the_image_build_and_the_smoke_run_the_check_with_the_bundled_bun():
    dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
    run = re.search(r"^RUN --mount=type=bind,source=docker/plugincheck\.mjs,target=(\S+) BUN_BE_BUN=1 opencode (\S+)$",
                    dockerfile, re.MULTILINE)
    assert run and run.group(1) == run.group(2), "构建期要用 opencode 自带的 Bun 跑 docker/plugincheck.mjs"
    copies = [dockerfile.index("COPY docker/opencode-plugins/ /opt/agent/opencode-plugins/"),
              dockerfile.index("COPY docker/podctl.py ")]
    assert max(copies) < run.start(), "自检要在插件与 podctl 都拷进镜像之后"
    smoke = _SMOKE.read_text(encoding="utf-8")
    assert "docker/plugincheck.mjs:/tmp/plugincheck.mjs:ro" in smoke and "-e BUN_BE_BUN=1" in smoke
    assert 'has "插件加载核对通过"' in smoke
