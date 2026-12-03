"""关闭 opencode 运行时联网安装插件依赖(2026-12-02,v1.5.7)。

opencode 1.18.27 每次建项目实例都会在后台用进程内的 npm 安装 @opencode-ai/plugin 并做依赖审计;能连上 npm 仓库时
内存冲高数百 MB、事件循环卡住数十秒(槽位 2GiB 被 OOM、健康检查连败被重启)。镜像里用 npm 的环境变量关掉:
只用本地缓存(没有缓存就立即放弃)、不审计。这里核对每一条起 opencode 的路都带着这几个变量:
- K8s 固定池化:槽位 1 号进程 `podctl pool-slot` 继承镜像 ENV,原样传给 opencode(端到端见 test_slotrun_units);
- K8s 按需模式:entrypoint.sh 是 1 号进程,继承镜像 ENV;
- 鲲鹏沙箱:压层后的模板照 docker/Dockerfile 补回 ENV,但 systemd 服务拿不到镜像 ENV,由启动器 fuyao.agent_env 补。
"""
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import fuyao  # noqa: E402

# 期望值:只用本地缓存、不审计(另外两项只是去掉 npm 的提示)
WANT = {"npm_config_offline": "true", "npm_config_audit": "false",
        "npm_config_fund": "false", "npm_config_update_notifier": "false"}


def _stage_env(dockerfile: str) -> dict:
    """阶段名 → 该阶段自己写的 ENV(续行合并、注释去掉;不沿 FROM 继承)。"""
    text = (_ROOT / "docker" / dockerfile).read_text(encoding="utf-8")
    joined = re.sub(r"\\\n", " ", "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("#")))
    stages, cur = {}, None
    for ln in joined.splitlines():
        op, _, arg = ln.strip().partition(" ")
        if op.upper() == "FROM":
            m = re.match(r"(\S+)(?:\s+AS\s+(\S+))?", arg, re.I)
            cur = m.group(2) or m.group(1)
            stages[cur] = {"from": m.group(1), "env": {}}
        elif op.upper() == "ENV" and cur:
            stages[cur]["env"].update(re.findall(r"(\w+)=(\S+)", arg))
    return stages


def _npm(env: dict) -> dict:
    return {k: v for k, v in env.items() if k.startswith("npm_config_")}


def test_the_base_stage_turns_off_the_background_npm_install():
    st = _stage_env("Dockerfile")
    assert _npm(st["base"]["env"]) == WANT
    for image in ("runtime", "kb-import"):                  # 两个镜像都从 base 来,不能在中途改掉
        assert st[image]["from"] == "base" and not _npm(st[image]["env"]), image


@pytest.mark.parametrize("target", ["runtime-e2b", "kbimport-e2b"])
def test_both_flattened_sandbox_templates_carry_it(target):
    """FROM scratch 会把 ENV 清空,两个模板目标都要补回(守卫测试另外核对与 docker/Dockerfile 键值一致)。"""
    st = _stage_env("Dockerfile.e2b")
    assert st[target]["from"] == "scratch" and _npm(st[target]["env"]) == WANT


@pytest.mark.parametrize("kind", ["runtime", "kb-import"])
def test_the_sandbox_launcher_hands_it_to_the_systemd_unit_that_runs_opencode(kind):
    """鲲鹏沙箱里 opencode 由 systemd 服务(entrypoint.sh)起,镜像 ENV 不生效,只认启动器写的环境文件。"""
    env = fuyao.agent_env({"GSDB_SANDBOX_ID": "sbx-1"}, kind)
    assert _npm(env) == WANT


def test_the_sandbox_launcher_does_not_let_platform_env_switch_it_back_on():
    """启动器只转发 GRMP_ / MODEL_ / KB_ / GSDB_ / OPENCODE_ 开头的平台变量,npm 的设置只来自镜像那一份。"""
    env = fuyao.agent_env({"npm_config_offline": "false", "npm_config_audit": "true"}, "runtime")
    assert _npm(env) == WANT


def test_entrypoint_does_not_drop_the_environment_before_starting_opencode():
    sh = (_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "opencode serve" in sh
    assert not re.search(r"\benv\s+-i\b|unset\s+npm_config|npm_config_\w+=(?!\$)", sh), \
        "entrypoint.sh 不应清掉或改写 npm_config_*(按需模式与沙箱都靠它把镜像 / 启动器给的值带给 opencode)"
