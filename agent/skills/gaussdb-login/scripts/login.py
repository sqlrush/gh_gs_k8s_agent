#!/usr/bin/env python3
"""建立本次会话要连的数据库 —— 其余 skill 的取数入口。

配置的首行 `connection_mode` 决定走哪条路：

    gsql  直连。db_connections 下按应用分组，逐条列出来让用户挑。
    api   走 GRMP 中间件。连接不是预先配好的，而是登录时按用户给的
          目标库现场构造 —— 所以要问用户连哪个库。

选定之后写进会话文件（common/session.py），其余 skill 不带 `-c` 时从那里取。

**只读**：本 skill 不改配置、不存口令、不建库。它做的唯一「写」是那个会话
文件，内容是「当前连哪个库」，不含任何凭据。
"""
from __future__ import annotations

import argparse
import re
import pathlib
import sys
from dataclasses import replace
from typing import List, NamedTuple, Optional, Tuple

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import render  # noqa: E402
from wlview import by_skill as _by_skill, whitelist_summary as _whitelist_summary  # noqa: E402
import sessinfo  # noqa: E402
from common import access, compat, config, dbclock, env_profile, session  # noqa: E402
from common.config import MODE_API, MODE_GSQL, ConfigError, Connection  # noqa: E402
from common.env_profile.standby_map import alias_context  # noqa: E402
from common.env_profile.tables import fetched_database  # noqa: E402
from common.credential import secret_for  # noqa: E402
from common.db import Database  # noqa: E402
from common.grmp import proxy as grmp_proxy  # noqa: E402
from common.grmp import routing  # noqa: E402
from common.grmp import stale  # noqa: E402
from common.version import package_version  # noqa: E402


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


# --- gsql：从配置里挑一条 -----------------------------------------------------

def _candidates() -> List[Connection]:
    return sorted(config.load(), key=lambda c: (c.app, c.name))


def _render_menu(conns: List[Connection]) -> str:
    rows = []
    for i, c in enumerate(conns, 1):
        target = "%s:%s/%s" % (c.host, c.port, c.database)
        rows.append([str(i), c.app or "—", c.name, c.type, target,
                     c.user, c.driver])
    return render.table(["#", "应用", "连接名", "类型", "目标", "用户", "驱动"],
                        rows)


def _pick(conns: List[Connection], app: Optional[str],
          name: Optional[str]) -> Optional[Connection]:
    """按 --app / --conn 缩小范围。唯一命中才返回，否则 None（交给上层列菜单）。"""
    hits = [c for c in conns
            if (not app or c.app == app) and (not name or c.name == name)]
    return hits[0] if len(hits) == 1 else None


# --- api：现场构造一条 --------------------------------------------------------

_SAFE_NAME_RE = re.compile(r"[^a-z0-9_-]+")


def _safe_name(raw: str) -> str:
    """把用户给的目标标识派生成一个合法连接名。

    dataIp 常常是 `192.0.2.10` 这种带点的值，而连接名规则不许有点 ——
    **不能为此放松规则**：同一个名字还用来拼凭据文件名
    `credentials/<name>.enc`，放开点和斜杠等于给路径穿越开口子。
    所以派生一个安全名字，原值原样留在 data_ip 里发给中间件。
    """
    slug = _SAFE_NAME_RE.sub("-", raw.strip().lower()).strip("-")
    if not slug:
        raise ConfigError("目标标识 %r 里没有可用字符，无法派生连接名" % raw)
    return slug if slug[0].isalnum() else "api-" + slug


def _api_connection(ip: str, database: str, endpoint) -> Connection:
    """按用户给的「实例 IP + 数据库名」构造一条走中间件的连接。

    **IP 进 data_ip，库名进 database。** 接口一的报文里只有 `dataIp` 一个
    定位字段（接口文档写明是单 IP，不接受逗号/空格分隔的多值），没有库名的
    位置 —— 所以中间件是按 IP 找到实例，库名不参与路由。

    库名仍然必须收：它决定后续取数落在哪个库上，也要写进报告的抬头，
    否则一份诊断报告事后分不清是同一实例上的哪个库。

    **一个待本行确认的点**：若同一实例上有多个库、而白名单按库区分，
    仅凭 dataIp 拿到的清单可能不对。协议没给库名的位置，这条要问开发。
    """
    return Connection(
        name="%s-%s" % (_safe_name(ip), _safe_name(database)),
        type="gaussdb", host=endpoint.resolve_host(), port=endpoint.port,
        database=database, user="grmp", driver="grmp",
        data_ip=ip, app="api",
    )


def _find_alias(name: str):
    """别名不分大小写。"""
    want = name.strip().lower()
    return next((a for a in config.instance_aliases() if a.name.lower() == want), None)


# 用户没指明实例(v1.7.3 rc10):单轮作答没人回答「连哪个」,看到「本对话未登录」就停下来问用户,整题就挂了。
# 清单里说明带「默认」的(只有一个别名时就是它)直接登录往下查,回答里写明用的是哪个;没有默认又分不出来才问。
DEFAULT_MARK = "默认"


def _default_alias(aliases):
    """说明里标「默认」的第一个别名;只登记了一个别名时就是它;都没有返回 None。"""
    marked = next((a for a in aliases if DEFAULT_MARK in (a.note or "")), None)
    return marked or (aliases[0] if len(aliases) == 1 else None)


def _unnamed_pick(aliases) -> str:
    """用户没指明实例时怎么办的那一句。"""
    default = _default_alias(aliases)
    if default is None:
        return "用户没指明实例、清单里又没有标默认的，才问用户要连哪个。"
    return ("用户没指明实例时，直接用 `--alias %s` 登录默认实例往下查，回答里写一句用的是哪个实例；"
            "不要停下来问用户选哪个。" % default.name)


