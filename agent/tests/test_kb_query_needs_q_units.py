"""kb.py query 不带 --q(也没给 --from-findings)时给明确的参数错误(v1.7.7 现场 bug)。

现场:提示词契约测试把 AGENTS.md 里「首诊之前不跑 `kb.py query`」当成无参命令执行,输出
「> 知识库未接入(知识库检索异常:'NoneType' object is not subscriptable)」、退出码 2 —— 内部异常漏给了模型,
还被说成「知识库未接入」。钉住:按 SKILL.md 的原样写法 kb.py query --q "<问题>" [--alias <别名>] 照常检索;
缺 --q 时退出码 2、标准错误说明要带 --q "<问题>"(或 --from-findings),不检索、不报「知识库未接入」、不出内部异常。"""
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "skills" / "gaussdb-kb" / "scripts" / "kb.py"
_SAMPLE = _ROOT.parent / "eval" / "harbor" / "env" / "kb" / "sample-kb"


@pytest.fixture()
def kb_env(tmp_path):
    kb = tmp_path / "kb"
    if _SAMPLE.is_dir():
        shutil.copytree(_SAMPLE, kb)
    else:
        kb.mkdir()
    env = {**os.environ, "GSDB_HOME": str(tmp_path / "home"), "GSDB_KB_DIR": str(kb),
           "GSDB_REPORTS_DIR": str(tmp_path / "reports")}
    return env


def _kb(env, *argv):
    return subprocess.run([sys.executable, str(_SCRIPT), *argv], capture_output=True, text=True, env=env, timeout=120)


@pytest.mark.parametrize("argv", [["query"], ["query", "--q", ""], ["query", "--q", "   "], ["query", "--alias", "db01"]])
def test_query_without_a_question_is_a_clear_argument_error(kb_env, argv):
    res = _kb(kb_env, *argv)
    assert res.returncode == 2, (res.stdout, res.stderr)
    assert "--q" in res.stderr and "问题" in res.stderr, res.stderr
    for leaked in ("知识库检索异常", "NoneType", "Traceback", "未接入"):
        assert leaked not in res.stdout + res.stderr, (leaked, res.stdout, res.stderr)


def test_query_with_a_question_still_searches(kb_env):
    """SKILL.md 的原样写法:python3 {baseDir}/scripts/kb.py query --q "<用户的问题>" [--alias <当前连接别名>]。"""
    res = _kb(kb_env, "query", "--q", "空闲事务持锁阻塞怎么处理", "--alias", "db01")
    assert res.returncode in (0, 2) and "Traceback" not in res.stderr, res.stderr
    assert "## 本行知识库参照" in res.stdout and "知识库检索异常" not in res.stdout, res.stdout
