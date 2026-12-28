"""首诊自带登录(v1.7.7,diagnose.py triage --alias <别名> / --ip <实例IP> --database <库名>)。

起因(通用):诊断问题的第一步原先是「加载 gaussdb-login → login.py(不少还先跑一次 --list)→ 拿句柄首诊」,
登录单独占一个模型步(每步 20–90 秒),别名写错时还要再来一步。现在首诊命令没有会话时自己登录:
  · --alias <别名> [--database <库名>]、--ip <实例IP> --database <库名>:按给的目标登录;
  · 别名没有登记(或把库名当成了别名)、或者根本没说目标时,按默认实例登录(说明里标「默认」的那个,只登记了一个
    别名时就是它),登录段第一行写明用的是哪个实例;没有默认实例就不猜,列出登记过的别名后退出(退出码 2);
  · 已经带了本对话的会话、目标又是同一个实例时照旧复用会话;追问换了实例(别名 / 地址 / 库名对不上)才重新登录。
登录本身照旧是 gaussdb-login 的 login.py(子进程:连通性验证、库名核对、建档、写会话都不变),这里只拼参数、
取句柄,并把登录输出截成「# 已登录」那一段(句柄、实例、库、兼容模式、验证)加知识库一行;完整的登录信息
(白名单分布、环境档案摘要)用 login.py --status 看。
连接水位(v1.7.8):环境档案摘要整节不进登录段,但其中登录时采样的全部连接数和可用上限要留下 —— 问连接不够、
拿不到连接时这就是第一手读数,丢了模型就得再跑一次 --status。登录段末尾补一行「全部连接 N 条，占可用上限 M 条」,
口径(登录时采样 / 建档时的快照)照摘要原样写。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from typing import Any, Callable, List, Optional, Sequence

from ..env_profile.apps import TOTALS_HEAD

LOGIN_TIMEOUT_S = 60.0
DEFAULT_MARK = "默认"                   # 与 gaussdb-login/scripts/login.py 的 DEFAULT_MARK 同一口径
HANDLE = re.compile(r"^\*\*会话句柄：`([a-z0-9]{4,16})`\*\*", re.M)
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,62}")
_IP = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}|[0-9A-Fa-f:]{2,39}")
_DATABASE = re.compile(r"[A-Za-z_][A-Za-z0-9_$\-]{0,62}")
_UNKNOWN = ("没有叫「", "这是已登记的库名")      # login.py 认不出别名时 stderr 的固定开头
_STOP = ("会话已写入", "## ")
_KB_LINE = "> 知识库："
# 连接水位:全部连接数与口径取自「按应用汇总的连接」一行;可用上限(max_connections − sysadmin_reserved_connections)
# 先取活跃提示里写明的,再取行为预期里的「连接上限 M」(开了线程池时那里只写 max_connections)
_TOTALS = re.compile(r"^- \*\*%s\*\*（(?P<label>[^；）]+)；全部 (?P<total>\d+) 条" % TOTALS_HEAD)
_HINTED_LIMIT = re.compile(r"全部连接 \d+ 条已到可用上限 (\d+) 的")
_BEHAVIOR = "- **行为预期**："
_USABLE_LIMIT = re.compile(r"(?:：|；)连接上限 (\d+)(?=；|$)")
_MAX_CONNECTIONS = re.compile(r"连接上限 max_connections=(\d+)")
WATERMARK = "- **连接水位**（%s）：%s"
USAGE = "全部连接 %d 条，占可用上限 %d 条（%.0f%%）"
USAGE_MAX = "全部连接 %d 条，占 max_connections（%d）的 %.0f%%"
USAGE_UNKNOWN = "全部连接 %d 条，可用上限没有取到"

NOTE_FALLBACK = "别名「%s」没有登记，已按默认实例「%s」登录（%s / %s）；回答里写明用的是哪个实例。"
NOTE_UNNAMED = "问题里没指明实例，已按默认实例「%s」登录（%s / %s）；回答里写明用的是哪个实例。"
STATUS_HINT = "完整登录信息（白名单分布、环境档案摘要）：python3 $GSDB_SKILLS_DIR/gaussdb-login/scripts/login.py --status --session %s"
NO_DEFAULT = ("没能登录：%s登记过的别名：%s。按用户说的实例重跑首诊：`triage --alias <别名>`；不在清单里的库，"
              "向用户要实例 IP 和库名，用 `triage --ip <实例IP> --database <库名>`。")
BAD_TARGET = "没能登录：参数「%s」不是别名、实例 IP 或库名的写法。"
TIMEOUT = "没能登录：login.py 超时（%d 秒没有返回，未建立会话）。"


@dataclass(frozen=True)
class Target:
    alias: str = ""
    ip: str = ""
    database: str = ""


@dataclass(frozen=True)
class Login:
    handle: str = ""
    banner: str = ""        # 打在首诊输出最前面的登录段(含说明)
    note: str = ""          # 别名没登记 / 没指明实例时按默认实例登录的说明
    error: str = ""
    code: int = 0


def target_of(args: Any, conn: Any = None) -> Target:
    """命令行给的目标;只给了库名、本对话又有会话时,就是同一实例上的那个库。"""
    target = Target(*(str(getattr(args, k, "") or "").strip() for k in ("alias", "ip", "database")))
    if target.database and not (target.alias or target.ip) and getattr(conn, "data_ip", ""):
        return replace(target, ip=str(conn.data_ip))
    return target


def default_alias(aliases: Sequence[Any]) -> Optional[Any]:
    """说明里标「默认」的第一个别名;只登记了一个别名时就是它;都没有返回 None。"""
    marked = next((a for a in aliases if DEFAULT_MARK in (getattr(a, "note", "") or "")), None)
    return marked or (aliases[0] if len(aliases) == 1 else None)


def _resolve(target: Target, aliases: Sequence[Any]) -> Optional[Target]:
    """别名换成登记的地址与库名;认不出的别名返回 None。"""
    if not target.alias:
        return target
    hit = next((a for a in aliases if a.name.lower() == target.alias.lower()), None)
    return Target(hit.name, hit.ip, target.database or hit.database) if hit else None


def needed(args: Any, current: str, conn: Any, aliases: Sequence[Any]) -> bool:
    """要不要自己登录:给了连接名(gsql 模式 -c)不登;没有会话就登;有会话时只在目标换了实例或库时登。"""
    if getattr(args, "conn", None):
        return False
    if not current:
        return True
    target = target_of(args)
    if not (target.alias or target.ip or target.database):
        return False
    want = _resolve(target, aliases)
    if want is None:
        return True
    # api 模式的实例是 dataIp;gsql 直连没有 dataIp,实例就是 host
    ip = str(getattr(conn, "data_ip", "") or getattr(conn, "host", "") or "")
    database = str(getattr(conn, "database", "") or "")
    return bool((want.ip and want.ip != ip) or (want.database and want.database != database))


def _bad(target: Target) -> str:
    for value, shape in ((target.alias, _ALIAS), (target.ip, _IP), (target.database, _DATABASE)):
        if value and not shape.fullmatch(value):
            return value
    return ""


def login_argv(target: Target) -> List[str]:
    if target.alias:
        return ["--alias", target.alias] + (["--database", target.database] if target.database else [])
    return ["--ip", target.ip, "--database", target.database]


def _first(pattern: "re.Pattern[str]", lines: Sequence[str]) -> Optional[int]:
    hit = next((m for m in (pattern.search(line) for line in lines) if m), None)
    return int(hit.group(1)) if hit else None


def watermark(lines: Sequence[str]) -> List[str]:
    """环境档案摘要里的连接水位一行(全部连接数、占可用上限多少、采样口径);摘要里没有连接汇总时为空。"""
    totals = next((m for m in (_TOTALS.match(line) for line in lines) if m), None)
    if totals is None:
        return []
    total = int(totals.group("total"))
    behavior = [line for line in lines if line.startswith(_BEHAVIOR)]
    usable = _first(_HINTED_LIMIT, lines) or _first(_USABLE_LIMIT, behavior)
    max_conn = _first(_MAX_CONNECTIONS, behavior)
    if usable:
        text = USAGE % (total, usable, 100.0 * total / usable)
    elif max_conn:
        text = USAGE_MAX % (total, max_conn, 100.0 * total / max_conn)
    else:
        text = USAGE_UNKNOWN % total
    return [WATERMARK % (totals.group("label"), text)]


def compact(stdout: str, handle: str) -> str:
    """登录输出只留「# 已登录」到「会话已写入」之前那一段,加连接水位、知识库各一行和看完整信息的命令。"""
    lines = stdout.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == "# 已登录"), 0)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith(_STOP)), len(lines))
    head = "\n".join(lines[start:end]).rstrip()
    kb = [line for line in lines[end:] if line.startswith(_KB_LINE)]
    return "\n\n".join([head, *watermark(lines[end:]), *kb, STATUS_HINT % handle]) + "\n\n"