def _render_aliases(aliases, errors) -> str:
    """--list 的 api 部分。**不列实例 IP**:红线只放行用户自己给的、或已连上的实例 IP,
    别名清单里的 IP 两者都不是;登录时 --alias 在脚本里换成 IP,模型不需要看到它。"""
    if aliases:
        out = "部署时登记的实例别名（%d 个）：\n\n" % len(aliases)
        out += render.table(["别名", "库名", "说明"], [[a.name, a.database, a.note or "—"] for a in aliases])
        out += ("\n\n用户说的是清单里的别名时，用 `--alias <别名>` 登录；"
                "不在清单里的库，照样用 `--ip <实例IP> --database <库名>`。")
        out += "\n" + _unnamed_pick(aliases)
    else:
        out = ("api 模式没有预置的连接清单（部署时也没有登记实例别名）—— 目标由你指定。\n"
               "用 `--ip <实例IP> --database <库名>` 登录。")
    if errors:
        out += ("\n\n> ⚠ 部署时登记的别名里有 %d 项写法不对，没有生效（请运维修正：容器版在 agent-config 的 "
                "GRMP_INSTANCE_ALIASES，非容器版在 config.yaml 的 instance_aliases）：\n" % len(errors)) \
            + "".join("> - %s\n" % e for e in errors)
    return out


# --- 连通性验证 ---------------------------------------------------------------

def _verify(conn: Connection) -> tuple:
    """真连一次，返回 (是否成功, 说明)。

    **登录必须验连通性。** 只把选择记下来的话，失败会推迟到下一个 skill
    取数时才发生，那时用户已经在问别的问题了，错误看起来像是那个 skill 坏了。

    两条路验的东西不同，刻意不统一：
      api  调接口一取命令清单 —— 一次验掉端点可达、令牌有效、dataIp 被受理，
           且不依赖任何一条具体脚本是否注册过。
      gsql 直接连库跑 SELECT 1 —— 验的是 host/port/口令，同样不经过 registry。
           拿某条注册脚本去验的话，脚本没注册会被报成「连不上」。
    """
    if conn.driver == "grmp":
        try:
            runner = access.runner_for(conn)
        except Exception as exc:
            return False, "建立取数通道失败：%s" % exc
        try:
            ops = runner.client.list_operations()
        except Exception as exc:
            # 接口一同时回答两件事：这个库在不在（中间件按 dataIp 查实例），
            # 以及它能跑哪些脚本。查不到实例时中间件自己会说
            # 「通过dataIp查询不到对应高斯实例信息」—— 原样带出来，
            # 不要包装成「连接失败」，那会让人去查网络和令牌。
            return False, ("调用中间件接口一失败：%s\n"
                           "常见原因：库名（dataIp）不被受理、令牌未设置或"
                           "过期、端点不通。" % exc)
        if not ops:
            # 白名单不配在目标库上:中间件按实例属性(部署形态、内核版本、地域等)从 script_config 里挑出匹配的脚本返回。
            # 我方 DML 登记的是集中式(cluster_deployment_mode = 'centralization')。2026-11-08 本行批量登录 92 个库,
            # 90 个有清单、2 个是空的 —— 原先这里说「先把脚本灌进去」,本行指出不对:脚本都在,是这个实例匹配不上。
            return False, ("中间件对这个实例返回的脚本清单为空，任何 skill 都取不到数。"
                           "脚本清单由中间件按实例属性（部署形态、内核版本等）匹配后返回，我方白名单登记的是集中式实例；"
                           "同一套白名单其他实例能取到、这个实例取不到，多半是它的属性（例如是分布式实例）与脚本登记的不匹配。"
                           "请中间件团队核对这个实例的属性与脚本配置的匹配规则。")
        return True, "中间件应答正常，白名单 %d 条脚本" % len(ops)
    return _verify_direct(conn)


def whitelist(conn: Connection) -> List[str]:
    """这个库能跑哪些脚本。api 模式下这是登录要回答的第二个问题。"""
    ops = access.runner_for(conn).client.list_operations()
    return sorted(str(d.get("cmd_name", "")) for d in ops if d.get("cmd_name"))


def _verify_direct(conn: Connection) -> tuple:

    try:
        db = Database.open(conn, secret_for(conn), read_only=True)
    except Exception as exc:
        return False, "连库失败：%s" % exc
    try:
        db.query("SELECT 1")
        # 版本不再塞进「验证」一栏:与 api 模式一样单列一行「数据库版本」(sessinfo.probe_version,v1.5.9)
        return True, "连接正常"
    except Exception as exc:
        return False, "连上了但查询失败：%s" % exc
    finally:
        db.close()


# --- api 模式:库名核对 --------------------------------------------------------

# 已随白名单下发的「当前库 / 当前账号 / 实例上的库清单」脚本(过程找不到时的排查用),两份 SQL 同体。
# 复用它而不新加一条:新脚本要本行重新导入白名单才生效。
DB_SCRIPTS = ("procinfo.locate_context", "proctune.locate_context")


class DbCheck(NamedTuple):
    # NamedTuple 而不是 dataclass:测试按文件路径加载本脚本、不登记 sys.modules,dataclass 会在那里找模块而失败
    # ok / case(只差大小写)/ routed(实例上有这个库,但中间件连的是另一个)/ unlisted(实例库清单里没有)/ unknown(核不了)
    status: str
    actual: str = ""
    databases: Tuple[str, ...] = ()
    note: str = ""
    target: str = ""                  # routed 时:实例库清单里的写法(大小写以清单为准)
    user: str = ""                    # 同一条脚本带回的 current_user —— 登录表格的「登录账号」(v1.5.9)


