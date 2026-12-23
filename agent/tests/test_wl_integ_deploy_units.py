"""白名单取数的部署接入(v1.7.1,wl-integrate):开关、权限、巡检口径、交付清单。

  · ConfigMap agent-config 带七个开关(+ 申请工号),默认值与 IMPL-SPEC 第 2 节一致,off 加引号(否则 YAML 解析成布尔);
    各部署形态都整份 envFrom agent-config,开关不写进镜像;
  · podctl:开关关掉(诊断 GSDB_WL_MODE=off、巡检 GSDB_WL_INSPECT=off)时不让模型加载 gaussdb-whitelist,写错的取值打进日志;
  · toolscope:巡检环境 off 时白名单技能整个拒绝(含经 record 转交的 run),propose 时只放行 propose / doctor;
    诊断环境不在这里拦(技能自己按开关判);诊断角色被拒时的改写示例指一条白名单的正路;
  · 交付:诊断包与巡检包带上 gaussdb-whitelist、common/wl 与新证据模块,七个开关登记进补充说明的环境变量表。
"""
import importlib.util
import pathlib
import re
import sys

import pytest
import yaml

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_ROOT = _AGENT.parent
sys.path.insert(0, str(_ROOT / "docker"))

import podctl  # noqa: E402
import toolscope  # noqa: E402

DEFAULTS = {"GSDB_WL_MODE": "full", "GSDB_WL_BUDGET": "3,4,2", "GSDB_WL_MAX_ROWS": "2000",
            "GSDB_WL_PROPOSAL_DISPLAY": "answer", "GSDB_WL_PROPOSAL_DML": "answer", "GSDB_WL_DOUBTFUL": "deny",
            "GSDB_WL_INSPECT": "off"}


def test_configmap_carries_the_seven_switches_with_spec_defaults():
    data = yaml.safe_load((_ROOT / "k8s" / "base" / "configmap-agent.yaml").read_text(encoding="utf-8"))["data"]
    assert {k: data[k] for k in DEFAULTS} == DEFAULTS, "全是字符串(off 不加引号会被解析成 False)"
    assert data["GSDB_WL_USER_ID"] == ""
    assert set(podctl.WL_SWITCHES) == set(DEFAULTS)


@pytest.mark.parametrize("rel", ["k8s/templates/runtime.yaml", "k8s/base/inspect.yaml", "k8s/templates/kb-import.yaml"])
def test_every_pod_reads_the_whole_agent_config(rel):
    assert re.search(r"configMapRef:\s*\{name:\s*agent-config\}", (_ROOT / rel).read_text(encoding="utf-8")), rel


def test_pool_slots_and_fuyao_sandboxes_get_the_switches_without_extra_code():
    pool = (_ROOT / "k8s" / "tools" / "render-pool.py").read_text(encoding="utf-8")
    assert '"envFrom": [{"configMapRef": {"name": "agent-config"}}]' in pool
    fuyao = (_ROOT / "docker" / "fuyao.py").read_text(encoding="utf-8")
    assert re.search(r'_AGENT_PREFIXES = \([^)]*"GSDB_"', fuyao), "Fuyao 按 GSDB_ 前缀把网关下发的键转给 opencode"
    slot = (_ROOT / "docker" / "slotrun.py").read_text(encoding="utf-8")
    assert "GSDB_WL" not in slot, "槽位不该把开关当凭据洗掉"


def test_podctl_hides_the_skill_when_the_switch_is_off():
    assert "gaussdb-whitelist" not in podctl.opencode_permissions({})["skill"]
    assert podctl.opencode_permissions({"GSDB_WL_MODE": "off"})["skill"]["gaussdb-whitelist"] == "deny"
    assert podctl.opencode_permissions({"GSDB_WL_MODE": "search"})["skill"] == {"*": "deny", "gaussdb-*": "allow"}
    inspect = {"AGENT_ROLE": "inspect"}
    assert podctl.opencode_permissions(inspect)["skill"]["gaussdb-whitelist"] == "deny", "巡检默认不放行"
    assert "gaussdb-whitelist" not in podctl.opencode_permissions(dict(inspect, GSDB_WL_INSPECT="propose"))["skill"]
    assert "gaussdb-whitelist" not in podctl.opencode_permissions({"AGENT_ROLE": "kb-import", "GSDB_WL_MODE": "off"})["skill"]


def test_podctl_reports_misspelled_switches_and_passes_only_the_seven():
    assert podctl.wl_warnings({}) == []
    (warning,) = podctl.wl_warnings({"GSDB_WL_MODE": "fulll"})
    assert "GSDB_WL_MODE" in warning and "full" in warning
    assert podctl.wl_switches({"GSDB_WL_MODE": "run", "GRMP_API_HOST": "h"}) == {"GSDB_WL_MODE": "run"}