def _one(script: str, target: Target, run: Callable, timeout: float):
    return run([sys.executable, script, *login_argv(target)], capture_output=True, text=True, timeout=timeout,
               env=dict(os.environ))


def _names(aliases: Sequence[Any]) -> str:
    return "、".join(a.name for a in aliases) or "（部署时没有登记任何别名）"


def login(target: Target, script: str, *, aliases: Sequence[Any], run: Callable = subprocess.run,
          timeout: float = LOGIN_TIMEOUT_S) -> Login:
    """按目标登录;别名没登记或没指明目标时按默认实例登录。返回句柄与要打在首诊输出前面的登录段。"""
    bad = _bad(target)
    if bad:
        return Login(error=BAD_TARGET % bad, code=2)
    default = default_alias(aliases)
    note, first = "", target
    if not (target.alias or target.ip):
        if default is None:
            return Login(error=NO_DEFAULT % ("问题里没指明实例，部署时也没有标默认实例。", _names(aliases)), code=2)
        first = Target(default.name, "", target.database)
        note = NOTE_UNNAMED % (default.name, default.ip, target.database or default.database)
    elif target.ip and not target.database:
        return Login(error="没能登录：按实例 IP 登录要同时给库名（`--ip <实例IP> --database <库名>`）。", code=2)
    try:
        proc = _one(script, first, run, timeout)
        if (proc.returncode == 2 and first.alias and not note and default is not None
                and default.name != first.alias and str(proc.stderr or "").startswith(_UNKNOWN)):
            note = NOTE_FALLBACK % (first.alias, default.name, default.ip, target.database or default.database)
            proc = _one(script, Target(default.name, "", target.database), run, timeout)
    except subprocess.TimeoutExpired:
        return Login(error=TIMEOUT % int(timeout), code=2)
    except OSError as exc:
        return Login(error="没能登录：%s" % exc, code=2)
    found = HANDLE.search(proc.stdout or "")
    if proc.returncode != 0 or not found:
        text = "\n".join(t.strip() for t in (proc.stdout or "", proc.stderr or "") if t and t.strip())
        if str(proc.stderr or "").startswith(_UNKNOWN):
            text = NO_DEFAULT % ("别名「%s」没有登记，部署时也没有标默认实例。" % first.alias, _names(aliases))
        return Login(error=text or "没能登录（login.py 退出码 %d）" % proc.returncode, code=proc.returncode or 2)
    banner = compact(proc.stdout, found.group(1))
    return Login(found.group(1), (note + "\n\n" if note else "") + banner, note)


def select(handle: str) -> None:
    """本进程与子进程(record、plan-branch)都用这个句柄;与 common.cli.apply_session_arg 同一做法。"""
    from .. import session
    session.use(handle)
    os.environ[session.ENV_HANDLE] = handle