def _check_database(conn: Connection) -> DbCheck:
    """中间件按 dataIp 实际连的是哪个库,和用户给的库名对一下。

    **为什么要核:** api 模式下库名不发给中间件(报文只有 dataIp / id / param,一个 dataIp 只对一个库),
    写错了不会报错,只会变成报告抬头与大盘上的错误标签,还把同一个库的历史劈成两份(2026-10-14 抓到)。
    核不了(脚本没登记、查不动)时返回 unknown,由调用方如实写「未核实」,不猜。

    **库名核对不再拦登录(2026-11-06 本行):** 中间件对各实例都固定连 postgres,用户填业务库名一律对不上,
    原先「不一致就拦」让 api 模式谁都登不上。用户填的库名是「要诊断哪个库」,不是「连哪个库」—— 会话按它登记,
    取数库另记。实例库清单里有这个名字是 routed;没有(多半写错,也可能清单取得不全)是 unlisted,同样登录,
    由调用方把库清单摆给用户确认名字 —— 本行要求库名限制全部放开(v1.4.9),写错的代价是报告抬头跟着错,不再是登不上。
    """
    last = ""
    for script in DB_SCRIPTS:
        try:
            rows = access.runner_for(conn).run(script)
        except Exception as exc:                      # noqa: BLE001 —— 核不了就说核不了,不挡登录
            last = "%s:%s" % (script, str(exc).splitlines()[0][:80] if str(exc) else type(exc).__name__)
            continue
        actual = str((rows or [{}])[0].get("db") or "").strip()
        if not actual:
            last = "%s 没返回库名" % script
            continue
        dbs = tuple(x.strip() for x in str(rows[0].get("databases") or "").split(",") if x.strip())
        usr = str(rows[0].get("usr") or "").strip()
        if actual == conn.database:
            return DbCheck("ok", actual, dbs, user=usr)
        if actual.lower() == conn.database.lower():
            return DbCheck("case", actual, dbs, user=usr)
        listed = next((d for d in dbs if d.lower() == conn.database.lower()), "")
        if listed:
            return DbCheck("routed", actual, dbs, target=listed, user=usr)
        return DbCheck("unlisted", actual, dbs, user=usr)
    return DbCheck("unknown", note=last)


class RouteCheck(NamedTuple):
    ok: bool
    note: str = ""                                   # 没切过去的原因 / 切过去后的提醒
    pending: Tuple[str, ...] = ()                    # 我们划为业务库类、但本行白名单里还没带 dbName 的脚本
    compat: str = ""                                 # 探针顺带取的业务库兼容模式(v1.5.1;旧探针没有这一列 → 空 = 未知)
    lctn: str = ""                                   # 业务库的 lower_case_table_names(M 库表名大小写规则)


def _try_route(conn: Connection, target: str) -> RouteCheck:
    """中间件能不能按 dbName 切到 target(2026-11-11 本行切库方案,common/grmp/routing.py)。

    用探针 login.current_db(appbusiness,SELECT current_database())带 dbName 跑一次,回来的库名等于 target 才算切过去。
    没登记探针、探针没声明 dbName、调用报错、回来的还是 postgres,都如实说原因 —— 登录照常,只是不切库。
    """
    trial = replace(conn, database=target, route_db=target)
    try:
        runner = access.runner_for(trial)
        client = getattr(runner, "client", None)
        if client is None:
            return RouteCheck(False, "直连模式不经中间件,不需要切库")
        if not client.registered(routing.PROBE):
            return RouteCheck(False, "本行白名单里还没有探针 %s(本版增量白名单未导入)" % routing.PROBE)
        if not client.declares(routing.PROBE, routing.PARAM):
            return RouteCheck(False, "本行白名单里探针 %s 没有声明 dbName(本版增量白名单未按本版导入,或中间件还不支持切库)"
                              % routing.PROBE)
        rows = runner.run(routing.PROBE)
    except Exception as exc:                          # noqa: BLE001 —— 切不过去就说切不过去,不挡登录
        first = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
        return RouteCheck(False, "切库调用失败:%s(库不存在、执行账号没有该库的连接权限,或中间件不支持切库)" % first)
    got = str((rows or [{}])[0].get("db") or "").strip()
    if got.lower() != target.lower():
        return RouteCheck(False, "中间件没有按 dbName 切库(带上「%s」后仍连「%s」)" % (target, got or "未知"))
    pending = tuple(sorted(n for n in routing.BUSINESS_DB_SCRIPTS
                           if n != routing.PROBE and client.registered(n) and not client.declares(n, routing.PARAM)))
    row = (rows or [{}])[0]
    return RouteCheck(True, pending=pending, compat=compat.normalize(row.get("compat")),
                      lctn=compat.normalize_lctn(row.get("lctn")))


def _detect_compat_direct(conn: Connection) -> Connection:
    """直连模式:同一条探针直接跑一次取兼容模式。取不到(旧白名单 / 权限 / 任何错误)就保持未知,不挡登录。"""
    try:
        rows = access.runner_for(conn).run(routing.PROBE)
    except Exception:                                 # noqa: BLE001 —— 只影响写法提示,不影响登录
        return conn
    row = (rows or [{}])[0]
    mode = compat.normalize(row.get("compat"))
    return replace(conn, compat=mode, lctn=compat.normalize_lctn(row.get("lctn"))) if mode else conn


def _compat_cell(conn: Connection) -> str:
    """登录输出「兼容模式」一行。模型按它写 SQL(AGENTS.md「数据库连接规则」第 5 条)。"""
    if compat.mode_of(conn):
        return compat.label(conn)
    return "未知（本版白名单增量未导入，探针取不到；按 A 兼容处理）"