def _scope(env, tmp_path):
    base = {"WORKSPACE": str(tmp_path), "GSDB_HOME": str(tmp_path / "gdaa"), "STATE_LOCAL": str(tmp_path)}
    return toolscope.Scope(dict(base, **env), str(tmp_path))


WL = "python3 %s/gaussdb-whitelist/scripts/whitelist.py %s --session s1"
RECORD = ("python3 %s/gaussdb-diagnose/scripts/diagnose.py record --session s1 --ledger %s "
          "-- gaussdb-whitelist run --id 601")


@pytest.mark.parametrize("env, sub, allowed", [
    ({}, "search", True), ({}, "propose", True),
    ({"AGENT_ROLE": "inspect"}, "search", False), ({"AGENT_ROLE": "inspect"}, "doctor", False),
    ({"INSPECT_HOME": "/var/lib/gsdb/inspect"}, "propose", False),
    ({"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": "propose"}, "propose", True),
    ({"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": "propose"}, "doctor", True),
    ({"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": "propose"}, "run", False),
])
def test_toolscope_gates_the_skill_in_the_inspect_role(tmp_path, env, sub, allowed):
    scope = _scope(env, tmp_path)
    command = WL % (toolscope.IMAGE_SKILLS, sub)
    if allowed:
        assert "whitelist.py" in scope.shell(command)
    else:
        with pytest.raises(toolscope.ScopeError) as exc:
            scope.shell(command)
        assert "巡检环境" in str(exc.value)


def test_toolscope_also_gates_record_relays_in_the_inspect_role(tmp_path):
    command = RECORD % (toolscope.IMAGE_SKILLS, tmp_path / "gdaa" / "evidence" / "k" / "L.json")
    assert "diagnose.py" in _scope({}, tmp_path).shell(command)
    for env in ({"AGENT_ROLE": "inspect"}, {"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": "propose"}):
        with pytest.raises(toolscope.ScopeError):
            _scope(env, tmp_path).shell(command)


def test_refusal_points_the_runtime_role_to_the_whitelist_but_not_other_roles():
    for reason in ("命令未授权", "只允许预置技能入口"):
        assert "gaussdb-whitelist" in toolscope.refusal(reason)
        assert toolscope.refusal(reason) == toolscope.refusal(reason, role="runtime")
        assert "gaussdb-whitelist" not in toolscope.refusal(reason, role="inspect")
        assert "gaussdb-whitelist" not in toolscope.refusal(reason, role="kb-import")
        assert len(toolscope.refusal(reason)) <= 600, "插件只透传 600 字以内的拒绝说明"
    assert "gaussdb-whitelist" not in toolscope.refusal("路径超出授权目录")


def test_toolscope_reads_the_switches_from_the_one_settings_module():
    from common.wl import settings
    view = toolscope.wl_settings({"GSDB_WL_MODE": "run"})
    assert view is not None and view.mode == "run"
    assert toolscope.WL_SUBCOMMANDS == settings.SUBCOMMANDS


