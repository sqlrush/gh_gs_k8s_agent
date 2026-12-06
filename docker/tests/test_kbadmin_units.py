"""导入环境给知识库管理员的固定运维动作(docker/kbadmin.py = gsdb-kb-admin,经 sudo;1.5.7)。

用户定(2026-12-02):导入环境里模型要能自己查到底、自己动手修,但只能是一组固定动作,不能变成任意 root 执行
(导入的文档里可能有提示词注入)。钉住:
- 只认 status / log / sync / restart-sync 四个、不带别的参数;不是 root 不干;不是导入沙箱不干;
- sudoers 只列这四条完整命令(没有通配),visudo 检查通过;只装进导入镜像,诊断镜像没有;
- 本程序与它导入的代码都归 root(/opt/agent 归 root、程序用 python -I、不读 agent 可写的技能目录);
- 输出里内部地址、目录可以有,令牌、口令、认证头一律打码(日志里混进来的也一样);
- 动作本身真管用:status 给全没发布的文件与单元状态,sync 真把改动发出去,restart-sync 重建同步单元;
- 模型的 bash 白名单:kb.py sync-* 放行(经技能脚本调 sudo),直接 sudo / 直接调这个程序不放行。
"""
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))
sys.path.insert(0, str(_ROOT / "agent"))

import fuyao  # noqa: E402
import kbadmin  # noqa: E402

_spec = importlib.util.spec_from_file_location("kbsync_tests_for_admin", pathlib.Path(__file__).with_name("test_kbsync_units.py"))
_kt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_kt)
nas, sandbox, status_dir = _kt.nas, _kt.sandbox, _kt.status_dir         # 同一套夹具:真的状态服务 + 一台导入沙箱
SUDOERS = _ROOT / "docker" / "sudoers-gsdb-kb-admin"


def _admin(monkeypatch, capsys, verb, journal=None):
    monkeypatch.setattr(kbadmin.os, "geteuid", lambda: 0)
    monkeypatch.setattr(kbadmin, "_journal", lambda unit, n: list(journal or ["12:00 知识库已发布 v1(写入 1、删除 0)"]))
    monkeypatch.setattr(kbadmin, "_unit", lambda f, name: {"name": name, "active": "active", "sub": "running",
                                                           "restarts": "2", "since": "Wed 2026-12-02 12:00:00 CST"})
    rc = kbadmin.main([verb])
    return rc, json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------- 只认四个固定动作

@pytest.mark.parametrize("argv", [[], ["status", "x"], ["publish"], ["sync;id"], ["--help"], ["restart-sync", "--force"]])
def test_only_the_four_fixed_verbs_with_no_arguments(argv, monkeypatch, capsys):
    monkeypatch.setattr(kbadmin.os, "geteuid", lambda: 0)
    assert kbadmin.main(argv) == 2 and "只认这四个" in capsys.readouterr().err


def test_refuses_without_root_and_outside_the_import_sandbox(sandbox, monkeypatch, capsys):
    assert kbadmin.main(["status"]) == 2 and "root" in capsys.readouterr().err
    monkeypatch.setattr(kbadmin.os, "geteuid", lambda: 0)
    monkeypatch.setattr(fuyao, "read_env_file", lambda p: {"GSDB_KIND": "runtime"})
    assert kbadmin.main(["status"]) == 2 and "只在知识库导入沙箱" in capsys.readouterr().err