def _direct_cell(target: str, pg: str, rc: RouteCheck) -> str:
    cell = ("已切到业务库「%s」：表、索引、执行计划、统计信息、存储过程在「%s」上取；"
            "SQL 执行历史、WDR 快照与实例级视图仍在「%s」上取" % (target, target, pg or "postgres"))
    if rc.pending:
        cell += ("。**本行白名单里还有 %d 条该切库的脚本没带 dbName**（如 %s），它们仍在「%s」上执行 —— 请白名单团队按本版增量导入"
                 % (len(rc.pending), "、".join(rc.pending[:3]), pg or "postgres"))
    return cell


def _unlisted_cell(conn: Connection, chk: DbCheck) -> str:
    others = "、".join(chk.databases) if chk.databases else "（没取到）"
    return (f"**实例库清单里没有「{conn.database}」**（实例上的库：{others}），本次按「{conn.database}」登记，"
            f"实际取数库为「{chk.actual}」。若把业务显示名填进了 --database，请按用户明确给出的物理库名重新登录，"
            "再核对该库中的查询对象。若这就是用户指定的目标库，或用户尚未给出物理库名，请用户确认库名。")


def _routed_cell(chk: DbCheck) -> str:
    return ("目标库「%s」在实例上存在；中间件按实例 IP 固定连库「%s」，取数都在「%s」上执行"
            % (chk.target, chk.actual, chk.actual))


ROUTED_NOTE = (
    "\n> **要诊断的库（%(target)s）与取数的库（%(exec)s）不同**：中间件按实例 IP 固定连「%(exec)s」，不按库名切换，"
    "这不是权限或 search_path 的问题，也不需要改数据库。告诉用户：\n"
    "> - 会话、锁等待、等待事件、慢 SQL / Top SQL、WDR 是整个实例的数据，照常可用；"
    "目前没有按库筛选，结果里可能有实例上其他库的会话与 SQL，引用时看清是不是「%(target)s」的。\n"
    "> - 表、索引、执行计划、存储过程这类对象属于各自的库，取数时只能看到「%(exec)s」里的：对「%(target)s」的表做膨胀分析、"
    "对「%(target)s」的 SQL 现取执行计划会找不到对象。遇到时如实说明是这个原因，不要让用户去改 search_path 或授权。\n"
)


DIRECT_NOTE = (
    "\n> **已切到业务库「%(target)s」**：表、索引、执行计划、统计信息、存储过程都在「%(target)s」上取。"
    "会话、锁等待、等待事件、慢 SQL / Top SQL、WDR 是整个实例的数据，结果里可能有实例上其他库的会话与 SQL，"
    "引用时看清是不是「%(target)s」的。\n"
)

# 没切到业务库、也不是「要诊断的库与取数的库不同」(登录时没给业务库)时补的说明。11-11 测试环境实测:
# 只看到「数据库 postgres」,模型会以为 Top SQL 只含 postgres 库的语句、建议「按业务库重新登录再看 Top SQL」
INSTANCE_NOTE = (
    "\n> **取数在实例的「%(db)s」库上**：会话、锁等待、等待事件、慢 SQL / Top SQL、WDR 是整个实例的数据，"
    "实例上所有库的会话与 SQL 都在里面，看这些不用指定业务库。表、索引、执行计划、统计信息、存储过程属于各自的库："
    "要看某个业务库的，登录时带 `--database <业务库>`。\n"
)


# --- 输出 ---------------------------------------------------------------------

ROLE_SCRIPT = "health.overview"     # 已注册脚本里带 pg_is_in_recovery() 的那条,不必新加白名单
STANDBY_NOTE = (
    "\n> ⚠ 这是**备机**：`dbe_perf.statement_history` 是 unlogged 表，备机上读不到。"
    "sqlfetch / sqltune / sqlreview / proctune 取 SQL 文本时会退到 `dbe_perf.statement`"
    "（归一化文本，参数值是占位符）；要真实参数值请用**主库 IP** 重新登录。\n"
)


def _probe_role(conn: Connection) -> str:
    """登录时顺手看一眼主备，只提示不阻断。

    备机上 unlogged 表读不到，四个取 SQL 文本的 skill 会报错降级——现场为这个 HTTP 400
    追了两天参数名。登录时就把「这是备机」说出来，比事后翻日志便宜得多。
    脚本没注册、版本没这列、查不动：如实写「未探测」，不猜。
    """
    try:
        rows = access.runner_for(conn).run(ROLE_SCRIPT)
    except Exception as exc:
        return "未探测（%s）" % str(exc).splitlines()[0][:80]
    if not rows or "in_recovery" not in rows[0]:
        return "未探测（%s 没有 in_recovery 列）" % ROLE_SCRIPT
    raw = str(rows[0].get("in_recovery", "")).strip().lower()
    if raw in ("t", "true", "1", "yes", "on"):
        return "备机（in_recovery=true）"
    return "主库（in_recovery=false）"


def _handle_banner(handle: str, conn: Connection) -> str:
    """数据库命令需要本次句柄，本地知识检索有独立参数。"""
    return (
        "**会话句柄：`%s`**（%s / %s）\n\n"
        "本对话的数据库命令带 `--session %s`（或环境变量 `GSDB_SESSION=%s`），换一个对话要重新登录。"
        "本地知识库用 `kb.py show <条目编号>` 或 `kb.py query --q <问题>`，这两条命令无需会话参数。\n\n"
        % (handle, session.target_of(conn), conn.database, handle, handle))


