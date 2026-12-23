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
    for suffix in ("render --judgment -", "--session handle render --judgment -", "--session=handle render --judgment -"):
        assert scope.shell(f"python3 {script} {suffix}", classify=True) == "diagnose-render"
    for command in (f"python3 {script} trace", f"python3 {script} render --judgment - | wc -l", "echo GSDB_RENDER_FINAL"):
        assert scope.shell(command, classify=True) == ""
    changes = f"python3 {root}/gaussdb-changes/scripts/changes.py --hours 24"
    assert scope.shell(changes, classify=True) == "changes-environment"
    assert scope.shell(changes + " | wc -l", classify=True) == ""


@pytest.mark.parametrize("root", ["$GSDB_SKILLS_DIR", "/data/config/opencode/skills", str(podctl.toolscope.IMAGE_SKILLS)])
@pytest.mark.parametrize("suffix", ["render --help", "render -h", "--session handle render --help",
                                    "render --session handle --help"])
def test_render_usage_runs_without_a_ledger_check(root, suffix):
    """只看用法的 render 不读台账、不提交:不归入提交命令,工具层不按首诊台账拦它(带管道照旧不放行)。"""
    command = "python3 %s/gaussdb-diagnose/scripts/diagnose.py %s" % (root, suffix)
    assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], command) == "allow"
    assert podctl.toolscope.Scope({}).shell(command, classify=True) == ""
    assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], command + " 2>&1 | head -60") == "deny"


@pytest.mark.parametrize("cmd", [
    "date", "date -u", "date -Iseconds", "date +%s", "date -u +%Y-%m-%dT%H:%M:%SZ",
    "date '+%Y-%m-%d %H:%M:%S %Z'", 'date "+%Y-%m-%d %H:%M:%S"', "date -u '+%F %T'", 'date -u "+%F %T"',
    "date '+%F %T' 2>&1", 'date "+%s" 2>/dev/null',
])
def test_date_forms_the_executor_accepts_are_also_allowed_by_the_native_rules(cmd):
    """执行层认 `date '+…'`,原生规则只有 `date +*`,被拒时报错带出整份规则表(约 50KB)触发压缩。"""
    assert podctl.toolscope.Scope({}).shell(cmd)
    assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], cmd) == "allow", cmd


@pytest.mark.parametrize("cmd", [
    "date '+%s' -s 2026-01-01", 'date -u "+%s" --set=2026-01-01', "date '+%s' -f /etc/hostname",
    "date '+%s' > /tmp/x", "date '+%s' >/tmp/x 2>&1",
])
def test_quoted_date_formats_do_not_open_set_file_or_redirect_forms(cmd):
    assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], cmd) == "deny", cmd


@pytest.mark.parametrize("root", ["$GSDB_SKILLS_DIR", "/data/config/opencode/skills", str(podctl.toolscope.IMAGE_SKILLS)])
def test_the_copyable_submission_block_from_triage_is_allowed_and_bound_to_its_ledger(tmp_path, root):
    """首诊和 plan-branch 回包末尾的提交块照抄就能执行,并按块里的台账核对本轮首诊(块里写脚本实际路径或环境变量都行)。"""
    home = tmp_path / "gdaa"
    ledger = home / "evidence" / "10.0.0.9__coredb" / "20261209-004230-4656d2667456.json"
    block = ("python3 %s/gaussdb-diagnose/scripts/diagnose.py render --session qmxfmexw4xu6 "
             "--ledger %s --judgment=- <<'JSON'\n"
             '{"status":"confirmed","root_causes":[{"candidate_id":"E5","db_mechanism":"指定查询的计划需要排序"}],"actions":[]}'
             "\nJSON" % (root, ledger))
    scope = podctl.toolscope.Scope({"GSDB_HOME": str(home)})
    assert _eval_glob_rules(podctl.opencode_permissions({})["bash"], block) == "allow"
    assert scope.shell(block).endswith("\nJSON")
    assert scope.shell(block, classify=True) == "diagnose-render\n%s" % ledger


@pytest.mark.parametrize("root", ["$GSDB_SKILLS_DIR", "/data/config/opencode/skills", str(podctl.toolscope.IMAGE_SKILLS)])
def test_record_is_allowed_and_bound_to_its_ledger_like_the_submission(tmp_path, root):
    """diagnose.py record(技能实测记进台账)照抄就能执行,和 render 一样带出台账给插件核对本轮首诊。
    record 的技能参数是 argparse.REMAINDER:`--` 可写可不写,技能名(第一个位置参数)或 `--` 之后的 --ledger、-h 都归技能。
    只看用法的 record 不归入。"""
    home = tmp_path / "gdaa"
    ledger = home / "evidence" / "10.0.0.9__coredb" / "20261209-004230-4656d2667456.json"
    other = home / "evidence" / "10.0.0.9__coredb" / "20261209-004231-000000000000.json"
    script = root + "/gaussdb-diagnose/scripts/diagnose.py"
    scope = podctl.toolscope.Scope({"GSDB_HOME": str(home)})
    rules = podctl.opencode_permissions({})["bash"]
    heads = ("record --session qmxfmexw4xu6 --ledger %s" % ledger, "--session qmxfmexw4xu6 record --ledger=%s" % ledger,
             "record --ledger %s --dims topsql,waits --timeout 30 --session qmxfmexw4xu6" % ledger)
    tails = ("gaussdb-health --include conn", "gaussdb-topsql --from '2026-12-08 10:00' --to '2026-12-08 10:30'",
             "gaussdb-memanalyze snapshot", "gaussdb-health --help", "gaussdb-topsql --ledger %s" % other)
    for head in heads:
        for sep in (" -- ", " "):
            for tail in tails:
                command = "python3 %s %s%s%s" % (script, head, sep, tail)
                assert _eval_glob_rules(rules, command) == "allow", command
                assert scope.shell(command)
                assert scope.shell(command, classify=True) == "diagnose-record\n%s" % ledger, command
    assert scope.shell("python3 %s record --ledger L-1 -- gaussdb-health" % script, classify=True) == "diagnose-record\nL-1"
    for usage in ("record -h", "record --help", "--session qmxfmexw4xu6 record --help", "record --ledger L-1 --help"):
        assert scope.shell("python3 %s %s" % (script, usage), classify=True) == ""
    piped = "python3 %s record --ledger %s -- gaussdb-health | wc -l" % (script, ledger)
    assert scope.shell(piped, classify=True) == ""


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


def test_diagnosis_does_not_offer_ripgrep_tools():
    runtime = podctl.opencode_permissions({})
    for tool in ("grep", "glob"):
        assert runtime[tool] == "deny"
        for role in ("kb-import", "inspect"):
            assert podctl.opencode_permissions({"AGENT_ROLE": role})[tool]["*"] == "allow"
    assert runtime["skill"]["gaussdb-*"] == "allow"
    assert runtime["read"]["*"] == "allow"
    assert podctl.toolscope.Scope({}).shell("grep -n DDL /workspace/docs/根规范-2.md")
    for cmd in ("rg content", "/usr/bin/rg --files"):
        with pytest.raises(ValueError):
            podctl.toolscope.Scope({}).shell(cmd)
