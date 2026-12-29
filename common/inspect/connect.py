"""第 0 轮登录:把触发里的实例换成登录参数,复用 gaussdb-login 的整套登录逻辑(设计 §3.3 第 0 轮)。

**为什么用子进程跑 login.py 而不是重写一遍。** 登录要做连通性验证、库名核实与切库、白名单核对、环境档案建档、
会话落盘,这些在 login.py 里已经过多轮现场修正;巡检照抄一份必然走样。这里只负责:
  1. 实例 → 登录参数:登记过的实例别名用 --alias,IP 用 --ip(库名缺省 postgres,中间件按 dataIp 定位实例,
     库名只决定取数落在哪个库),直连模式用 --conn;
  2. 跑 login.py,从输出里取会话句柄与主备角色;
  3. 选中这个会话,拿到 runner、实例键和环境档案,供首诊与平台探查用。
"""
from __future__ import annotations

import dataclasses
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from .. import access, config as gconfig, session as gsession
from ..config import ConfigError
from ..env_profile import store as ep_store
from . import target_db
from .trigger import Trigger

DEFAULT_DB = "postgres"
UNLISTED = "实例库清单里没有"          # login.py 登录输出里「这个库名不在实例上」的固定说法(_unlisted_cell)
LOGIN_TIMEOUT_S = 90.0
MAX_ERROR_CHARS = 300
_IPV4 = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_HANDLE = re.compile(r"会话句柄：`([^`\s]+)`")
_ROLE = re.compile(r"(主库|备机)（in_recovery=(?:true|false)）")
MODE_API = gconfig.MODE_API


class TargetError(ValueError):
    """实例既不是 IP,也不是登记过的实例别名 / 连接名:属于触发输入不合法,按「被拒」处理。"""


class LoginError(RuntimeError):
    """登录失败(连不上、验证不过):属于执行失败,按 failed 处理。"""


@dataclasses.dataclass(frozen=True)
class Target:
    instance: str
    argv: Tuple[str, ...]
    database: str
    note: str = ""
    guess: bool = False                 # 库名是猜的(见 trigger.db_guess):库清单里没有时改按 fallback 登录


@dataclasses.dataclass(frozen=True)
class Login:
    handle: str
    role: str
    text: str


@dataclasses.dataclass(frozen=True)
class Opened:
    runner: Any
    instance_key: str
    profile: Any
    data_ip: str
    database: str
    exec_database: str = ""             # 没能切到所问的库时,读数实际取自哪个库;切到了为空


def is_ip(text: str) -> bool:
    value = str(text or "").strip()
    return bool(_IPV4.match(value)) or (":" in value and all(c in "0123456789abcdefABCDEF:" for c in value))


def known_names() -> Tuple[str, ...]:
    """部署时登记的实例别名(纯文本触发里认实例用)。配置读不到时返回空,不让整次巡检失败。"""
    try:
        return tuple(a.name for a in gconfig.instance_aliases())
    except (ConfigError, OSError):
        return ()


def _alias(name: str, aliases: Sequence[Any]) -> Optional[Any]:
    want = str(name or "").strip().lower()
    return next((a for a in aliases if str(getattr(a, "name", "")).lower() == want), None)


def _database_of(trigger: Trigger, given_db: str) -> Tuple[str, bool]:
    """(库名, 是不是猜的)。写明的(字段或原话)最准;其次是智能体读原话得出、原话里确有其词的(与诊断首诊同一
    做法:库名由模型从原话里读);最后才是紧跟在实例后面的词。"""
    db = (trigger.db or "").strip()
    if db and not trigger.db_guess:
        return db, False
    if target_db.said(given_db, trigger.said_text(), trigger.instance):
        return given_db.strip(), True
    return db, bool(db)


def resolve_target(trigger: Trigger, *, mode: str, aliases: Sequence[Any] = (), given_db: str = "") -> Target:
    """触发 → 登录目标。given_db:智能体读原话得出的库名(inspect.py start --database),原话里没有的不用。"""
    inst = trigger.instance.strip()
    db, guess = _database_of(trigger, given_db)
    if mode != MODE_API:
        return Target(inst, ("--conn", inst), db)
    hit = _alias(inst, aliases)
    if hit is not None:
        argv = ("--alias", str(hit.name)) + (("--database", db) if db else ())
        used = db or str(getattr(hit, "database", "") or "")
        return Target(inst, argv, used, _db_note(trigger, db, used), guess)
    if is_ip(inst):
        used = db or DEFAULT_DB
        return Target(inst, ("--ip", inst, "--database", used), used, _db_note(trigger, db, used), guess)
    raise TargetError("实例「%s」既不是 IP，也不是部署时登记的实例别名" % inst)