def _whitelist_note(conn: Connection, names: List[str], body: Optional["stale.Finding"] = None) -> str:
    """登录时就看得出的白名单没对齐(v1.5.9):本版要用、清单里却没有的脚本;切到业务库时顺手认出的旧正文(body,
    见 _probe_body);之前在这个实例上取数时认出的旧版本脚本。

    清单接口只回脚本名、不回正文;健康检查、部署自检认出过的按实例记在本机(common/grmp/stale.remember),
    登录读出来提醒 —— 不用等到再跑一次健康检查才发现。没有问题返回空串(不出这一行)。"""
    missing: List[str] = []
    try:
        from selfcheck import used_names          # 「本版要用哪些」与部署自检同一个口径
        from common.grmp.registry import Registry
        missing = sorted(used_names(Registry()) - set(names))
    except Exception:                             # noqa: BLE001 —— 本地脚本定义读不到:只看之前记下的
        missing = []
    found = [stale.missing_finding(n) for n in missing]
    now = [body] if body is not None else []
    skip = set(missing) | {f.script for f in now}
    old = [f for f in stale.recall(session.target_of(conn)) if f.script not in skip]
    if not found and not now and not old:
        return ""
    parts = [";".join(stale.describe(f) for f in found)] if found else []
    for f in now:
        more = stale.siblings(f)
        parts.append("登录时核对发现:%s%s" % (stale.describe(f), (
            "(同一份增量还更新了另外 %d 条脚本,多半也没导)" % more) if more else ""))
    if old:
        when = "、".join(sorted({f.seen_at for f in old if f.seen_at})) or "之前"
        parts.append("%s 取数时发现:%s" % (when, ";".join(stale.describe(f) for f in old)))
    return "**没对齐**:%s。%s" % ("。".join(parts), stale.fix(found + now + old))


# 只是登录那一刻的值:会话复用时拿它当「现在」换算,时段会整段偏向过去(起点晚于库此刻的拦截挡不住这个方向)。
# 标签写明「登录时」;换算时段以首诊每次运行按库钟重算的此刻为准(见 gaussdb-diagnose SKILL.md 的时间指引)
DB_CLOCK_ROW = "登录时数据库时间"
DB_CLOCK_VALUE = "%s（库时区%s）"


def _db_clock_rows(profile: Optional["env_profile.EnvProfile"]) -> List[List[str]]:
    """登录表格里的「登录时数据库时间」(1.7.2 rc7):按建档时测得的库钟偏移推算的库钟点,让模型知道库钟与容器的 date
    差多少 —— 容器的 date 常与库差几个小时,拿它换算时段会取到错的时段。档案里没有测得的偏移时不出这一行(不拿本机时间冒充)。"""
    if profile is None:
        return []
    try:
        at, basis = dbclock.db_now(profile)
    except (TypeError, ValueError, OverflowError):      # 档案里的偏移形状不对:当作取不到
        return []
    if basis != dbclock.LABEL_DB:
        return []
    zone = str(getattr(profile.version_layer, "db_timezone", "") or "").strip()
    return [[DB_CLOCK_ROW, DB_CLOCK_VALUE % (at.strftime(dbclock.TEXT_FORMAT), (" " + zone) if zone else "")]]


def _describe(conn: Connection, note: str, path, role: str = "", handle: str = "",
              db_note: str = "", facts: Optional["sessinfo.Facts"] = None,
              names: Optional[List[str]] = None, wl_note: str = "",
              profile: Optional["env_profile.EnvProfile"] = None,
              profile_cached: bool = False) -> str:
    # 数据库版本、登录账号两种模式同样的两行(v1.5.9,2026-12-03 现场:问版本 / 账号时模型没处取,翻了十几轮源码)
    basics = sessinfo.rows(facts or sessinfo.Facts()) + _db_clock_rows(profile)
    priv_rows = (
        [["账号权限", profile.version_layer.privs.brief_label()]]
        if profile is not None and profile.version_layer.privs.rolname
        else []
    )
    out = "# 已登录\n\n"
    if handle:
        out += _handle_banner(handle, conn)
    if conn.driver == "grmp":
        out += render.table(
        ["项", "值"],
        [["模式", "api（GRMP 中间件）"],
         ["技能包", package_version() or "未知（技能目录里没有 common/VERSION，可能还是旧包）"],
         ["应用", conn.app or "—"],         
         ["实例 IP（dataIp）", conn.data_ip],
         # 取数库不是目标库时分两行写明:本行 11-08 批量登录后以为「登录成功」= 业务库连上了(实际全在 postgres 上取数)
         *([["要诊断的库", "%s（未直连）" % conn.database],
            ["实际连接", "实例 %s 的 %s 库（所有取数都在这里执行）" % (conn.data_ip, conn.exec_database)]]
           if conn.exec_database else
           [["要诊断的库", "%s（已直连：中间件按 dbName 切库）" % conn.database]] if conn.route_db else
           [["数据库", conn.database]]),
         *([["兼容模式", _compat_cell(conn)]] if conn.route_db else []),
         *([["库名核对", db_note]] if db_note else []),
         ["验证", note],
         *([["白名单", wl_note]] if wl_note else []),
         ["主备", role or "未探测"],
         *basics,
         *priv_rows])
    else:
         out += render.table(
        ["项", "值"],
        [["模式", "gsql（直连）"],
         ["技能包", package_version() or "未知（技能目录里没有 common/VERSION，可能还是旧包）"],
         ["应用", conn.app or "—"],
         ["连接名",  conn.name]  ,
         ["目标", "%s:%s/%s" % (conn.host, conn.port, conn.database)],
         *([["兼容模式", compat.label(conn)]] if compat.mode_of(conn) else []),
         ["驱动", conn.driver],
         ["验证", note],
         ["主备", role or "未探测"],
         *basics,
         *priv_rows])
   
    if conn.exec_database:
        out += ROUTED_NOTE % {"target": conn.database, "exec": conn.exec_database}
    elif conn.route_db:
        out += DIRECT_NOTE % {"target": conn.route_db}
    elif conn.driver == "grmp":
        out += INSTANCE_NOTE % {"db": conn.database or routing.POSTGRES}
    if role.startswith("备机"):
        out += STANDBY_NOTE
    out += "\n会话已写入 `%s`。\n\n" % path

    if conn.driver == "grmp":
        # 白名单决定了这个库上**哪些 skill 真的能用** —— 现场环境里各库注册的
        # 脚本可以不一样，不摆出来的话，某个 skill 报「脚本不存在」时才发现。
        try:
            names = whitelist(conn) if names is None else names
            out += "## 这个库的 SQL 白名单（%d 条）\n\n" % len(names)
            if wl_note:
                out += _by_skill(names)
            else:
                out += _whitelist_summary(names) + "\n"
            out += ("\n> 只有清单里的脚本能执行。某个 skill 需要的脚本没注册时，"
                    "它会报「脚本 xxx 不存在」——那是发布问题，不是 skill 坏了。\n")
        except Exception as exc:
            out += "> 白名单取不到：%s\n" % exc

    if handle:
        out += ("\n后续 skill 带 `--session %s` 就用这条连接；不带句柄会被当作未登录拒绝。"
                "gsql 模式下仍可用 `-c <连接名>` 临时换库。\n" % handle)
    else:
        out += ("\n后续 13 个 skill **不带 `-c` 就会用这条连接**；要临时换一个，"
                "仍可显式传 `-c <连接名>`。\n")
    if conn.driver == "grmp":
        out += ("\n> 中间件模式下 hypopg 虚拟索引验证不可用（白名单模型没有"
                "跨语句持久会话）。sqltune 会改用代价推演给证据。\n")
    if profile is not None:
        out += env_profile.format_login_summary(profile, from_cache=profile_cached, database=fetched_database(conn),
                                                **alias_context(conn))
    return out + _kb_note()


