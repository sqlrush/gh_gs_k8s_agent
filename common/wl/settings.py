"""白名单取数的开关与限额:只从环境变量读,统一在这里解析(别的线只读本模块,不重复解析)。

| 变量 | 取值 | 默认 |
|---|---|---|
| GSDB_WL_MODE | off / search / run / full | full |
| GSDB_WL_BUDGET | 检索,执行,申请 | 3,4,2 |
| GSDB_WL_MAX_ROWS | 整数 | 2000 |
| GSDB_WL_PROPOSAL_DISPLAY | answer / ledger | answer |
| GSDB_WL_PROPOSAL_DML | answer / ledger | answer |
| GSDB_WL_DOUBTFUL | deny / allow | deny |
| GSDB_WL_INSPECT | off / propose / run / full | off |

巡检独立读取 GSDB_WL_INSPECT。所有模式均禁止导出申请。
取值写错时按默认值走,并在 warnings 里说明(开关来自 ConfigMap,写错一个字不能让技能整个用不了)。
"""
from __future__ import annotations

import dataclasses
import os
from typing import Mapping, Optional, Tuple

ENV_MODE = "GSDB_WL_MODE"
ENV_BUDGET = "GSDB_WL_BUDGET"
ENV_MAX_ROWS = "GSDB_WL_MAX_ROWS"
ENV_DISPLAY = "GSDB_WL_PROPOSAL_DISPLAY"
ENV_DML = "GSDB_WL_PROPOSAL_DML"
ENV_DOUBTFUL = "GSDB_WL_DOUBTFUL"
ENV_INSPECT = "GSDB_WL_INSPECT"
ENV_USER_ID = "GSDB_WL_USER_ID"
ENV_INSPECT_HOME = "INSPECT_HOME"

MODES = ("off", "search", "run", "full")
INSPECT_MODES = ("off", "propose", "run", "full")
SHOW_CHOICES = ("answer", "ledger")
DOUBTFUL_CHOICES = ("deny", "allow")

DEFAULT_MODE = "full"
DEFAULT_BUDGET = (3, 4, 2)
DEFAULT_MAX_ROWS = 2000
MAX_ROWS_CEILING = 100000
USER_PLACEHOLDER = "<工号>"

SUBCOMMANDS = ("search", "show", "run", "propose", "proposals", "doctor")
# 各模式放行的子命令。off 只留运维两项(自检、导出申请),不取数也不新增申请
_ALLOWED = {
    "off": ("doctor", "proposals"),
    "search": ("search", "show", "doctor", "proposals"),
    "run": ("search", "show", "run", "doctor", "proposals"),
    "full": SUBCOMMANDS,
}
_INSPECT_ALLOWED = {
    "off": (), "propose": ("propose", "doctor"),
    "run": ("search", "show", "run", "doctor"),
    "full": ("search", "show", "run", "propose", "doctor"),
}


@dataclasses.dataclass(frozen=True)
class WlSettings:
    mode: str = DEFAULT_MODE
    budget: Tuple[int, int, int] = DEFAULT_BUDGET
    max_rows: int = DEFAULT_MAX_ROWS
    proposal_display: str = "answer"
    proposal_dml: str = "answer"
    doubtful: str = "deny"
    inspect_mode: str = "off"
    inspect: bool = False
    user_id: str = ""
    warnings: Tuple[str, ...] = ()

    @property
    def effective_mode(self) -> str:
        return ("inspect:" + self.inspect_mode) if self.inspect else self.mode

    @property
    def allow_doubtful(self) -> bool:
        return self.doubtful == "allow"

    @property
    def create_user(self) -> str:
        return self.user_id or USER_PLACEHOLDER

    def allowed(self, subcommand: str) -> bool:
        table = _INSPECT_ALLOWED.get(self.inspect_mode, ()) if self.inspect else _ALLOWED.get(self.mode, ())
        return subcommand in table

    def refusal(self, subcommand: str) -> Optional[str]:
        """不放行时给一句原因;放行返回 None。"""
        if self.allowed(subcommand):
            return None
        if self.inspect:
            if self.inspect_mode == "off":
                return "巡检环境未启用白名单取数（%s=off）" % ENV_INSPECT
            if self.inspect_mode != "propose":
                return "巡检环境不允许此操作（%s=%s）" % (ENV_INSPECT, self.inspect_mode)
            return "巡检环境只允许提交申请与自检（%s=propose），不执行白名单取数" % ENV_INSPECT
        if self.mode == "off":
            return "白名单取数已关闭（%s=off），请只用诊断技能取数" % ENV_MODE
        return "当前白名单取数模式为 %s，不允许 %s（%s）" % (self.mode, subcommand, ENV_MODE)


def _choice(env: Mapping[str, str], key: str, choices: Tuple[str, ...], default: str):
    raw = str(env.get(key, "") or "").strip().lower()
    if not raw:
        return default, None
    if raw in choices:
        return raw, None
    return default, "%s=%r 不认识（可选 %s），按 %s 处理" % (key, raw, " / ".join(choices), default)


def _budget(env: Mapping[str, str]):
    raw = str(env.get(ENV_BUDGET, "") or "").strip()
    if not raw:
        return DEFAULT_BUDGET, None
    parts = [p.strip() for p in raw.replace("，", ",").split(",")]
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return DEFAULT_BUDGET, "%s=%r 应为「检索,执行,申请」三个非负整数，按 %s 处理" % (
            ENV_BUDGET, raw, ",".join(str(x) for x in DEFAULT_BUDGET))
    return (int(parts[0]), int(parts[1]), int(parts[2])), None


def _max_rows(env: Mapping[str, str]):
    raw = str(env.get(ENV_MAX_ROWS, "") or "").strip()
    if not raw:
        return DEFAULT_MAX_ROWS, None
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_ROWS_CEILING:
        return DEFAULT_MAX_ROWS, "%s=%r 应为 1–%d 的整数，按 %d 处理" % (
            ENV_MAX_ROWS, raw, MAX_ROWS_CEILING, DEFAULT_MAX_ROWS)
    return int(raw), None


def load(env: Optional[Mapping[str, str]] = None) -> WlSettings:
    """按环境变量读开关。不改入参。"""
    env = os.environ if env is None else env
    mode, w1 = _choice(env, ENV_MODE, MODES, DEFAULT_MODE)
    budget, w2 = _budget(env)
    max_rows, w3 = _max_rows(env)
    display, w4 = _choice(env, ENV_DISPLAY, SHOW_CHOICES, "answer")
    dml, w5 = _choice(env, ENV_DML, SHOW_CHOICES, "answer")
    doubtful, w6 = _choice(env, ENV_DOUBTFUL, DOUBTFUL_CHOICES, "deny")
    inspect_mode, w7 = _choice(env, ENV_INSPECT, INSPECT_MODES, "off")
    warnings = tuple(w for w in (w1, w2, w3, w4, w5, w6, w7) if w)
    return WlSettings(
        mode=mode, budget=budget, max_rows=max_rows, proposal_display=display, proposal_dml=dml,
        doubtful=doubtful, inspect_mode=inspect_mode,
        inspect=bool(str(env.get(ENV_INSPECT_HOME, "") or "").strip()) or str(env.get("AGENT_ROLE", "")).strip() == "inspect",
        user_id=str(env.get(ENV_USER_ID, "") or "").strip(), warnings=warnings,
    )
