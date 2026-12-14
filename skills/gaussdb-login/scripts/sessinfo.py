"""登录时取一次、之后 `--status` 直接回答的基本信息:数据库版本、登录账号、主备、取数的库(v1.5.9)。

**为什么要有(2026-12-03 现场):** 用户问「请确认当前数据库会话状态,并显示数据库版本和当前角色」,登录结果里
没有版本和账号,模型就去 grep 技能源码、读白名单文档,十几轮后用一个不存在的对象名触发报错才带出 current_user,
耗时好几分钟。基本信息登录时顺手取齐、写进会话,`login.py --status` 直接读 —— 一两步答完,不再查库。

取数全部复用已登记的白名单脚本,**不新增白名单**:
  · 版本:`sqltune.version` / `proctune.db_version`(都是 SELECT version(),一条取不到试另一条);
  · 账号:api 模式取自登录库名核对已经跑过的 `procinfo.locate_context`(current_user);gsql 模式是配置里的用户;
  · 主备:登录时已有的 `health.overview`(pg_is_in_recovery)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
import time
from typing import List, NamedTuple

from common import access, session

VERSION_SCRIPTS = ("sqltune.version", "proctune.db_version")
_PAREN = re.compile(r"\(([^()]*(?:GaussDB|openGauss|MogDB)[^()]*)\)", re.I)
_VERSION_MAX = 80
_STAMP = "%Y-%m-%d %H:%M:%S"


class Facts(NamedTuple):
    # NamedTuple 而不是 dataclass:测试按文件路径加载 login.py、不登记 sys.modules(同 login.DbCheck 的说明)
    version: str = ""
    account: str = ""
    role: str = ""
    exec_db: str = ""
    checked_at: str = ""


def short_version(raw: str) -> str:
    """version() 的长串 → 能直接给用户看的一段。

    'PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1 build 1a2b3c) compiled at … on x86_64…, 64-bit'
    → 'GaussDB Kernel 505.2.1 build 1a2b3c';括号里没有产品名的,截前 80 字。"""
    text = " ".join(str(raw or "").split())
    m = _PAREN.search(text)
    if m:
        return m.group(1).strip()
    return text[:_VERSION_MAX] + ("…" if len(text) > _VERSION_MAX else "")


def probe_version(conn) -> str:
    """登录时取一次版本。取不到写「取不到(原因)」,不挡登录、不猜。"""
    last = ""
    for script in VERSION_SCRIPTS:
        try:
            rows = access.runner_for(conn).run(script)
        except Exception as exc:                      # noqa: BLE001 —— 取不到就说取不到
            last = str(exc).splitlines()[0][:80] if str(exc) else type(exc).__name__
            continue
        raw = str((rows or [{}])[0].get("version") or "").strip()
        if raw:
            return short_version(raw)
        last = "%s 没返回版本" % script
    return "取不到（%s）" % last if last else "取不到"


def now() -> str:
    return time.strftime(_STAMP)


def rows(facts: Facts) -> List[List[str]]:
    """登录表格与 --status 里的两行(版本、账号)。主备、库名各自已有一行。"""
    return [["数据库版本", facts.version or "未取"], ["登录账号", facts.account or "未取"]]


def save(handle: str, facts: Facts) -> None:
    """写进会话的 .info;写不进去(只读盘)不挡登录 —— --status 那时如实说「登录时没有记下」。"""
    try:
        session.save_info(handle, facts._asdict())
    except OSError:
        pass


def load(handle: str) -> Facts:
    info = session.read_info(handle)
    return Facts(**{k: info.get(k, "") for k in Facts._fields})


def status_table(facts: Facts) -> str:
    """--status 的基本信息一节。没记下(旧版登录 / --no-verify / 写不进去)就明说,不去查库。"""
    if not (facts.version or facts.account or facts.role):
        return ("\n登录时没有记下数据库版本、登录账号与主备（旧版本登录的会话，或登录时用了 --no-verify）。"
                "要看这些，重新运行 gaussdb-login 登录。\n")
    out = "\n| 项 | 值 |\n|---|---|\n"
    for k, v in rows(facts) + [["主备", facts.role or "未探测"], ["取数的库", facts.exec_db or "—"]]:
        out += "| %s | %s |\n" % (k, str(v).replace("|", "\\|"))
    return out + ("\n以上是登录时（%s）取到的，没有重新查库；主备切换或版本升级后要最新的，重新登录即可。\n"
                  % (facts.checked_at or "时间未记"))
