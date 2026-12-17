"""巡检角色(AGENT_ROLE=inspect,v1.7.0,设计 §7):opencode 配置、工具作用域、子命令、镜像与入口脚本的约定。"""
import json
import pathlib
import re
import sys
import types

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import inspectrole  # noqa: E402
import podctl  # noqa: E402
import reportsrv  # noqa: E402
import toolscope  # noqa: E402

_ENV = {"MODEL_BASE_URL": "u", "MODEL_API_KEY": "k", "MODEL_ID": "deepseek-flash"}
DOCKERFILE = (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
ENTRYPOINT = (_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")


def _cfg(role):
    return podctl.render_opencode_config(dict(_ENV, AGENT_ROLE=role))


# ---- opencode 配置 ---------------------------------------------------------------------------------------------

def test_the_inspector_is_the_only_and_default_agent():
    cfg = _cfg("inspect")
    assert cfg["default_agent"] == "inspector"
    assert set(cfg["agent"]) == {"compaction", "inspector", "general", "explore", "build", "plan", "title"}
    for name in ("general", "explore", "build", "plan", "title"):
        assert cfg["agent"][name] == {"disable": True}
    assert cfg["agent"]["compaction"] == {"prompt": podctl.COMPACTION_PROMPT}
    assert podctl.SUBAGENT_WORKER_NAME not in cfg["agent"], "巡检不派子代理"
    inspector = cfg["agent"]["inspector"]
    assert inspector["mode"] == "primary" and inspector["steps"] == 60
    assert inspector["permission"] == cfg["permission"]


def test_the_inspector_never_asks_never_delegates_never_writes():
    perm = _cfg("inspect")["permission"]
    for name in ("question", "task", "edit", "webfetch", "websearch"):
        assert perm[name] == "deny", name
    runtime = _cfg("runtime")["permission"]
    assert perm["bash"] == runtime["bash"], "命令白名单与诊断相同(gs_ctl 之类本来就不在里面)"
    # 白名单取数(v1.7.1)巡检默认不启用(GSDB_WL_INSPECT=off):不加载这个技能,其余技能与诊断相同
    assert perm["skill"] == dict(runtime["skill"], **{"gaussdb-whitelist": "deny"})
    assert "gaussdb-whitelist" not in runtime["skill"]


def test_the_inspect_turn_plugin_is_added_after_the_runtime_ones():
    plugins = _cfg("inspect")["plugin"]
    assert plugins == list(podctl.OPENCODE_PLUGINS) + list(inspectrole.EXTRA_PLUGINS)
    assert plugins[-1].endswith("/inspect-turn.js"), "排在最后:它的时限封顶与正文改正最后执行"
    assert len(plugins) == len(set(plugins))
    assert inspectrole.config({"plugin": plugins})["plugin"] == plugins, "收尾两次不重复追加"


def test_the_runtime_config_is_unchanged_by_the_inspect_role():
    cfg = _cfg("runtime")
    assert "default_agent" not in cfg and "question" not in cfg["permission"]
    assert not set(inspectrole.EXTRA_PLUGINS) & set(cfg["plugin"])
    assert "inspector" not in cfg["agent"]


def test_the_inspect_config_keeps_the_template_top_level_keys_plus_default_agent():
    tmpl = json.loads(podctl.strip_jsonc((_ROOT / "docker" / "opencode.jsonc.tmpl").read_text(encoding="utf-8")))
    assert set(_cfg("inspect")) == set(tmpl) | {"default_agent"}


def test_an_unknown_role_is_refused_with_the_choices():
    with pytest.raises(podctl.ConfigError) as exc:
        podctl.render_opencode_config(dict(_ENV, AGENT_ROLE="inspector"))
    assert "inspect" in str(exc.value) and "runtime" in str(exc.value)


def test_role_helpers_return_new_objects():
    base = {"edit": "allow", "read": {"*": "allow"}}
    out = inspectrole.permission(base)
    assert base == {"edit": "allow", "read": {"*": "allow"}} and out["edit"] == "deny"
    agents = {"compaction": {"prompt": "p"}, "gsdb-worker": {"mode": "subagent"}}
    got = inspectrole.agents(agents, out)
    assert "gsdb-worker" not in got and agents["compaction"] == {"prompt": "p"}
    got["compaction"]["prompt"] = "changed"
    assert agents["compaction"]["prompt"] == "p"


# ---- 工具作用域 ------------------------------------------------------------------------------------------------

def _scope(tmp_path, role):
    work = tmp_path / "inspect"
    (work / "ses_1").mkdir(parents=True)
    (work / "ses_1" / "trigger.json").write_text("{}", encoding="utf-8")
    env = {"AGENT_ROLE": role, "INSPECT_WORK": str(work), "WORKSPACE": str(tmp_path / "ws"),
           "XDG_CONFIG_HOME": str(tmp_path / "config"), "GSDB_HOME": str(tmp_path / "gdaa"),
           "GSDB_REPORTS_DIR": str(tmp_path / "reports"), "OPENCODE_CONFIG": str(tmp_path / "oc" / "opencode.json")}
    (tmp_path / "ws").mkdir()
    return toolscope.Scope(env), work


def test_the_inspect_work_dir_is_readable_but_not_writable_for_the_inspector(tmp_path):
    scope, work = _scope(tmp_path, "inspect")
    assert scope.path("$INSPECT_WORK/ses_1/trigger.json") == (work / "ses_1" / "trigger.json").resolve()
    assert scope.path(str(work / "ses_1")) == (work / "ses_1").resolve()
    with pytest.raises(toolscope.ScopeError, match="只读"):
        scope.path("$INSPECT_WORK/ses_1/status.json", write=True)


def test_other_roles_do_not_see_the_inspect_work_dir(tmp_path):
    scope, work = _scope(tmp_path, "runtime")
    with pytest.raises(toolscope.ScopeError, match="未授权"):
        scope.path("$INSPECT_WORK/ses_1/trigger.json")
    with pytest.raises(toolscope.ScopeError, match="超出"):
        scope.path(str(work / "ses_1" / "trigger.json"))


def test_the_inspect_work_dir_defaults_to_the_contract_path():
    paths = toolscope.directories({"AGENT_ROLE": "inspect"})
    assert str(paths["INSPECT_WORK"]) == "/var/lib/gsdb/inspect"
    assert "INSPECT_WORK" not in toolscope.directories({"AGENT_ROLE": "runtime"})


# ---- 子命令 ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd, module", [("serve-inspectgw", "inspectgw"), ("serve-inspect-archiver", "inspect_archiver")])
def test_the_inspect_subcommands_start_their_daemons(monkeypatch, cmd, module):
    monkeypatch.setitem(sys.modules, module, types.SimpleNamespace(main=lambda: 7))
    assert podctl.main([cmd]) == 7


def test_the_reports_server_moved_but_podctl_still_exposes_it():
    assert podctl.make_reports_server is reportsrv.make_reports_server


# ---- 镜像(Dockerfile 的 inspect 段)---------------------------------------------------------------------------

def _stage(name):
    m = re.search(r"^FROM (\S+) AS %s\n(.*?)(?=^FROM |\Z)" % re.escape(name), DOCKERFILE, re.M | re.S)
    assert m, "Dockerfile 里没有 %s 段" % name
    return m.group(1), m.group(2)


def test_the_inspect_stage_builds_on_runtime_and_brings_its_own_pieces():
    parent, body = _stage("inspect")
    assert parent == "runtime"
    assert "COPY --from=base /opt/agent/config/opencode/skills/gaussdb-inspect/" in body
    assert "COPY agent/AGENTS-inspect.md /opt/agent/config/opencode/AGENTS.md" in body
    assert re.search(r"^COPY docker/inspectgw\.py docker/inspect_archiver\.py /opt/agent/$", body, re.M)
    assert "COPY docker/inspectlib/ /opt/agent/inspectlib/" in body
    assert "ENV AGENT_ROLE=inspect" in body and "EXPOSE 4097" in body
    assert "inspectrole.EXTRA_PLUGINS" in body, "插件自检要包括 inspect-turn.js"
    assert "127.0.0.1:4093/health" in body
    assert re.search(r"^USER agent$", body, re.M)


def test_the_inspect_daemons_and_their_imports_exist_in_the_repo():
    for rel in ("docker/inspectgw.py", "docker/inspect_archiver.py", "docker/inspectrole.py", "docker/reportsrv.py",
                "docker/inspectlib/__init__.py"):
        assert (_ROOT / rel).is_file(), rel
    _parent, base = _stage("base")
    for mod in ("inspectrole.py", "reportsrv.py"):
        assert "docker/" + mod in base, "podctl 导入 %s,base 段要拷进镜像" % mod


def test_the_runtime_image_has_no_inspect_entry_skill():
    _parent, body = _stage("runtime")
    # v1.7.1 起多一个白名单取数技能 gaussdb-whitelist:runtime 22 个、巡检 23 个
    assert "skills/gaussdb-inspect" in body and '= "22"' in body
    _parent, inspect = _stage("inspect")
    assert '= "23"' in inspect


def test_the_plugin_the_inspect_role_loads_ships_in_the_image():
    for url in inspectrole.EXTRA_PLUGINS:
        name = url.rsplit("/", 1)[1]
        assert (_ROOT / "docker" / "opencode-plugins" / name).is_file(), name


# ---- 入口脚本 --------------------------------------------------------------------------------------------------

def _inspect_branch():
    m = re.search(r'^if \[ "\$\{AGENT_ROLE:-\}" = "inspect" \]; then\n(.*?)^fi\n', ENTRYPOINT, re.M | re.S)
    assert m, "entrypoint.sh 里没有巡检分支"
    return m.group(1), m.start()


def test_the_inspect_branch_runs_three_processes_with_opencode_on_loopback_only():
    body, _start = _inspect_branch()
    assert 'opencode serve --hostname 127.0.0.1 --port "$OPENCODE_PORT" &' in body
    assert "$PODCTL serve-inspect-archiver &" in body and "$PODCTL serve-inspectgw &" in body
    assert "export INSPECT_WORK=${INSPECT_WORK:-$INSPECT_HOME/inspect}" in body
    assert "export INSPECT_HOME=${INSPECT_HOME:-/var/lib/gsdb}" in body
    assert "exit 2" in body, "没有口令不启动"
    assert body.index("serve-inspectgw") > body.index("serve-inspect-archiver"), "入口最后起:先能落盘再接触发"


def test_the_inspect_branch_comes_before_the_personal_nas_steps():
    _body, start = _inspect_branch()
    assert start < ENTRYPOINT.index("# ---- 目录")
    assert 'opencode serve --hostname 0.0.0.0 --port "$OPENCODE_PORT" &' in ENTRYPOINT[start:], "诊断角色照旧"


def test_the_inspect_root_prompt_reaches_the_opencode_config_dir():
    """AGENTS-inspect.md → 镜像 /opt/agent/config/opencode/AGENTS.md → 入口拷到 $XDG_CONFIG_HOME/opencode/,
    opencode 把它当全局指令拼进每个智能体的系统提示(inspector 没有自己的 prompt;2026-12-11 在 1.18.27 上实测)。"""
    _parent, stage = _stage("inspect")
    assert "COPY agent/AGENTS-inspect.md /opt/agent/config/opencode/AGENTS.md" in stage
    body, _start = _inspect_branch()
    assert "export XDG_CONFIG_HOME=/data/config" in body
    assert "cp -R /opt/agent/config/opencode/. /data/config/opencode/" in body
    assert "prompt" not in _cfg("inspect")["agent"]["inspector"], "自带 prompt 会顶掉 opencode 的基础提示,不加"


def test_the_work_dir_and_gsdb_home_are_exported_before_any_process_starts():
    """插件、inspect.py 读 INSPECT_WORK;兜底命令读 GSDB_HOME:三个进程(及 opencode 起的 bash)都从入口继承。"""
    body, _start = _inspect_branch()
    first = min(body.index("opencode serve"), body.index("serve-inspect-archiver"), body.index("serve-inspectgw"))
    for line in ("export INSPECT_WORK=", "export GSDB_HOME=", "export GSDB_SKILLS_DIR="):
        assert -1 < body.index(line) < first, line
