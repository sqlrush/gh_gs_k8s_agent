"""容器工具权限与路径收紧规则的单元测试。"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import podctl  # noqa: E402


def _eval_glob_rules(rules: dict, target: str) -> str:
    """按 opencode 的通配顺序(最后一条匹配生效)求值权限表。"""
    verdict = "ask"
    target = target.replace("\\", "/")
    for pat, action in rules.items():
        pat = pat.replace("\\", "/")
        rx = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pat)
        if pat.endswith(" *"):
            rx = rx[:-len(re.escape(" ") + ".*")] + "( .*)?"
        if re.fullmatch(rx, target, re.S):
            verdict = action
    return verdict


@pytest.mark.parametrize("cmd", [
    "sort", "sort -r", "sort -n", "sort -u", "sort -rn", "sort -nr",
    "sort -k 2", "sort -rn -k 2", "sort -t , -k 2 -rn",
    "uniq", "uniq -c", "uniq -d", "uniq -u", "uniq -i", "uniq -ci",
    "date", "date -u", "date -I", "date -Iseconds", "date +%Y-%m-%d", "date -u +%Y-%m-%dT%H:%M:%SZ",
    "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --list",
    "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage --session s1",
    'python3 "${GSDB_SKILLS_DIR}/gaussdb-explain/scripts/explain.py" --sql-stdin 2>&1',
])
def test_bash_allows_safe_restricted_read_only_and_skill_scripts(cmd):
    assert podctl.toolscope.Scope({}).shell(cmd)


@pytest.mark.parametrize("cmd", [
    # sort 非只读参数
    "sort -o /tmp/out.txt",
    "sort -o/tmp/out.txt",
    "sort -uo /tmp/out.txt",
    "sort --output=/tmp/out.txt",
    "sort --output /tmp/out.txt",
    "sort --compress-program=sh -S 1",
    "sort -T /tmp /etc/hostname",
    # uniq 文件输出参数
    "uniq - /tmp/out.txt",
    "uniq /etc/hostname /tmp/out.txt",
    "uniq -c /etc/hostname /tmp/out.txt",
    # date 非只读或读文件参数
    "date -s 2026-01-01",
    "date --set=2026-01-01",
    "date -u -s 2026-01-01",
    "date +%s -s 2026-01-01",
    "date -f /etc/hostname",
    "date +%s -f /etc/hostname",
    "date --file=/etc/hostname",
    # 已移出白名单的命令
    "ps", "ps -ef", "ps eww", "ps auxe",
    "tree", "tree -o /tmp/out.txt",
    # 非技能脚本目录路径
    "python3 $GSDB_SKILLS_DIR/gaussdb-custom.py",
    "python3 /data/config/opencode/skills/gaussdb-login/extra.py",
    "python3 /tmp/gaussdb-login/scripts/login.py",
    # 敏感配置文件路径
    "cat /data/oc/opencode.json",
    "head -50 /tmp/oc/opencode.json",
    "grep apiKey /data/oc/opencode.json",
    "cat /data/oc/other",
    "cat /nas/me/gdaa/key",
    "cat /nas/me/gdaa/credentials/a.enc",
    # find 写/执行参数
    "find /tmp -fprintf /tmp/a.txt '%p'",
    "find /tmp -fls /tmp/a.txt",
    "find /tmp -okdir id ;",
    "find /tmp -execdir id ;",
])
def test_bash_denies_non_readonly_flags_and_sensitive_paths(cmd):
    with pytest.raises(ValueError):
        podctl.toolscope.Scope({}).shell(cmd)


@pytest.mark.parametrize("path,want", [
    ("/data/oc/opencode.json", "deny"),
    ("/tmp/oc/opencode.json", "deny"),
    ("/data/oc/runtime.cfg", "deny"),
    ("/proc/1/environ", "deny"),
    ("/nas/me/gdaa/key", "deny"),
    ("/nas/me/gdaa/credentials/c1", "deny"),
    ("/nas/kb/cases/case1.md", "allow"),
    ("/workspace/docs/spec.md", "allow"),
])
def test_read_permission_blocks_sensitive_files_and_allows_kb(path, want):
    rules = podctl.opencode_permissions({"AGENT_ROLE": "runtime"})["read"]
    assert _eval_glob_rules(rules, path) == want, path


def test_config_beside_installed_skills_allows_read_only_discovery_and_image_execution(tmp_path):
    config = tmp_path / "config" / "opencode"
    config.mkdir(parents=True)
    env = {"XDG_CONFIG_HOME": str(config.parent), "OPENCODE_CONFIG": str(config / "opencode.json"),
           "WORKSPACE": str(tmp_path), "AGENT_ROLE": "kb-import"}
    scope = podctl.toolscope.Scope(env)
    relative = pathlib.Path("gaussdb-wdr/scripts/wdr.py")
    discovery = config / "skills" / relative
    installed = podctl.toolscope.IMAGE_SKILLS / relative
    assert scope.path(discovery) == discovery
    assert scope.skill(str(discovery)) == scope.skill(str(installed)) == installed
    assert _eval_glob_rules(podctl.opencode_permissions(env)["bash"], "python3 %s render --help" % installed) == "allow"
    for private in (config, config / "opencode.json", config / "plugins"):
        with pytest.raises(podctl.toolscope.ScopeError):
            scope.path(private)
    with pytest.raises(podctl.toolscope.ScopeError):
        scope.path(discovery, write=True)


@pytest.mark.parametrize("root", ["$GSDB_SKILLS_DIR", "/data/config/opencode/skills", str(podctl.toolscope.IMAGE_SKILLS)])
def test_only_a_single_installed_diagnosis_render_gets_a_completion_receipt(root):
    scope = podctl.toolscope.Scope({})
    script = root + "/gaussdb-diagnose/scripts/diagnose.py"
    for suffix in ("render --help", "--session handle render --help", "--session=handle render --help"):
        assert scope.shell(f"python3 {script} {suffix}", classify=True) == "diagnose-render"
    for command in (f"python3 {script} trace", f"python3 {script} render --help | wc -l", "echo GSDB_RENDER_FINAL"):
        assert scope.shell(command, classify=True) == ""
    changes = f"python3 {root}/gaussdb-changes/scripts/changes.py --hours 24"
    assert scope.shell(changes, classify=True) == "changes-environment"
    assert scope.shell(changes + " | wc -l", classify=True) == ""


@pytest.mark.parametrize("root", ["$GSDB_SKILLS_DIR", "/data/config/opencode/skills", str(podctl.toolscope.IMAGE_SKILLS)])
def test_diagnose_triage_accepts_the_documented_literal_question(root):
    script = root + "/gaussdb-diagnose/scripts/diagnose.py"
    block = " <<'QUESTION'\n查询 a > 5 的原因\nQUESTION"
    header = "python3 %s triage --session fixture --query-stdin" % script
    scope = podctl.toolscope.Scope({})
    for active in (header, header.replace("triage --session fixture", "--session fixture triage")):
        assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], active + block) == "allow"
        assert scope.shell(active + block).endswith(block)
        assert scope.shell(active + block, classify=True) == "diagnose-triage"
    for other in (header.replace(" --query-stdin", ""), header.replace(" triage ", " render ")):
        with pytest.raises(podctl.toolscope.ScopeError):
            scope.shell(other + block)


def test_readonly_env_script_locks_skill_and_rootspec_vars():
    """验证 BASH_ENV 锁定脚本可将路径变量设为只读,禁止子 shell 改写。"""
    script = _ROOT / "docker" / "readonly-env.sh"
    assert script.is_file()
    env = {
        "PATH": "/usr/bin:/bin",
        "GSDB_SKILLS_DIR": "/data/config/opencode/skills",
        "GSDB_ROOTSPEC_HOME": "/workspace",
        "OPENCODE_CONFIG": "/data/oc/opencode.json",
        "BASH_ENV": str(script),
    }
    p1 = subprocess.run(
        ["bash", "-c", "export GSDB_SKILLS_DIR=/tmp 2>/dev/null; echo $GSDB_SKILLS_DIR"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert "/tmp" not in p1.stdout
    assert p1.stdout.strip() in ("", "/data/config/opencode/skills")
    p2 = subprocess.run(
        ["bash", "-c", "GSDB_ROOTSPEC_HOME=/tmp 2>/dev/null; echo $GSDB_ROOTSPEC_HOME"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert "/tmp" not in p2.stdout
    assert p2.stdout.strip() in ("", "/workspace")
    p3 = subprocess.run(
        ["bash", "-c", "echo $GSDB_SKILLS_DIR; echo $GSDB_ROOTSPEC_HOME"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert p3.returncode == 0
    assert [ln.strip() for ln in p3.stdout.splitlines() if ln.strip()] == [
        "/data/config/opencode/skills", "/workspace",
    ]
    # 验证各启动路径均挂载了 BASH_ENV
    assert "BASH_ENV=/opt/agent/readonly-env.sh" in (_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "readonly-env.sh" in (_ROOT / "docker" / "poolrun.py").read_text(encoding="utf-8")
    assert "readonly-env.sh" in (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "readonly-env.sh" in (_ROOT / "eval" / "harbor" / "env" / "Dockerfile").read_text(encoding="utf-8")


@pytest.mark.parametrize(("upstream", "model", "name", "proxy", "expected"), [
    ("https://api.deepseek.com/v1", "deepseek-flash", None, None, "deepseek"),
    ("https://api.deepseek.com:443/v1", "deepseek-v4-flash", None, None, "deepseek"),
    ("https://api.deepseek.com/v1", "deepseek-flash", "company", None, "company"),
    ("https://custom.invalid/v1", "deepseek-flash", None, None, "model-service"),
    ("https://api.deepseek.com/v1", "other", None, None, "model-service"),
    ("http://api.deepseek.com/v1", "deepseek-flash", None, None, "model-service"),
    ("https://api.deepseek.com/v1", "deepseek-flash", None, "http://127.0.0.1:1/v1", "model-service"),
    ("https://api.deepseek.com/v1", "deepseek-flash", "deepseek", "http://127.0.0.1:1/v1", "deepseek"),
])
def test_model_broker_publishes_only_the_known_upstream_identity(upstream, model, name, proxy, expected):
    env = {"PATH": os.defpath, "MODEL_ID": model, "MODEL_BASE_URL": upstream, "MODEL_API_KEY": "offline-fixture"}
    if name:
        env["MODEL_PROVIDER_NAME"] = name
    if proxy:
        env["MODEL_PROXY_URL"] = proxy
    child = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
import podctl
assert 'MODEL_BASE_URL' not in os.environ and 'MODEL_API_KEY' not in os.environ
print(json.dumps(podctl.render_opencode_config(os.environ)['model']))
"""
    docker = _ROOT / "docker"
    process = subprocess.run([sys.executable, str(docker / "modelbroker.py"), "--harbor-job",
                              sys.executable, "-c", child, str(docker)],
                             env=env, text=True, capture_output=True, timeout=8)
    assert process.returncode == 0, process.stderr
    assert json.loads(process.stdout) == f"{expected}/{model}"