def _kb_note() -> str:
    """知识库未接入时在登录输出里说一次;接上了不说(2026-12-01 v1.5.5 降噪 N3:诊断报告里不再逐份说)。
    判定与诊断时同一个(common/kbsection.kb_status,永不抛);旧技能包没有这个函数时不说。"""
    try:
        from common.kbsection import kb_status
    except ImportError:
        return ""
    attached, reason = kb_status()
    if attached:
        return ""
    # 2026-12-01 v1.5.5(试跑发现):原先写「回答里也不用提」,模型仍在调优回答末尾加了「本环境未接入知识库,
    # 以上不含规范 / 历史案例依据」—— 写明是给智能体的背景、点名不要写的话
    return ("\n> 知识库：未接入（%s）。这是给你的背景信息：诊断回答里不要提知识库"
            "（不写「未接入知识库」「不含规范 / 案例依据」「知识库中未找到相关内容」这类话），"
            "用户问起知识库时再如实说。\n" % reason)


# 认正文新旧的那一次取数最多等这么久(秒):中间件慢或卡住时宁可不认,不能拖住登录
BODY_PROBE_TIMEOUT = 5


def _probe_body(conn: Connection) -> Optional["stale.Finding"]:
    """切到业务库时顺手认一下白名单正文新旧(v1.5.9):跑一条 11-25 改过布尔列的业务库脚本、只取一行
    (common/grmp/stale.BODY_PROBE),布尔列取回 t / f / [B@… 就是旧正文。只在 api 模式、切到业务库时跑;
    短超时;没登记(由「缺的脚本」那条说)、查不动、认不出都返回 None —— 不挡登录、不猜。认出了按实例记下。"""
    if conn.driver != "grmp" or not conn.route_db:
        return None
    script, values, _col = stale.BODY_PROBE
    try:
        runner = access.runner_for(conn)
        client = getattr(runner, "client", None)
        if client is not None and hasattr(client, "cap_timeout"):
            client.cap_timeout(BODY_PROBE_TIMEOUT)
        if client is not None and not client.registered(script):
            return None
        found = stale.judge_body(runner.run(script, values))
    except Exception:                             # noqa: BLE001 —— 认不了就不认
        return None
    if found is not None:
        stale.remember(session.target_of(conn), [found])
    return found


def _whitelist_check(conn: Connection, no_verify: bool):
    """(白名单脚本名, 登录表格「白名单」一格)。只在中间件模式下做;清单取不到时名单给 None(表格下面照旧说取不到)。"""
    if conn.driver != "grmp" or no_verify:
        return None, ""
    try:
        names = whitelist(conn)
    except Exception:                             # noqa: BLE001 —— _describe 会再试一次并如实写取不到
        return None, ""
    return names, _whitelist_note(conn, names, _probe_body(conn))


def _facts(conn: Connection, role: str, account: str, no_verify: bool) -> "sessinfo.Facts":
    """登录这一刻的基本信息,写进会话给 --status 用。--no-verify 不查库:版本写「未取」,--status 会提示重新登录。"""
    if no_verify:
        return sessinfo.Facts(checked_at=sessinfo.now())
    return sessinfo.Facts(version=sessinfo.probe_version(conn), account=account, role=role,
                          exec_db=conn.route_db or conn.exec_database or conn.database,
                          checked_at=sessinfo.now())


_ENV_CORE_SCRIPTS = frozenset({"env.fingerprint", "env.version_probe", "login.account_privs"})


