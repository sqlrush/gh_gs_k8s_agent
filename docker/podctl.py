#!/usr/bin/env python3
"""Pod 生命周期里的确定性动作,entrypoint.sh 逐条调用。每个子命令对应 spec §6.2 的一项措施。

只用标准库:镜像里没有别的依赖也能跑;所有输出一句话说清发生了什么,不静默。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import sys
import time
from typing import Dict, List, Mapping, Optional

import inspectrole
import reportsrv
import toolscope

OWNER_NAME = ".owner"
# 版本令牌:任何模式下取得独占标记都换一个新的随机值(固定池化靠它判断保留在槽位里的副本还能不能用)
GEN_NAME = ".gen"
PROVIDER_DEFAULT = "model-service"


class ConfigError(ValueError):
    pass


def _utc_stamp(now: Optional[str] = None) -> str:
    return now or _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------- 渲染配置

def strip_jsonc(src: str) -> str:
    """去掉 // 与 /* */ 注释和尾逗号(字符串内不动),够解析模板用。"""
    out: List[str] = []
    i, n, in_str = 0, len(src), False
    while i < n:
        ch = src[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


# opencode 认的输入模态(capabilities.input 的键)
_MODALITIES = ("text", "image", "audio", "video", "pdf")


def input_modalities(env: Mapping[str, str]) -> Optional[list]:
    """MODEL_INPUT_MODALITIES(如 `text,image`)→ opencode 模型配置里的 modalities.input。不设 = None。

    2026-10-22 用户反馈:知识库导入读照片时 read 报「this model does not support image input」。
    模型本身能看图(deepseek-flash 实测答对红 / 蓝两张图),是配置里只写了模型名:opencode 认不出的模型
    默认按纯文本处理,在客户端就把图片拦下了。声明了 image,read 才把图片交给模型。
    默认不声明——部署样例的 qwen3-32b 不能看图,贸然打开会让读图请求在模型服务那边报错。
    写错的项当场报错并列出可选值,不悄悄忽略(忽略了就是又一次「读不了图、不知道为什么」)。
    """
    raw = (env.get("MODEL_INPUT_MODALITIES") or "").strip()
    if not raw:
        return None
    items = [x.strip().lower() for x in raw.replace(";", ",").split(",") if x.strip()]
    bad = [x for x in items if x not in _MODALITIES]
    if bad:
        raise ConfigError("MODEL_INPUT_MODALITIES=%r 里有不认识的项 %s;可选 %s,逗号分隔,如 text,image"
                          % (raw, "、".join(bad), "、".join(_MODALITIES)))
    return list(dict.fromkeys(["text"] + items))      # text 总要有;去重保序


# 模型思考强度(2026-12-21,v1.7.3):带思考模式的模型服务按请求体里的 reasoning_effort 决定想多深,
# 不传就用服务端默认(DeepSeek 默认 high,另有 max;有的服务最高是 xhigh)。多跳推理的诊断(锁等待链、
# 自治事务、计划跳变)在默认强度下每步只想一两百 token,现场可按模型服务支持的档位调高。
_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def reasoning_effort(env: Mapping[str, str]) -> Optional[str]:
    """MODEL_REASONING_EFFORT → opencode 模型配置 options.reasoningEffort(发给模型服务的 reasoning_effort)。

    不设 = None(不传,用模型服务默认)。写错当场报错并列出可选值;具体支持哪几档看模型服务,
    服务不认的档位会在第一次请求时由服务端报错。
    """
    raw = (env.get("MODEL_REASONING_EFFORT") or "").strip().lower()
    if not raw:
        return None
    if raw not in _REASONING_EFFORTS:
        raise ConfigError("MODEL_REASONING_EFFORT=%r 不认识;可选 %s(以模型服务实际支持的为准)"
                          % (raw, "、".join(_REASONING_EFFORTS)))
    return raw


# 模型的上下文 / 输出上限(2026-12-01,v1.5.5)。
# 现场:同一会话里某次之后每条消息都报模型服务的「业务处理失败(HTTP 200 但正文是错误)」。opencode 1.18.27 只在
# 知道模型上限时才会在快满前自动压缩历史(源码:`if(e.model.limit.context===0)return!1`);自定义接入的模型不在它的
# 模型目录里,配置不写 limit 就是 0 = 未知 → 从不压缩,历史一直涨到模型服务拒收。默认值偏保守:偏小只是早压缩,
# 偏大照样撑爆;现场按模型服务的规格填。写法支持纯数字与 k 后缀(64k = 65536)。
CONTEXT_LIMIT_DEFAULT = 65536
OUTPUT_LIMIT_DEFAULT = 8192
# 下限(2026-12-01):opencode 在「本步用掉的 token ≥ 上下文上限 − 输出上限」时压缩历史(1.18.27 源码,输出上限按
# min(输出上限, 32000) 算)。智能体每步光系统提示加工具定义就约 21k;把上下文设成 24k、输出 8k 时可用的只剩 16k,
# 每步都超,压缩了 81 次直到超时。所以「上下文 − 输出」至少留 24k(固定开销 21k 再加一点对话),上下文至少 32k。
_LIMIT_MIN = {"MODEL_CONTEXT_LIMIT": 32768, "MODEL_OUTPUT_LIMIT": 512}
_INPUT_ROOM_MIN = 24576
_LIMIT_WHY = {"MODEL_CONTEXT_LIMIT": ":智能体每步光系统提示加工具定义就约 21k token,再预留输出就放不下对话,"
                                     "会一轮接一轮地压缩历史直到超时。模型服务的上下文不到 32k 的,这个模型带不动智能体"}


def _token_count(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip().lower().replace("_", "").replace(",", "")
    if not raw:
        return default
    scale = 1024 if raw.endswith("k") else 1
    digits = raw[:-1] if raw.endswith("k") else raw
    if not digits.isdigit():
        raise ConfigError("%s=%r 要填正整数 token 数,如 65536 或 64k" % (name, env.get(name)))
    value = int(digits) * scale
    if value < _LIMIT_MIN[name]:
        raise ConfigError("%s=%r 太小(至少 %d,即 %dk)%s" % (name, env.get(name), _LIMIT_MIN[name],
                                                       _LIMIT_MIN[name] // 1024, _LIMIT_WHY.get(name, "")))
    return value


def model_limits(env: Mapping[str, str]) -> dict:
    """MODEL_CONTEXT_LIMIT / MODEL_OUTPUT_LIMIT → opencode 模型配置里的 limit {context, output}。

    输出上限受两条约束:不超过上下文的一半;上下文减去输出至少留 _INPUT_ROOM_MIN(上下文 32k~48k 时这条更紧,
    例如 32k 只能配 8k 输出 —— 32k + 16k 满足「一半」,但每步可用的只剩 16k,同样压缩不停)。
    """
    context = _token_count(env, "MODEL_CONTEXT_LIMIT", CONTEXT_LIMIT_DEFAULT)
    output = _token_count(env, "MODEL_OUTPUT_LIMIT", OUTPUT_LIMIT_DEFAULT)
    if output * 2 > context:
        raise ConfigError("MODEL_OUTPUT_LIMIT=%d 不能超过 MODEL_CONTEXT_LIMIT=%d 的一半(否则留给历史的空间太小)"
                          % (output, context))
    if context - output < _INPUT_ROOM_MIN:
        raise ConfigError("MODEL_OUTPUT_LIMIT=%d 太大:MODEL_CONTEXT_LIMIT=%d 减去它只剩 %d,至少要留 %d"
                          "(每步系统提示加工具定义约 21k,再加一点对话),否则每步都要压缩历史。"
                          "把 MODEL_OUTPUT_LIMIT 调到 %d 以下,或按模型服务的规格填更大的 MODEL_CONTEXT_LIMIT"
                          % (output, context, context - output, _INPUT_ROOM_MIN, context - _INPUT_ROOM_MIN))
    return {"context": context, "output": output}


# 会话压缩的摘要提示词(2026-12-01,v1.5.5)。opencode 压缩历史时让模型按一份英文模板写摘要(## Objective /
# Important Details / ...),摘要是一条助手消息,界面可能显示出来。agent.compaction.prompt 会替换压缩那次调用的
# 系统提示(1.18.27 实测),这里内置原文一字不改照抄,末尾追加中文要求;用户消息里的模板 opencode 写死,不动。
# 升级 opencode 时要核对内置原文(在二进制里搜 "You are a context summarization agent")。
_COMPACTION_PROMPT_BUILTIN = (
    "You are a context summarization agent. You are given a conversation between a user and an agent. Your goal is "
    "to produce a structured summary matching the format specified so another coding agent can continue the work.\n"
    "\n"
    "Always follow the exact output structure requested by the user prompt. Keep every section, preserve exact file "
    "paths and identifiers when known, and prefer terse bullets over paragraphs.\n"
    "\n"
    "Do not continue the conversation. Do not respond to any questions in the conversation. Only output the "
    "structured summary in the exact format requested by the user prompt. Respond in the same language as the "
    "conversation.\n"
)
_COMPACTION_PROMPT_ZH = (
    "对话是中文时，摘要一律用简体中文写；模板的小节标题也换成对应中文，顺序不变：## 目标、## 重要细节、"
    "## 工作状态（### 已完成 / ### 进行中 / ### 受阻）、## 下一步、## 相关文件。摘要须精炼紧凑（全文尽量控制在 1200 字以内），"
    "每条用一行短要点：禁止抄录 SKILL.md 规则、回答模板、安全红线或白名单全表；但必须原样保留已采集的精确数值与小数"
    "（如命中率、回滚率、耗时、sql_id、会话句柄、文件路径）以及口径限定词（如「非所选时间段」「实时累计」「推断」「估算」「回看不了」），"
    "不得四舍五入抹掉小数或去掉口径限定。诊断题已跑过首诊的，在「重要细节」里原样保留本轮台账路径、会话句柄、"
    "调度计划给出的定向命令和首诊回包末尾的提交命令（diagnose.py render 那一行及其判断 JSON）。"
)
COMPACTION_PROMPT = _COMPACTION_PROMPT_BUILTIN + "\n" + _COMPACTION_PROMPT_ZH + "\n"
# 答完后的压缩不再自动续跑(v1.5.9):opencode 1.18.27 压缩完默认插一条「Continue if you have next steps…」再跑一轮,
# 没有配置开关,只能用插件钩子 experimental.compaction.autocontinue 关。插件不依赖 npm,随镜像装在下面这个路径
# (归 root、只读,模型改不了);不用配置目录里的 plugin/ 自动发现 —— 那个目录对槽位用户可写。逻辑与日志标记见插件文件。
OPENCODE_PLUGINS = tuple("file:///opt/agent/opencode-plugins/" + name
                         for name in ("no-autocontinue.js", "tool-scope.js"))

# 主诊受控并行子代理(v1.6.0, WP3S 实测验证):
# 主代理仅放行自定义 gsdb-* 子代理(禁用内置 general/explore),子代理使用极短提示词、禁止嵌套 task、
# steps=3；分支截止由镜像插件对该子会话调用 abort。GSDB_FANOUT_MAX=0 时可一键降级关闭。
SUBAGENT_WORKER_NAME = "gsdb-worker"
SUBAGENT_WORKER_STEPS = 3
SUBAGENT_WORKER_PROMPT = (
    "你是 GaussDB 专项查证子代理。严格只执行主代理指定的 1 项只读技能脚本，"
    "禁止再派发子代理，不扩查无关项；完成后仅返回一条 ≤1 KB 的紧凑 JSON 对象"
    "（含 branch_id、skill、status、hypothesis_verdict、summary、evidence）。\n"
)


def fanout_enabled(env: Mapping[str, str]) -> bool:
    """GSDB_FANOUT_MAX=0(或负值)时关闭子代理并发;未设或正整数默认开启。"""
    raw = (env.get("GSDB_FANOUT_MAX") or "").strip()
    if not raw:
        return True
    try:
        return int(raw) > 0
    except ValueError:
        return True


def agent_role(env: Mapping[str, str]) -> str:
    role = (env.get("AGENT_ROLE") or ROLE_RUNTIME).strip()
    if role not in ROLES:
        raise ConfigError("AGENT_ROLE=%r 不认识,只能是 %s" % (role, " / ".join(ROLES)))
    return role


def opencode_agents(env: Mapping[str, str]) -> dict:
    """按容器角色与 GSDB_FANOUT_MAX 生成 opencode.json 的 agent 段。"""
    role = agent_role(env)
    agents: Dict[str, dict] = {
        "compaction": {"prompt": COMPACTION_PROMPT},
        "general": {"disable": True},
        "explore": {"disable": True},
    }
    if role == inspectrole.ROLE:                    # 巡检(v1.7.0):只有 inspector,不反问、不派子代理
        return inspectrole.agents(agents, opencode_permissions(env))
    if role == ROLE_RUNTIME and fanout_enabled(env):
        agents[SUBAGENT_WORKER_NAME] = {
            "description": "GaussDB 专项只读查证子代理(单支查证、≤1 KB JSON 返回、禁止嵌套)",
            "mode": "subagent",
            "steps": SUBAGENT_WORKER_STEPS,
            "prompt": SUBAGENT_WORKER_PROMPT,
            "permission": dict(opencode_permissions(env), task="deny"),
        }
    return agents


ROLE_RUNTIME, ROLE_KB_IMPORT = "runtime", "kb-import"
ROLES = (ROLE_RUNTIME, ROLE_KB_IMPORT, inspectrole.ROLE)
skills_dir = toolscope.skills_dir
_SENSITIVE_PATH_DENY = toolscope._SENSITIVE_PATH_DENY
_HEREDOC_HEADER_DENY = toolscope._HEREDOC_HEADER_DENY


# 白名单取数与申请(v1.7.1)的七个开关:平台经 ConfigMap agent-config(envFrom)注入容器环境,opencode 与它起的技能子进程
# (含 diagnose.py record 起的)原样继承,鲲鹏 / Fuyao 沙箱经网关按 GSDB_ 前缀下发 —— 不写进镜像、不落进配置文件,
# 改开关只需改 ConfigMap 并重建 Pod。读法只在技能公共代码 common/wl/settings.py 一处;这里只做两件事:
# 启动时把写错的取值打进 Pod 日志(技能按默认值走),以及开关关掉时不让模型加载这个技能(执行入口另由 toolscope 拦)。
WL_SWITCHES = ("GSDB_WL_MODE", "GSDB_WL_BUDGET", "GSDB_WL_MAX_ROWS", "GSDB_WL_PROPOSAL_DISPLAY",
               "GSDB_WL_PROPOSAL_DML", "GSDB_WL_DOUBTFUL", "GSDB_WL_INSPECT")


def _wl_view(env: Mapping[str, str]):
    """按容器角色读白名单开关:巡检角色按巡检口径(GSDB_WL_INSPECT)。读不到 common/wl/settings.py 时返回 None。"""
    if agent_role(env) == inspectrole.ROLE:
        env = dict(env, INSPECT_HOME=(env.get("INSPECT_HOME") or "").strip() or inspectrole.ROLE)
    return toolscope.wl_settings(env)


def wl_switches(env: Mapping[str, str]) -> Dict[str, str]:
    """环境里实际设了的白名单开关(新字典,只含七个键;没设的不出现,技能按默认值)。"""
    return {k: str(env[k]) for k in WL_SWITCHES if k in env}


def wl_warnings(env: Mapping[str, str]) -> List[str]:
    view = _wl_view(env)
    return list(view.warnings) if view is not None else []


def wl_skill_enabled(env: Mapping[str, str]) -> bool:
    """白名单技能在本角色、本开关下还能不能用来取数或申请(GSDB_WL_MODE=off、巡检 GSDB_WL_INSPECT=off 时不能)。"""
    if agent_role(env) == ROLE_KB_IMPORT:
        return True                                  # 导入镜像不装这个技能,权限照旧
    view = _wl_view(env)
    return view is not None and any(view.allowed(sub) for sub in ("search", "propose"))


def _with_wl_skill_rule(perm: dict, env: Mapping[str, str]) -> dict:
    if wl_skill_enabled(env):
        return perm
    return dict(perm, skill=dict(perm["skill"], **{toolscope.WL_SKILL: "deny"}))


def opencode_permissions(env: Mapping[str, str]) -> dict:
    role = agent_role(env)
    if role == inspectrole.ROLE:
        return _with_wl_skill_rule(inspectrole.permission(toolscope.permissions(env, writable=False, worker=None)), env)
    worker = SUBAGENT_WORKER_NAME if role == ROLE_RUNTIME and fanout_enabled(env) else None
    perm = toolscope.permissions(env, writable=role == ROLE_KB_IMPORT, worker=worker)
    if role == ROLE_RUNTIME:
        # 内置 grep/glob 均调用 rg。诊断仍可用 read 和命令白名单内的系统 grep。
        perm.update(grep="deny", glob="deny")
    return _with_wl_skill_rule(perm, env)


def render_opencode_config(env: Mapping[str, str]) -> dict:
    """所有路由均经凭据代理；运行时文件、配置 API 与工具进程只见占位值。"""
    proxy = (env.get("MODEL_PROXY_URL") or "").strip()
    need = ("MODEL_ID",) if proxy else ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_ID")
    missing = [k for k in need if not env.get(k)]
    if missing:
        raise ConfigError("缺少环境变量:%s(模型服务地址、密钥、模型 id 由平台注入)" % "、".join(missing))
    name = env.get("MODEL_PROVIDER_NAME") or PROVIDER_DEFAULT
    model = env["MODEL_ID"]
    model_def = {"name": model, "limit": model_limits(env)}
    mods = input_modalities(env)
    if mods:
        model_def["modalities"] = {"input": mods, "output": ["text"]}
    effort = reasoning_effort(env)
    if effort:
        model_def["options"] = {"reasoningEffort": effort}
    options = {"baseURL": proxy or "http://127.0.0.1:4099/model", "apiKey": "credproxy"}
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "share": "disabled",                              # 绝不把对话分享到 opencode.ai
        "autoupdate": False,                              # 内网,且版本由镜像钉死
        "shell": toolscope.TOOL_SHELL,
        "permission": opencode_permissions(env),
        "agent": opencode_agents(env),                      # 压缩摘要用中文写;runtime 开启并行时注册 gsdb-worker 子代理
        "plugin": list(OPENCODE_PLUGINS),                 # 答完后的压缩不再自动续跑(见 OPENCODE_PLUGINS)
        "provider": {
            name: {
                "npm": "@ai-sdk/openai-compatible",
                "name": name,
                "options": options,
                "models": {model: model_def},
            }
        },
        "model": "%s/%s" % (name, model),
    }
    # 巡检角色:默认智能体 inspector、多一个 inspect-turn.js 插件(inspectrole.py);其余角色原样
    return inspectrole.config(cfg) if agent_role(env) == inspectrole.ROLE else cfg


_ALIAS_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
_ALIAS_LINE = re.compile(r"^\s*(?P<name>[^=\s]+)\s*=\s*(?P<ip>[^/\s]+)\s*/\s*(?P<db>[^/\s]+)\s*$")


def parse_instance_aliases(text: str):
    """GRMP_INSTANCE_ALIASES → (别名清单, 写错的行)。每项 `别名=实例IP/库名  # 说明`,换行或分号分隔。

    写错的行**不让 Pod 起不来**(只影响这一个功能),但也不悄悄丢掉:原文进 instance_aliases_errors,
    login --list 时说出来。别名重复(不分大小写)只认第一个。
    """
    items, errors, seen = [], [], set()
    parts = [p for line in (text or "").splitlines() for p in line.split(";")]
    for i, raw in enumerate(p for p in parts if p.strip()):
        body, _, note = raw.partition("#")
        m = _ALIAS_LINE.match(body)
        if not m:
            errors.append("第 %d 项「%s」:要写成 别名=实例IP/库名" % (i + 1, raw.strip()))
            continue
        name, ip, db = m.group("name"), m.group("ip"), m.group("db")
        if not _ALIAS_NAME.match(name):
            errors.append("第 %d 项「%s」:别名只能用字母、数字、._-" % (i + 1, raw.strip()))
        elif name.lower() in seen:
            errors.append("第 %d 项「%s」:别名 %s 重复,只认第一个" % (i + 1, raw.strip(), name))
        else:
            seen.add(name.lower())
            items.append({"name": name, "ip": ip, "database": db, "note": note.strip()})
    return items, errors


def render_gdaa_config(env: Mapping[str, str]) -> str:
    host = env.get("GRMP_API_HOST")
    if not host:
        raise ConfigError("缺少环境变量 GRMP_API_HOST(中间件地址由平台注入)")
    port = int(env.get("GRMP_API_PORT") or 8080)
    # 2026-09-18 中间件加固:配了 Appkey 就必须有 SM2 私钥,启动时就拒——拖到第一次请求会表现成
    # 中间件鉴权失败,排查方向被带到中间件那边。旋钮(GRMP_SIGN_*)由 skill 直接读环境变量,这里不落盘。
    # 走凭据代理(GRMP_PROXY_SOCKET)时私钥在代理那边,本容器本来就没有,由代理核对。
    appkey = env.get("GRMP_APPKEY", "")
    if appkey and not env.get("GRMP_SM2_PRIVATE_KEY") and not env.get("GRMP_PROXY_SOCKET"):
        raise ConfigError("配了 GRMP_APPKEY=%s 却没有 GRMP_SM2_PRIVATE_KEY(SM2 私钥由平台以 Secret grmp-sm2 注入)" % appkey)
    text = ("# 由 podctl 在 Pod 启动时按环境变量生成;不要手工改,重启即覆盖。\n"
            "connection_mode: api\n"
            "api_connection:\n"
            "  - host: %s\n"
            "    port: %d\n"
            "    token_env: GRMP_AUTH_TOKEN\n" % (host, port)
            + ("    appkey_env: GRMP_APPKEY\n" if appkey else ""))
    aliases, errors = parse_instance_aliases(env.get("GRMP_INSTANCE_ALIASES", ""))
    # json.dumps 的结果是合法的 YAML 流式写法:中文、引号、冒号都不用另外转义
    if aliases:
        text += "instance_aliases:\n" + "".join("  - %s\n" % json.dumps(a, ensure_ascii=False) for a in aliases)
    if errors:
        text += "instance_aliases_errors:\n" + "".join("  - %s\n" % json.dumps(e, ensure_ascii=False) for e in errors)
    return text


def _write_private(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ---------------------------------------------------------------- .owner 独占

def _read_owner(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_owner(path: pathlib.Path, pod: str) -> None:
    _write_private(path, json.dumps({"pod": pod, "ts": time.time()}))


def owner_acquire(dir_: pathlib.Path, pod: str, stale_s: int = 90, wait_s: int = 55) -> bool:
    """同一个用户目录同一时刻只许一个 Pod 打开 opencode.db。新旧 Pod 交接时最多等 wait_s 秒。"""
    path = pathlib.Path(dir_) / OWNER_NAME
    deadline = time.time() + wait_s
    while True:
        cur = _read_owner(path)
        age = time.time() - float(cur.get("ts") or 0)
        if not cur or cur.get("pod") == pod or age >= stale_s:
            _write_owner(path, pod)
            # 按需模式也要换:否则这个人在按需模式下用过之后,池化里他的旧保留副本会被当成最新的
            _write_private(pathlib.Path(dir_) / GEN_NAME, secrets.token_hex(16))
            how = "接管过期标记 %s" % cur.get("pod") if cur and cur.get("pod") != pod else "新建"
            print("独占标记: 本 Pod %s 持有(%s)" % (pod, how))
            return True
        if time.time() >= deadline:
            print("独占标记: 另一个 Pod %s 仍持有 %s(%d 秒前刷新),不启动" % (cur.get("pod"), path, int(age)))
            return False
        time.sleep(5)


def owner_refresh(dir_: pathlib.Path, pod: str) -> bool:
    path = pathlib.Path(dir_) / OWNER_NAME
    if _read_owner(path).get("pod") != pod:
        return False
    _write_owner(path, pod)
    return True


def owner_release(dir_: pathlib.Path, pod: str) -> None:
    path = pathlib.Path(dir_) / OWNER_NAME
    if _read_owner(path).get("pod") == pod:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- SQLite

def _integrity_ok(db: pathlib.Path) -> bool:
    """**空文件不算通过。**

    SQLite 把 0 字节文件当成一个合法的空库,`integrity_check` 照样回 ok。
    如果拿它当备份恢复,结果是「用一个空库覆盖,并打印恢复成功」——
    用户看到的是正常启动加一个空的对话列表,没有任何报错。
    所以先看文件头:真库前 16 字节是 `SQLite format 3\\0`。
    """
    try:
        if db.stat().st_size == 0:
            return False
        with open(db, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return False
    except OSError:
        return False
    try:
        con = sqlite3.connect(db)
        try:
            row = con.execute("pragma integrity_check").fetchone()
        finally:
            con.close()
    except sqlite3.DatabaseError:
        return False
    return bool(row) and row[0] == "ok"


# 备份文件名:opencode.db.<UTC 时间戳>,时间戳形如 20260102T000000Z。
# **不能用 `opencode.db.*` 通配。** 那个通配还会命中 SQLite 的侧车文件
# `opencode.db.<时间戳>-wal` / `-shm`,而 `-wal` 按字典序排在同名备份之后 ——
# 「取最新一份」于是取到侧车。侧车常是 0 字节,配合上面那个空库洞,
# 结果是「恢复成功」+ 历史全空。它同时还会把轮转的份数算错。
_BACKUP_RE = re.compile(r"^opencode\.db\.\d{8}T\d{6}Z$")


def _backups(bdir: pathlib.Path) -> List[pathlib.Path]:
    if not bdir.is_dir():
        return []
    return sorted(p for p in bdir.iterdir() if _BACKUP_RE.match(p.name))


def db_check(db: pathlib.Path, backup_dir: pathlib.Path) -> str:
    """返回 ok / absent / restored / reset。损坏时留证、恢复、报出——不静默。"""
    db = pathlib.Path(db)
    if not db.exists():
        print("数据库自检: %s 不存在,首次启动,opencode 将新建" % db)
        return "absent"
    if _integrity_ok(db):
        print("数据库自检: 完整性检查通过(%s)" % db)
        return "ok"
    corrupt = db.with_name("opencode.db.corrupt-%s" % _utc_stamp())
    for suffix in ("", "-wal", "-shm"):
        src = db.with_name(db.name + suffix)
        if src.exists():
            src.rename(corrupt.with_name(corrupt.name + suffix))
    print("数据库自检: %s 损坏,已改名为 %s 留证" % (db.name, corrupt.name))
    for cand in reversed(_backups(pathlib.Path(backup_dir))):
        if _integrity_ok(cand):
            shutil.copy2(cand, db)
            print("数据库自检: 已从备份 %s 恢复;该备份之后的对话丢失" % cand.name)
            return "restored"
        print("数据库自检: 备份 %s 也损坏,跳过" % cand.name)
    print("数据库自检: 没有可用备份,以空库启动;历史对话丢失,请从 NAS 快照找回")
    return "reset"


def db_checkpoint(db: pathlib.Path) -> None:
    db = pathlib.Path(db)
    if not db.exists():
        return
    con = sqlite3.connect(db)
    try:
        con.execute("pragma wal_checkpoint(TRUNCATE)")
    finally:
        con.close()
    print("WAL 已合并回主库(%s)" % db)


def db_backup(db: pathlib.Path, backup_dir: pathlib.Path, keep: int = 3, now: Optional[str] = None) -> pathlib.Path:
    db = pathlib.Path(db)
    bdir = pathlib.Path(backup_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    target = bdir / ("opencode.db.%s" % _utc_stamp(now))
    src = sqlite3.connect(db)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)                       # 一致性快照,不依赖文件系统复制
    finally:
        dst.close()
        src.close()
    os.chmod(target, 0o600)
    for old in (_backups(bdir)[:-keep] if keep > 0 else []):
        old.unlink()
    print("退出备份: %s(保留最近 %d 份)" % (target.name, keep))
    return target


def log_prune(dir_: pathlib.Path, days: int = 7) -> List[pathlib.Path]:
    dir_ = pathlib.Path(dir_)
    if not dir_.is_dir():
        return []
    cutoff = time.time() - days * 86400
    removed = []
    for p in dir_.glob("*.log"):
        if p.stat().st_mtime < cutoff:
            p.unlink()
            removed.append(p)
    return removed


# 报告只读端口(4097):1.7.0 拆到 reportsrv.py;子命令与单测仍从这里取同名函数
make_reports_server = reportsrv.make_reports_server


# ---------------------------------------------------------------- CLI

def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="podctl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("render-opencode-config")
    p.add_argument("--out", required=True)
    p = sub.add_parser("render-gdaa-config")
    p.add_argument("--out", required=True)
    for name in ("owner-acquire", "owner-refresh", "owner-release"):
        p = sub.add_parser(name)
        p.add_argument("--dir", required=True)
        p.add_argument("--pod", required=True)
        if name == "owner-acquire":
            p.add_argument("--stale-s", type=int, default=90)
            p.add_argument("--wait-s", type=int, default=55)
    p = sub.add_parser("db-check")
    p.add_argument("--db", required=True)
    p.add_argument("--backup-dir", required=True)
    p = sub.add_parser("db-checkpoint")
    p.add_argument("--db", required=True)
    p = sub.add_parser("db-backup")
    p.add_argument("--db", required=True)
    p.add_argument("--backup-dir", required=True)
    p.add_argument("--keep", type=int, default=3)
    p = sub.add_parser("log-prune")
    p.add_argument("--dir", required=True)
    p.add_argument("--days", type=int, default=7)
    # 2026-09-21 本地态策略:启动 load、运行中定期 sync、收尾 finish。详见 statesync.py
    for name in ("state-load", "state-sync", "state-finish"):
        p = sub.add_parser(name)
        p.add_argument("--nas", required=True, help="$NAS_ME")
        p.add_argument("--local", required=True, help="本地态根目录(/data/state)")
    # 报告只读端口:大盘的数据口(entrypoint 在 opencode 之后拉起)
    # 固定池化(2026-10-23):槽位容器的 1 号进程(先清盘再等管家的指令)与管家的控制接口,参数来自环境变量
    sub.add_parser("pool-slot")
    sub.add_parser("pool-steward")
    # 凭据代理(2026-10-23):按需模式 Pod 的伴生容器,中间件令牌、SM2 私钥、模型 Key 只在它那里
    sub.add_parser("serve-credproxy")
    p = sub.add_parser("serve-reports")
    p.add_argument("--dir", required=True)
    p.add_argument("--port", type=int, default=4097)
    p.add_argument("--kb-dir", default="", help="共享知识库目录;给了才有 /_kb/catalog.json")
    # 网页剪藏接收(2026-10-27,只在导入容器):网关把管理员剪藏的网页转到这里,落进知识库收件目录。参数来自环境变量
    p = sub.add_parser("serve-clip")
    p.add_argument("--port", type=int, default=4095)
    # Fuyao 运行模式(2026-11-17,docs/specs/2026-11-17-fuyao-sandbox-design.md):
    # 沙箱里(root,网关经 envd 调)启动器与收尾、后台同步、凭据中继;集群里的状态服务与凭据代理服务
    sub.add_parser("fuyao-start")
    p = sub.add_parser("fuyao-stop")
    p.add_argument("--release", action="store_true", help="同时放开本人目录的独占(删除沙箱之前)")
    sub.add_parser("fuyao-syncloop")
    # 把旧导入沙箱救出来的、还没发布的知识库改动并进新导入沙箱(1.5.7,scripts/fuyao-kb-rescue-save.py 存的包)
    p = sub.add_parser("fuyao-kb-restore")
    p.add_argument("--bundle", required=True)
    sub.add_parser("serve-credrelay")
    sub.add_parser("serve-credproxy-net")
    # 巡检镜像(v1.7.0,AGENT_ROLE=inspect):对外的过滤层(4097)与落盘守护进程(127.0.0.1:4093),参数来自环境变量
    sub.add_parser("serve-inspectgw")
    sub.add_parser("serve-inspect-archiver")
    p = sub.add_parser("serve-statesvc")
    p.add_argument("--nas", default="/nas")
    p.add_argument("--listen", default="0.0.0.0:8090")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    a = _parser().parse_args(argv)
    try:
        if a.cmd == "render-opencode-config":
            _write_private(pathlib.Path(a.out),
                           json.dumps(render_opencode_config(os.environ), ensure_ascii=False, indent=2) + "\n")
            for warning in wl_warnings(os.environ):          # 开关写错不拦启动:技能按默认值走,日志里点名
                print("白名单开关: %s" % warning, file=sys.stderr)
        elif a.cmd == "render-gdaa-config":
            _write_private(pathlib.Path(a.out), render_gdaa_config(os.environ))
        elif a.cmd == "owner-acquire":
            return 0 if owner_acquire(pathlib.Path(a.dir), a.pod, a.stale_s, a.wait_s) else 1
        elif a.cmd == "owner-refresh":
            return 0 if owner_refresh(pathlib.Path(a.dir), a.pod) else 1
        elif a.cmd == "owner-release":
            owner_release(pathlib.Path(a.dir), a.pod)
        elif a.cmd == "db-check":
            db_check(pathlib.Path(a.db), pathlib.Path(a.backup_dir))
        elif a.cmd == "db-checkpoint":
            db_checkpoint(pathlib.Path(a.db))
        elif a.cmd == "db-backup":
            if pathlib.Path(a.db).exists():
                db_backup(pathlib.Path(a.db), pathlib.Path(a.backup_dir), a.keep)
        elif a.cmd == "log-prune":
            n = len(log_prune(pathlib.Path(a.dir), a.days))
            print("日志清理: 删除 %d 个超过 %d 天的 .log" % (n, a.days))
        elif a.cmd == "serve-reports":
            # 令牌经环境变量传(不放命令行:同容器里 ps 能看到命令行)
            make_reports_server(pathlib.Path(a.dir), a.port, user_id=os.environ.get("GSDB_USER_ID", ""),
                                kb_dir=pathlib.Path(a.kb_dir) if a.kb_dir else None,
                                token=os.environ.get("REPORTS_TOKEN", "")).serve_forever()
        elif a.cmd == "pool-slot":
            import slotrun
            return slotrun.main()
        elif a.cmd == "serve-credproxy":
            import credproxy
            return credproxy.main()
        elif a.cmd == "serve-clip":
            import clipd
            return clipd.main(a.port)
        elif a.cmd == "pool-steward":
            import poolsteward
            return poolsteward.serve()
        elif a.cmd == "fuyao-start":
            import fuyao
            return fuyao.start()
        elif a.cmd == "fuyao-stop":
            import fuyao
            return fuyao.stop(release=a.release)
        elif a.cmd == "fuyao-syncloop":
            import fuyao
            return fuyao.syncloop()
        elif a.cmd == "fuyao-kb-restore":
            import fuyao
            return fuyao.kb_restore(a.bundle)
        elif a.cmd == "serve-credrelay":
            import credproxy
            return credproxy.main_relay()
        elif a.cmd == "serve-credproxy-net":
            import credproxy
            return credproxy.main_network()
        elif a.cmd == "serve-inspectgw":
            import inspectgw
            return inspectgw.main()
        elif a.cmd == "serve-inspect-archiver":
            import inspect_archiver
            return inspect_archiver.main()
        elif a.cmd == "serve-statesvc":
            import statesvc
            return statesvc.main(["--nas", a.nas, "--listen", a.listen])
        elif a.cmd in ("state-load", "state-sync", "state-finish"):
            import statesync
            lay = statesync.Layout(nas=pathlib.Path(a.nas), local=pathlib.Path(a.local))
            if a.cmd == "state-load":
                statesync.load(lay)
                statesync.mark_dirty(lay)     # load 之后才打标记:load 失败时不要留下假痕迹
            elif a.cmd == "state-sync":
                print(statesync.sync(lay).line())
            else:
                statesync.finish(lay)
    except ConfigError as exc:
        print("配置错误: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
