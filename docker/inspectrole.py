"""巡检角色(AGENT_ROLE=inspect,v1.7.0,设计 §7)的 opencode 配置:在诊断(runtime)那份上收紧。

  · 只有一个主智能体 inspector,而且默认就是它(default_agent);build、plan 关掉,general、explore 照旧关;
  · 不反问:question 一律 deny;不派子代理:task 一律 deny(也不注册 gsdb-worker);
  · 只读:edit deny;工具作用域对导入以外的角色本来就只读(toolscope.Scope.path),gs_ctl 这类命令本来就不在白名单;
  · 步数上限 STEPS;会话标题不让模型生成(title 关掉)—— 标题由触发方给,是文件夹名的一段;
  · 插件多一个 inspect-turn.js(给工具进程注入会话号、标题、创建时刻;时限按会话创建时刻计时)。
模型、凭据代理、压缩提示词与 runtime 相同,由 podctl.render_opencode_config 统一生成后交给 config() 收尾。

过滤层(inspectgw.py)另外把每个请求的 agent 强制成 inspector、剥掉 permission 等字段;这里的配置是第二道:
就算有请求绕过过滤层直达 opencode(它只听 127.0.0.1),拿到的也只是这一个只读、不反问的智能体。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping

ROLE = "inspect"
AGENT = "inspector"
STEPS = 60
# 在 runtime 的入口插件(podctl.OPENCODE_PLUGINS)之后追加;镜像构建时的插件加载自检按两者之和核对(Dockerfile inspect 段)
EXTRA_PLUGINS = ("file:///opt/agent/opencode-plugins/inspect-turn.js",)
DISABLED = ("general", "explore", "build", "plan", "title")
DESCRIPTION = "GaussDB 巡检:按触发输入只读取证、给出结论;不反问、不派子代理、不做任何变更"


def permission(base: Mapping[str, Any]) -> Dict[str, Any]:
    """runtime 只读那份(toolscope.permissions(writable=False, worker=None))再收紧 → 新字典。"""
    return dict(base, edit="deny", task="deny", question="deny", webfetch="deny", websearch="deny")


def agents(base: Mapping[str, Any], perm: Mapping[str, Any]) -> Dict[str, Any]:
    """agent 段:保留压缩提示词,关掉其余内置智能体,注册 inspector。"""
    out = {name: dict(spec) for name, spec in base.items() if name == "compaction"}
    out.update({name: {"disable": True} for name in DISABLED})
    out[AGENT] = {"description": DESCRIPTION, "mode": "primary", "steps": STEPS, "permission": dict(perm)}
    return out


def config(cfg: Mapping[str, Any]) -> Dict[str, Any]:
    """整份配置收尾:默认智能体与插件清单(runtime 的那几个 + EXTRA_PLUGINS)。"""
    plugins = [p for p in cfg.get("plugin") or [] if p not in EXTRA_PLUGINS] + list(EXTRA_PLUGINS)
    return dict(cfg, default_agent=AGENT, plugin=plugins)