def _build_env_profile(
    conn: Connection,
    names: Optional[List[str]],
    no_verify: bool,
    force_refresh: bool,
) -> Tuple[Optional["env_profile.EnvProfile"], bool]:
    """登录成功后并发建档或按指纹复用本地缓存;任意失败不阻断登录。"""
    if no_verify:
        return None, False
    if conn.driver == "grmp" and names is not None and not (set(names) & _ENV_CORE_SCRIPTS):
        return None, False
    try:
        runner = access.runner_for(conn)
        return env_profile.build_or_reuse_profile(runner, conn, force_refresh=force_refresh)
    except Exception as exc:                      # noqa: BLE001 —— 环境建档降级不阻断登录,但显式告警
        print("warn: 环境建档降级跳过(%s)" % exc, file=sys.stderr)
        return None, False


def _status(handle: str) -> int:
    """只看本对话的会话。不带句柄就是未登录——沙箱里别人的会话一个字不提(2026-09-11 本行反馈的越权)。"""
    import time
    handle = handle or session.selected() or ""
    if not handle:
        print("本对话未登录。运行 gaussdb-login 选一个数据库；登录后每条命令带上它输出的 `--session <句柄>`。")
        aliases = config.instance_aliases()
        if aliases:
            print(_unnamed_pick(aliases))
        return 0
    info = next((s for s in session.list_sessions() if s.handle == handle), None)
    if info is None:
        print("会话句柄 %s 不存在或已过期。重新运行 gaussdb-login 登录。" % handle)
        return 2
    print(render.table(["句柄", "应用", "目标", "数据库", "最后使用"],
                       [[info.handle, info.conn.app or "—", session.target_of(info.conn), info.conn.database,
                         time.strftime("%m-%d %H:%M", time.localtime(info.last_used))]]))
    # 版本、账号、主备:登录时记下的,直接读,不查库(v1.5.9)
    print(sessinfo.status_table(sessinfo.load(info.handle)), end="")
    cached = env_profile.load_profile(env_profile.instance_key_for(info.conn))
    if cached is not None:
        print(env_profile.format_login_summary(cached, from_cache=True, database=fetched_database(info.conn),
                                               **alias_context(info.conn)), end="")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="login.py", description="建立本次会话要连的数据库")
    ap.add_argument("--app", help="gsql 模式：应用分组名")
    ap.add_argument("--conn", help="gsql 模式：连接名")
    ap.add_argument("--ip", help="api 模式：目标实例 IP（接口一的 dataIp）")
    ap.add_argument("--database", help="api 模式：要访问的数据库名")
    ap.add_argument("--alias", help="api 模式：部署时登记的实例别名（--list 能看到），代替 --ip/--database")
    ap.add_argument("--list", action="store_true", help="只列出可选项，不登录")
    ap.add_argument("--status", action="store_true", help="看本对话的会话（要带 --session；不带就是未登录）")
    ap.add_argument("--logout", action="store_true", help="退出本对话的会话（要带 --session；运维清空全部用 --all）")
    ap.add_argument("--session", default="", metavar="句柄",
                    help="--logout / --status 针对的会话句柄（登录时输出的那一串）")
    ap.add_argument("--all", action="store_true", help="配合 --logout：运维清空沙箱里全部会话（模型不要主动用）")
    ap.add_argument("--no-verify", action="store_true",
                    help="跳过连通性验证（不建议：失败会推迟到下一个 skill）")
    ap.add_argument("--refresh-env", action="store_true",
                    help="强制重新采集并刷新该实例的本地环境档案缓存")
    args = ap.parse_args(argv)

    try:
        if args.logout:
            if args.all:
                print("已清除 %d 个会话。" % session.clear_all())
                return 0
            print("已清除会话。" if session.clear(args.session or None) else "本来就没有会话。")
            return 0

        if args.status:
            return _status(args.session)

        current_mode = config.mode()

        if current_mode == MODE_API:
            endpoint = config.api_endpoint()
            if not endpoint.resolve_host():
                return _fail(
                    "中间件端点需要配置host或环境变量%s，这两各值都没有配置, 请配置任意一个\n"
                    % (endpoint.host_env))
            if not endpoint.resolve_token() and not grmp_proxy.socket_path():   # 走凭据代理时令牌在代理那里
                return _fail(
                    "中间件端点 %s:%s 已配置，但%s 有设置，则 %s:%s 为准，但取不到令牌。\n"
                    "把它放进环境变量 %s（推荐），或写在 api_connection.token 里。\n"
                    "令牌是长期有效、无重放保护的静态凭据，放环境变量能少一份"
                    "落盘副本。"
                    % (endpoint.host, endpoint.port, endpoint.host_env, endpoint.resolve_host(), endpoint.port,
                       endpoint.token_env))
            if args.list:
                print("模式：api（GRMP 中间件）\n端点：%s:%s\n"
                      % (endpoint.host, endpoint.port))
                print(_render_aliases(config.instance_aliases(), config.instance_alias_errors()))
                return 0
            if args.alias:
                if args.ip:
                    print("--alias 与 --ip 二选一：别名已经代表一个实例 IP。要看这个实例上的别的库，用 "
                          "`--alias <别名> --database <库名>`。", file=sys.stderr)
                    return 2
                hit = _find_alias(args.alias)
                if hit is None:
                    aliases = config.instance_aliases()
                    default = _default_alias(aliases)
                    if (default and default.database == args.alias and not args.database
                            and sum(DEFAULT_MARK in (a.note or "") for a in aliases) <= 1):
                        print("这是已登记的库名。若用户未另指实例，请直接使用默认实例 "
                              "`--alias %s` 登录该库，并说明实例，勿再把库名当别名。" % default.name, file=sys.stderr)
                        return 2
                    names = "、".join(a.name for a in aliases) or "（部署时没有登记任何别名）"
                    print("没有叫「%s」的实例别名。登记过的别名：%s。\n"
                          "不在清单里的库，请向用户要实例 IP 和库名，用 `--ip <实例IP> --database <库名>` 登录。"
                          % (args.alias, names), file=sys.stderr)
                    return 2
                # 别名 + 库名:同一实例上的另一个库(中间件按 dbName 切库后才有意义,见 routing.py)
                args.ip, args.database = hit.ip, (args.database or hit.database)
            missing = [f for f, v in (("--ip", args.ip),
                                      ("--database", args.database)) if not v]
            if missing:
                print("模式：api（GRMP 中间件）")
                print("端点：%s:%s\n" % (endpoint.resolve_host(), endpoint.port))
                # 部署时登记了别名的,先把清单摆出来:用户说的多是别名(「db01」),缺参数时只说「要 IP 和库名」,
                # 模型就会去问用户要 IP(2026-11-06 验收发现:有几题卡在这里,先跑了 --list 的才登上)。
                if config.instance_aliases() and not (args.ip or args.database):
                    print(_render_aliases(config.instance_aliases(), config.instance_alias_errors()))
                    print("\n用户说的是清单里的别名时，用 `gaussdb-login --alias <别名>` 登录，不要向用户要 IP。"
                          "不在清单里的库，才向用户要实例 IP 和库名。\n")
                    return 2
                print("还需要：%s\n" % "、".join(missing))
                print("请提供**实例 IP** 与**数据库名**：")
                print("    gaussdb-login --ip <实例IP> --database <数据库名>\n")
                print("IP 用于中间件定位实例（接口一的 dataIp）；"
                      "库名决定取数落在哪个库、并写进报告抬头。")
                return 2
            conn = _api_connection(args.ip.strip(), args.database.strip(),
                                   endpoint)
        else:
            conns = _candidates()
            if not conns:
                return _fail(
                    "配置里一条连接都没有。config.yaml 的 db_connections 下"
                    "按应用分组填写，格式见 docs/connection-drivers.md。")
            if args.list:
                print("模式：gsql（直连）\n")
                print(_render_menu(conns))
                print("\n用 `--app <应用> --conn <连接名>` 登录。")
                return 0
            conn = _pick(conns, args.app, args.conn)
            if conn is None:
                print("模式：gsql（直连）。请选择要登录的数据库：\n")
                print(_render_menu(conns))
                print("\n然后：`gaussdb-login --app <应用> --conn <连接名>`")
                if args.app or args.conn:
                    print("\n（--app %r --conn %r 没有唯一命中）"
                          % (args.app, args.conn))
                return 2

        note = "已跳过（--no-verify）"
        if not args.no_verify:
            ok, note = _verify(conn)
            if not ok:
                return _fail(
                    "连接 %s 验证失败，**未建立会话**：\n%s\n\n"
                    "不把失败的连接记进会话是有意的 —— 记了的话，下一个 skill "
                    "取数时才失败，那时错误看起来像是那个 skill 坏了。"
                    % (conn.qualified, note))

        db_note = ""
        account = conn.user if conn.driver != "grmp" else ""
        if conn.driver == "grmp":
            if args.no_verify:
                db_note = "未核实（--no-verify）"
            else:
                chk = _check_database(conn)
                account = chk.user or ("取不到（%s）" % chk.note if chk.note else "取不到")
                if chk.status == "unlisted":
                    db_note = _unlisted_cell(conn, chk)
                    conn = replace(conn, exec_database=chk.actual)
                elif chk.status == "case":
                    db_note = "按实际库名「%s」登录（你给的是「%s」，只差大小写）" % (chk.actual, conn.database)
                    conn = _api_connection(conn.data_ip, chk.actual, config.api_endpoint())
                elif chk.status == "routed":
                    base = _api_connection(conn.data_ip, chk.target, config.api_endpoint())
                    rc = _try_route(base, chk.target)
                    if rc.ok:
                        db_note = _direct_cell(chk.target, chk.actual, rc)
                        conn = replace(base, route_db=chk.target, compat=rc.compat, lctn=rc.lctn)
                    else:
                        db_note = _routed_cell(chk) + "；**没有切到业务库**：" + rc.note
                        conn = replace(base, exec_database=chk.actual)
                elif chk.status == "ok":
                    db_note = "与中间件实际连的库一致"
                else:
                    db_note = ("**库名未核实**（%s）：api 模式下库名不发给中间件，写错不会报错、"
                               "只会写错报告抬头。请确认「%s」就是这个实例上的库。" % (chk.note, conn.database))

        if conn.driver != "grmp" and not args.no_verify:
            conn = _detect_compat_direct(conn)
        role = "未探测（--no-verify）" if args.no_verify else _probe_role(conn)
        facts = _facts(conn, role, account, args.no_verify)
        names, wl_note = _whitelist_check(conn, args.no_verify)
        profile, profile_cached = _build_env_profile(conn, names, args.no_verify, args.refresh_env)
        handle = session.save(conn)
        sessinfo.save(handle, facts)
        print(_describe(conn, note, session.path_for(handle), role, handle=handle, db_note=db_note, facts=facts,
                        names=names, wl_note=wl_note, profile=profile, profile_cached=profile_cached))
        return 0

    except ConfigError as exc:
        return _fail("配置有问题：%s" % exc)
    except KeyboardInterrupt:
        return _fail("已取消。")


if __name__ == "__main__":
    raise SystemExit(main())