def _manifest():
    spec = importlib.util.spec_from_file_location("wl_integ_manifest", _ROOT / "delivery" / "manifest.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_delivery_manifest_ships_the_skill_and_documents_the_switches():
    m = _manifest()
    assert "gaussdb-whitelist" in m.PACKAGES["diag"]["skills"] and "gaussdb-whitelist" in m.PACKAGES["inspect"]["skills"]
    assert "gaussdb-whitelist" not in m.PACKAGES["kbimport"]["skills"]
    diag = m.COMMON["diag"]
    assert {"evidence/wl_proposals.py", "evidence/wl_answer.py", "wl/*"} <= set(diag)
    for key in (*DEFAULTS, "GSDB_WL_USER_ID"):
        pkgs, required, desc = m.ENV[key]
        assert set(pkgs) == {"diag", "inspect"} and required == "否" and desc


def test_image_counts_include_the_new_skill():
    dockerfile = (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert '| wc -l)" = "22"' in dockerfile and '| wc -l)" = "23"' in dockerfile
    assert "21 diagnostic skills" in dockerfile


def test_the_word_whitelist_in_other_commands_is_not_mistaken_for_a_relay(tmp_path):
    command = "python3 %s/gaussdb-kb/scripts/kb.py query --q whitelist" % toolscope.IMAGE_SKILLS
    assert "kb.py" in _scope({"AGENT_ROLE": "inspect"}, tmp_path).shell(command)



# ---------------------------------------------------------------- w3 真模型评测后的修正(v1.7.1)

LONG_GAP = "备库 report-svc 报表多次报 canceling statement，当前只看到报表会话长时间持最老 xmin、无法区分是锁冲突还是快照冲突" * 2


def test_long_text_arguments_do_not_crash_the_scope(tmp_path):
    """说明文字超过文件名长度上限时,原先拿去 is_symlink 报 File name too long,整条命令被当成意外拒掉。"""
    cmd = 'python3 %s/gaussdb-whitelist/scripts/whitelist.py propose --session s1 --gap "%s" --sql "SELECT 1"' % (
        toolscope.IMAGE_SKILLS, LONG_GAP)
    assert LONG_GAP in _scope({}, tmp_path).shell(cmd)
    record = RECORD % (toolscope.IMAGE_SKILLS, tmp_path / "gdaa" / "evidence" / "k" / "L.json")
    assert "--local-sql" in _scope({}, tmp_path).shell(record + ' --local-sql "%s"' % ("SELECT a, b FROM t WHERE x " * 30))


def test_whitelist_text_flags_with_a_slash_are_not_rewritten_as_paths(tmp_path):
    """--impact「连接串/口令」原先被当成工作区里的相对路径,改写成 /data/workspace/… 传给技能(申请区块里多出路径)。"""
    cmd = ('python3 %s/gaussdb-whitelist/scripts/whitelist.py propose --session s1 --impact 能确认是连接串/口令问题 '
           '--param role:String:账号/角色:app --sql "SELECT 1"' % toolscope.IMAGE_SKILLS)
    out = _scope({}, tmp_path).shell(cmd)
    assert "能确认是连接串/口令问题" in out and str(tmp_path) not in out and "role:String:账号/角色:app" in out
    other = "python3 %s/gaussdb-health/scripts/health.py --out a/b.json" % toolscope.IMAGE_SKILLS
    assert str(tmp_path) in _scope({}, tmp_path).shell(other), "别的技能的路径参数照旧按路径核对"


def test_backslash_continuations_before_the_input_block_are_joined(tmp_path):
    cmd = ("python3 %s/gaussdb-whitelist/scripts/whitelist.py propose --session s1 \\\n  --purpose 账号上限 \\\n"
           "  --gap 缺账号上限 --sql-stdin <<'SQL'\nSELECT rolname FROM pg_roles \\\nSQL" % toolscope.IMAGE_SKILLS)
    out = _scope({}, tmp_path).shell(cmd)
    assert "--purpose" in out and "--gap" in out and out.endswith("<<'SQL'\nSELECT rolname FROM pg_roles \\\nSQL")
    assert toolscope._join_continuations("a \\\\\nb") == "a \\\\\nb", "转义的反斜杠不是续行"


def test_a_record_relay_with_a_local_sql_input_block_passes(tmp_path):
    cmd = (RECORD % (toolscope.IMAGE_SKILLS, tmp_path / "gdaa" / "evidence" / "k" / "L.json")
           + " --local-sql-stdin <<'SQL'\nSELECT datname, count(*) AS n FROM t GROUP BY datname\nSQL")
    out = _scope({}, tmp_path).shell(cmd)
    assert "--local-sql-stdin" in out and out.endswith("<<'SQL'\nSELECT datname, count(*) AS n FROM t GROUP BY datname\nSQL")
    assert toolscope.Scope(dict(WORKSPACE=str(tmp_path), GSDB_HOME=str(tmp_path / "gdaa")), str(tmp_path)).shell(
        cmd, classify=True).startswith("diagnose-record")


@pytest.mark.parametrize("mode", ["run", "full"])
def test_inspect_must_record_through_inspect_entry(tmp_path, mode):
    env = {"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": mode, "GSDB_WL_MODE": "off"}
    scope = _scope(env, tmp_path)
    assert podctl.wl_skill_enabled(env)
    assert "whitelist.py" in scope.shell(WL % (toolscope.IMAGE_SKILLS, "search"))
    direct = WL % (toolscope.IMAGE_SKILLS, "run")
    runtime = RECORD % (toolscope.IMAGE_SKILLS, tmp_path / "gdaa" / "evidence" / "k" / "L.json")
    for command in (direct, runtime):
        with pytest.raises(toolscope.ScopeError, match="inspect.py record"):
            scope.shell(command)
    assert "inspect.py" in scope.shell(runtime.replace("diagnose", "inspect"))


def test_inspect_mount_and_harbor_switches_are_real():
    config = (_ROOT / "k8s/base/inspect.yaml").read_text()
    assert "mountPath: /nas/kb, subPath: kb, readOnly: true" in config
    assert config.count("mountPath: /nas/kb") == 1
    entry = (_ROOT / "docker/entrypoint.sh").read_text().split("export INSPECT_HOME=")[1].split("opencode serve")[0]
    assert "export GSDB_KB_DIR=$NAS_KB" in entry
    compose = yaml.safe_load((_ROOT / "eval/harbor/env/compose/services.yaml").read_text())
    env = compose["services"]["main-inspect"]["environment"]
    assert env["GSDB_WL_INSPECT"] == "${GSDB_WL_INSPECT:-off}"
    assert env["GSDB_WL_BUDGET"] == "${GSDB_WL_BUDGET:-3,4,2}"