def _db_note(trigger: Trigger, db: str, used: str) -> str:
    if db:                               # 几个名字里智能体认准了一个:照它登录,同时写明别的没看
        return "触发里像库名的有几个（%s），按 %s 登录，只看了这个库" % (
            "、".join(trigger.db_conflict), used) if trigger.db_conflict else ""
    if trigger.db_conflict:
        return "触发里写了几个库（%s），分不清要看哪个，按 %s 登录" % ("、".join(trigger.db_conflict), used)
    return "触发没有给库名，按 %s 登录" % used if used == DEFAULT_DB else ""


def without_guess(target: Target) -> Target:
    """猜的库名不在实例的库清单里:改按默认库(别名登记的库 / postgres)登录的目标,写明原因。"""
    note = "触发文字里的「%s」不在实例的库清单里，没有当成库名" % target.database
    if target.argv[0] == "--alias":
        return Target(target.instance, target.argv[:2], "", note)
    return Target(target.instance, target.argv[:2] + ("--database", DEFAULT_DB), DEFAULT_DB,
                  note + "，按 %s 登录" % DEFAULT_DB)


def _tail(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return " ".join(lines[-4:])[:MAX_ERROR_CHARS]


def login(script: str, target: Target, *, timeout_s: float = LOGIN_TIMEOUT_S,
          env: Optional[Mapping[str, str]] = None,
          run: Callable[..., Any] = subprocess.run) -> Login:
    """跑 login.py;成功返回句柄与主备角色,失败抛 LoginError(带 login.py 自己的说明)。"""
    command = [sys.executable, script, *target.argv]
    try:
        proc = run(command, capture_output=True, text=True, timeout=max(5.0, float(timeout_s)),
                   env=dict(env if env is not None else os.environ))
    except subprocess.TimeoutExpired as exc:
        raise LoginError("登录超时（%.0f 秒）" % float(exc.timeout or timeout_s)) from exc
    except OSError as exc:
        raise LoginError("登录脚本无法执行：%s" % exc) from exc
    out = proc.stdout or ""
    found = _HANDLE.search(out)
    if proc.returncode != 0 or not found:
        raise LoginError("登录失败：%s" % (_tail((proc.stderr or "") + "\n" + out) or "退出码 %s" % proc.returncode))
    role = _ROLE.search(out)
    return Login(found.group(1), role.group(1) if role else "", out)


def open_session(handle: str, *, timeout: Optional[int] = None) -> Opened:
    """选中会话并取 runner、实例键、环境档案(与 diagnose.py 同一取法)。"""
    gsession.use(handle)
    os.environ[gsession.ENV_HANDLE] = handle          # 子进程(包装的 diagnose 子命令)继承
    runner = access.for_conn(None, timeout=timeout)
    conn = getattr(runner, "conn", None)
    if conn is None:
        conn = gconfig.resolve(None)
    key = ep_store.instance_key_for(conn)
    return Opened(runner, key, ep_store.load_profile(key), str(getattr(conn, "data_ip", "") or getattr(
        conn, "host", "") or ""), str(getattr(conn, "route_db", "") or getattr(conn, "database", "") or ""),
                  "" if getattr(conn, "route_db", "") else str(getattr(conn, "exec_database", "") or ""))


def switch_note(target: Target, opened: Opened) -> str:
    """没有切到所问的库(库清单里没有这个名字,或中间件没按库名切过去):写明读数取自哪个库,不当成已经切过去。"""
    actual = opened.exec_database
    if not actual or not target.database or actual.lower() == target.database.lower():
        return ""
    return "没有切到「%s」，读数取自 %s，业务库里的表、索引与执行计划没有核实" % (target.database, actual)


def version_of(profile: Any) -> str:
    layer = getattr(profile, "version_layer", None)
    text = " ".join(x for x in (getattr(layer, "product", ""), getattr(layer, "patch", "")
                                or getattr(layer, "major", "")) if x)
    return text.strip()


def role_of(login_role: str, profile: Any) -> str:
    """主备:登录时实测的优先;没有就看环境档案(档案里的 unknown 不算)。"""
    if login_role:
        return login_role
    role = str(getattr(getattr(profile, "version_layer", None), "role", "") or "")
    return {"primary": "主库", "standby": "备机"}.get(role.lower(), "")


def mgmt_session(opened: Opened) -> Any:
    """本实例的管控接口会话(按 dataIp 定位实例);没有 dataIp(直连模式)或适配层不在时为 None,平台数据全记成没查。"""
    if not opened.data_ip:
        return None
    try:
        from ..mgmt import MgmtSession
    except ImportError:
        return None
    return MgmtSession(opened.runner, opened.data_ip, db_clock=opened.profile)