def test_the_program_runs_isolated_python_and_imports_only_root_owned_code():
    head = (_ROOT / "docker" / "kbadmin.py").read_text(encoding="utf-8").splitlines()[0]
    assert head == "#!/usr/local/bin/python3 -I", "-I:不看 PYTHONPATH 等环境变量与用户目录"
    assert kbadmin.SKILLS_DIR == "/opt/agent/config/opencode/skills" and "/data/config" not in kbadmin.SKILLS_DIR
    df = (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "chown -R root:root /opt/agent && chmod -R a+rX /opt/agent && chmod -R go-w /opt/agent" in df, \
        "root 跑的代码归 root:导入环境的模型能写 agent 的文件"
    assert "chown -R agent:agent /opt/agent" not in df


# ---------------------------------------------------------------- sudoers 与镜像

def test_sudoers_lists_exactly_the_four_complete_commands():
    rules = [ln for ln in SUDOERS.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    assert len(rules) == 1
    user, rest = rules[0].split(None, 1)
    assert user == "agent" and rest.startswith("ALL=(root) NOPASSWD: ")
    cmds = [c.strip() for c in rest[len("ALL=(root) NOPASSWD: "):].split(",")]
    assert cmds == ["/usr/local/sbin/gsdb-kb-admin %s" % v for v in kbadmin.VERBS]
    assert "*" not in rules[0] and "ALL=(ALL)" not in rules[0] and "SETENV" not in rules[0]


@pytest.mark.skipif(not os.path.exists("/usr/sbin/visudo") and shutil.which("visudo") is None, reason="本机没有 visudo")
def test_sudoers_file_parses():
    visudo = "/usr/sbin/visudo" if os.path.exists("/usr/sbin/visudo") else shutil.which("visudo")
    r = subprocess.run([visudo, "-cf", str(SUDOERS)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_only_the_import_image_gets_the_program_and_the_rule():
    df = (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stages = re.split(r"(?m)^FROM ", df)
    imp = next(s for s in stages if s.startswith("base AS kb-import"))
    others = "".join(s for s in stages if not s.startswith("base AS kb-import"))
    for needle in ("COPY docker/kbadmin.py /usr/local/sbin/gsdb-kb-admin",
                   "COPY docker/sudoers-gsdb-kb-admin /etc/sudoers.d/gsdb-kb-admin", "chmod 0440 /etc/sudoers.d/gsdb-kb-admin"):
        assert needle in imp and needle not in others
    e2b = (_ROOT / "docker" / "Dockerfile.e2b").read_text(encoding="utf-8")
    assert "gsdb-kb-admin" not in e2b and " sudo " in e2b, "沙箱模板预装 sudo;规则来自导入镜像,诊断模板没有"


# ---------------------------------------------------------------- 模型的 bash 白名单

def _decides():
    spec = importlib.util.spec_from_file_location("podctl_tests_for_admin", pathlib.Path(__file__).with_name("test_podctl.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._opencode_decides


@pytest.mark.parametrize("cmd, want", [
    ("python3 $GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py sync-check", "allow"),
    ("python3 $GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py sync-now", "allow"),
    ("python3 $GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py sync-log", "allow"),
    ("python3 $GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py sync-restart", "allow"),
    ("python3 $GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py sync-restore inbox/sync-conflicts/20261202-153000-v5", "allow"),
    ("python3 /data/config/opencode/skills/gaussdb-kb/scripts/kb.py sync-check 2>&1", "allow"),
    ("sudo -n /usr/local/sbin/gsdb-kb-admin status", "deny"),
    ("/usr/local/sbin/gsdb-kb-admin sync", "deny"),
    ("sudo -n /usr/local/sbin/gsdb-kb-admin restart-sync; id", "deny"),
    ("journalctl -u gsdb-statesync", "deny"),
    ("systemctl restart gsdb-statesync", "deny"),
])
def test_the_import_role_runs_the_sync_commands_only_through_kb_py(cmd, want):
    import podctl
    scope = podctl.toolscope.Scope({"AGENT_ROLE": "kb-import"})
    if want == "allow":
        assert scope.shell(cmd)
    else:
        with pytest.raises(ValueError):
            scope.shell(cmd)


# ---------------------------------------------------------------- 动作本身

def test_status_gives_the_details_with_internals_but_never_the_token(sandbox, status_dir, monkeypatch, capsys):
    root, data, _units, _up, env = sandbox
    for i in range(60):
        (data / "kb" / "cases" / ("n%02d.md" % i)).write_text("x", encoding="utf-8")
    token = env["GSDB_SANDBOX_TOKEN"]
    rc, out = _admin(monkeypatch, capsys, "status", journal=["读令牌 %s" % token, "Authorization: Bearer abcdefgh123",
                                                             "MODEL_API_KEY=sk-secret-1", "连不上状态服务(10.0.0.8:8090)"])
    assert rc == 0 and out["pending"] == 60 and len(out["pending_files"]) == 60, "状态文件只列 50 个,这里给全"
    assert out["state_service"] == env["GSDB_STATE_URL"] and out["sync_record"] == fuyao.KB_STATE, "内部地址与目录可以给管理员看"
    assert out["unit"]["restarts"] == "2" and out["version"] == 0
    raw = json.dumps(out, ensure_ascii=False)
    assert token not in raw and "abcdefgh123" not in raw and "sk-secret-1" not in raw
    assert "10.0.0.8:8090" in raw and "***" in raw


def test_sync_publishes_right_away(sandbox, status_dir, monkeypatch, capsys):
    root, data, _units, _up, _env = sandbox
    (data / "kb" / "cases" / "now.md").write_text("马上发", encoding="utf-8")
    rc, out = _admin(monkeypatch, capsys, "sync")
    assert rc == 0 and out["ok"] is True and out["version"] == 1
    assert (root / "kb" / "cases" / "now.md").read_text(encoding="utf-8") == "马上发"
    rc, out = _admin(monkeypatch, capsys, "sync")
    assert rc == 0 and out["skipped"] == "unchanged" and out["refresh"]["skipped"] == "current"


def test_log_returns_the_last_lines_redacted(sandbox, monkeypatch, capsys):
    rc, out = _admin(monkeypatch, capsys, "log", journal=["a", "password=hunter2", "b"])
    assert rc == 0 and out["lines"] == ["a", "password=***", "b"] and out["unit"] == fuyao.UNIT_SYNC


def test_restart_rebuilds_the_sync_unit(sandbox, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(fuyao, "run_unit", lambda name, argv, **kw: calls.append((name, argv, kw)))
    monkeypatch.setattr(fuyao, "active", lambda name: True)
    monkeypatch.setattr(kbadmin.time, "sleep", lambda s: None)
    rc, out = _admin(monkeypatch, capsys, "restart-sync")
    assert rc == 0 and out["ok"] is True
    (name, argv, kw), = calls
    assert name == fuyao.UNIT_SYNC and argv[-1] == "fuyao-syncloop" and kw["restart"] == "always"
    assert kw["env_path"] == fuyao.ROOT_ENV, "与启动器同一份 root 环境:不带 agent 给的任何东西"
