"""按镜像里的目录布局加载巡检的两个常驻程序。

镜像里网关与 inspectlib 在 /opt/agent,公共代码 common/ 在技能目录:落盘守护进程启动时把技能目录加进加载路径,网关不加。
仓库里的其他用例会把 agent/ 一起加进路径,网关多依赖了 common/ 也看不出来 —— 这里用一份单独拷出来的目录、隔离模式的子进程来查。"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
STATUS = {"folder": "", "status": "issues", "top_severity": "P1", "alert_verdict": "n/a", "needs_human": 0, "unchecked": [],
          "elapsed_s": 60, "fallback": False}
TEXT = "P1｜活跃会话 320 个。请先核对会话来源。\n<!-- inspect-status %s -->" % json.dumps(
    STATUS, ensure_ascii=False, separators=(",", ":"))


@pytest.fixture
def image(tmp_path):
    home = tmp_path / "opt"
    home.mkdir()
    for name in ("inspectgw.py", "inspect_archiver.py"):
        shutil.copy(ROOT / "docker" / name, home / name)
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "docker" / "inspectlib", home / "inspectlib", ignore=skip)
    shutil.copytree(ROOT / "agent" / "common", tmp_path / "skills" / "common", ignore=skip)
    return tmp_path


def _python(image, code, **env):
    return subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); %s" % (str(image / "opt"), code)],
                          capture_output=True, text=True, timeout=60, cwd=str(image), env=env)


def test_gateway_loads_without_the_shared_code(image):
    done = _python(image, "import inspectgw; print('common' in sys.modules)")
    assert (done.returncode, done.stdout.strip()) == (0, "False"), done.stderr[-400:]


def test_gateway_checks_a_published_report_without_the_shared_code(image):
    done = _python(image, "import inspectgw; print(inspectgw.brief.checked(%r)['elapsed_s'], 'common' in sys.modules)" % TEXT)
    assert (done.returncode, done.stdout.strip()) == (0, "60 False"), done.stderr[-400:]


def test_archiver_writes_the_line_from_the_shared_code(image):
    code = ("import inspect_archiver as a\n"
            "state = {'digest': {'lead': ['10:15 活跃会话 320 个'], 'action': '请先核对会话来源', 'sure': True}}\n"
            "print(a.brief.summarize('正文', %r, state))\n"
            "print(sys.modules['common'].__file__)" % STATUS)
    done = _python(image, "exec(%r)" % code, GSDB_SKILLS_DIR=str(image / "skills"))
    assert done.returncode == 0, done.stderr[-400:]
    line, loaded = done.stdout.strip().splitlines()
    assert "活跃会话 320 个" in line and loaded.startswith(str(image / "skills"))
