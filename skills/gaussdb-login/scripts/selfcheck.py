#!/usr/bin/env python3
"""部署后自检:装完技能包、导完白名单、登录之后跑一次,把「不是代码问题、但会让功能用不了」的环境问题一次查出来。

2026-11-08 本行测试报告后加。那份报告里一半的「失败 / 受限」不是代码 bug,而是环境:新包下载了没装进正在用的技能目录、
白名单停在 133 条没导全、中间件跑不了一条脚本里的多条语句、受限账号对别的库没权限、track_functions 关着、
知识库目录不存在 —— 每一样都是用到时才以「HTTP 400 agent诊断脚本执行失败」或「列为空」的形态冒出来,排查要一层层倒推。

    python3 {baseDir}/scripts/selfcheck.py --session <句柄>
    python3 {baseDir}/scripts/selfcheck.py --session <句柄> --brief       # 只出一段结论(诊断失败时顺手跑)
    python3 {baseDir}/scripts/selfcheck.py --session <句柄> --m-trial     # 另把在业务库执行的脚本各试跑一次

只跑白名单里的只读脚本,每条 LIMIT 1 或等价的极小结果;不改任何东西。输出每一项的结论、原因和该找谁。

--m-trial(v1.5.1):业务库是 M 兼容模式时,切到业务库执行的脚本(1.5.2 起 42 条)用安全参数(不存在的对象名、SELECT 1 的估算计划)
各跑一次,逐条列通过 / 报错 —— 我们没有 M 兼容库可测,现场跑一次把结果发回即可核对。A 兼容库同样可以跑。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
from typing import Dict, List, NamedTuple, Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import render  # noqa: E402
from common import access, cli, compat, config, session  # noqa: E402
from common.version import package_version  # noqa: E402
from common.grmp import deltas, routing, stale  # noqa: E402
from common.grmp.registry import Registry, RegistryError, skill_call_sources  # noqa: E402

OK, WARN, FAIL = "✓", "！", "✕"
DEPLOY, MIDDLEWARE, OPS = "部署方", "中间件团队", "运维 DBA"
BANK_OPAQUE = "agent诊断脚本执行失败"      # 本行 GRMP 执行失败时只回这一句,数据库的原始报错留在中间件日志里

# 关键脚本试跑:(脚本, 参数, 新版本才有的列, 用途)。只挑每类能力的入口与现场出过问题的几条,不逐条跑全部 138 条
PROBES = (
    ("health.overview", {}, (), "健康检查总览"),
    ("health.storage", {}, (), "健康检查 Storage(库与表空间占用)"),
    ("health.slow_sql", {"threshold_ms": 2147483647, "limit": 1}, ("user_name",), "健康检查 Slow SQL"),
    ("topsql.top_sql", {"order": "total_elapse_time DESC", "limit": 1},
     ("cpu_sec", "io_sec", "rows_written", "user_name"), "Top SQL"),
    ("memanalyze.wlm_sql", {"limit": 1}, (), "内存分析 L4(SQL 级)"),
)
# 数据库开关:(参数, 期望, 关掉时受影响的功能)
SWITCHES = (
    ("enable_stmt_track", "on", "慢 SQL / Top SQL / SQL 调优取不到语句统计"),
    ("track_functions", "!none", "存储过程排行(gaussdb-topproc)为空"),
    ("enable_resource_track", "on", "内存分析 L4 / L5(SQL 级、算子级)取不到"),
    ("enable_wdr_snapshot", "on", "WDR 时段报告没有快照可用"),
)


# --m-trial 的安全参数:按参数名给值。对象名用不存在的名字(查到 0 行也算通过),计划只取 SELECT 1 的估算计划(不执行)
TRIAL_OBJECT = "gsdb_selfcheck_probe"
TRIAL_VALUES = {
    "hours": "24", "limit": "1", "min_bytes": "0", "min_pages": "0", "min_rows": "0",
    "name": TRIAL_OBJECT, "names": "'%s'" % TRIAL_OBJECT, "relname": TRIAL_OBJECT, "tables": "'%s'" % TRIAL_OBJECT,
    "columns": "'id'", "order": "s.calls DESC", "package": "", "schema": "public", "schemas": "'public'",
    "schema_filter": "('pg_catalog','information_schema')", "sql": "SELECT 1",
}
# M 兼容库上不适用的脚本(技能在 M 库自动不调用):不试跑,结果标「不适用」
M_NOT_APPLICABLE = {
    "procinfo.source_adm": "M 兼容库没有 ADM_SOURCE 视图(只在 A 兼容库提供),技能在 M 库自动跳过这一兜底",
    "proctune.source_adm": "M 兼容库没有 ADM_SOURCE 视图(只在 A 兼容库提供),技能在 M 库自动跳过这一兜底",
}
# A 兼容库上:ADM_SOURCE 默认只有系统管理员可读,读不到属于授权问题,不算脚本坏了
ADM_SCRIPTS = frozenset(M_NOT_APPLICABLE)
SKIP = "—"


class Item(NamedTuple):
    what: str
    mark: str
    detail: str
    owner: str = ""


NO_REGISTRY = ("无法比对:读不到本地的脚本定义目录(%s)—— 技能包里的 scripts/ 没放进技能目录。"
               "把技能包里的 scripts/ 整个放到技能目录下、与 common/ 同一层,再自检一次")


def _safe(what: str, check, *args) -> List[Item]:
    """一项检查出了意料之外的错,只把这一项记成 ✕ 并写出原因,报告照常输出完(2026-11-17 现场:一项抛错整份报告中断)。"""
    try:
        return check(*args)
    except Exception as exc:  # noqa: BLE001 —— 自检本身不能因为某一项出错而中断
        return [Item(what, FAIL, "自检这一项出错:%s" % _err(exc), DEPLOY)]


def _registry() -> tuple:
    """本地脚本定义(白名单核对、切库标注要拿它和中间件的清单比)。读不到返回 (None, 原因)。"""
    reg = Registry()
    try:
        reg.names()
    except RegistryError as exc:
        return None, NO_REGISTRY % reg.root if "不存在" in str(exc) else "无法比对:本地脚本定义读取失败:%s" % _err(exc)
    return reg, ""


def _err(exc: Exception) -> str:
    text = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    if BANK_OPAQUE in text:
        return "中间件只回了「%s」,数据库的原始报错在中间件日志里" % BANK_OPAQUE
    return text[:160]


def check_install() -> List[Item]:
    ver = package_version()
    items = [Item("技能包版本", OK if ver else WARN,
                  ver or "读不到 common/VERSION:正在用的技能目录可能还是旧包(v1.4.10 之前的包没有这个文件)",
                  "" if ver else DEPLOY)]
    skills = os.environ.get("GSDB_SKILLS_DIR", "")
    items.append(Item("GSDB_SKILLS_DIR", OK if skills else FAIL,
                      skills or "没设:根提示词里的命令按它找脚本", "" if skills else DEPLOY))
    try:
        items.append(_kb_item())
    except Exception as exc:  # noqa: BLE001 —— 自检本身不因为某一项出错而中断
        items.append(Item("知识库目录", WARN, _err(exc), DEPLOY))
    return items


def _kb_item() -> "Item":
    """知识库:目录在不在,在的话接没接上(2026-12-01 v1.5.5:诊断报告未接入时不再逐份说,改由登录与自检说;
    目录在但是空库、kb.yaml 无效这类原因,用与诊断时同一个判定 kbsection.kb_status 说准)。"""
    from common.kb.config import resolve_kb_dir
    kb = resolve_kb_dir(None)
    if not kb.is_dir():
        return Item("知识库目录", WARN, "%s 不存在:gaussdb-kb 不可用,诊断报告里没有本行知识引用" % kb, DEPLOY)
    from common.kbsection import kb_status
    attached, reason = kb_status()
    if attached:
        return Item("知识库目录", OK, str(kb), "")
    return Item("知识库目录", WARN, "%s 在,但知识库未接入(%s):诊断报告里没有本行知识引用" % (kb, reason), DEPLOY)


def used_names(registry: Registry, skills: Optional[pathlib.Path] = None) -> set:
    """有技能调用的脚本:逻辑名全串出现在技能代码里(与 grmp_register 交付时剔掉「没有任何 skill 调用」的规则一致)。

    容器镜像里带着全部定义(含 13 条不交付的),技能包里只带交付的 138 条 —— 按「有人调用」比,两种部署结论一致,
    不会把没交付的那几条报成「缺」。扫描技能和共用的历史锁采集器，跳过其余 ``common/`` 代码：
    里面的 ``common/grmp/routing.py`` 是切库脚本的名单(数据,不是调用),含 2 条不交付的,
    不跳过的话容器里会把那 2 条报成「白名单缺」(11-11 测试环境实测查出)。
    注意:技能代码(含注释)里别写不交付脚本的全名 —— 交付按全名出现与否决定带哪些定义。"""
    skills = skills or pathlib.Path(__file__).resolve().parents[2]
    me = pathlib.Path(__file__).name
    text = skill_call_sources(skills, exclude_name=me)
    return {n for n in registry.names() if n in text}


def check_whitelist(conn, registry: Registry) -> List[Item]:
    try:
        ops = access.runner_for(conn).client.list_operations()
    except Exception as exc:  # noqa: BLE001
        return [Item("中间件与白名单", FAIL, "命令清单取不到:%s" % _err(exc), MIDDLEWARE)]
    have = {str(d.get("cmd_name", "")) for d in ops if d.get("cmd_name")}
    if not have:
        return [Item("白名单", FAIL, "中间件对这个实例返回的脚本清单为空:清单按实例属性(部署形态、内核版本等)匹配返回,"
                     "我方登记的是集中式实例,这个实例的属性多半与之不匹配", MIDDLEWARE)]
    want = used_names(registry)
    missing = sorted(want - have)
    if not missing:
        # 清单接口只回脚本名与参数、没有正文:只改正文的增量没导时这里照样 ✓(2026-11-19 补测)。级别保持 ✓,只点明这一点
        return [Item("白名单", OK, "本版本用到的 %d 条都已登记(中间件共 %d 条)。脚本正文是否为最新本项看不出"
                     "(中间件清单接口不返回正文):拿不准时请中间件团队执行本版 %s 的第一部分(按脚本名更新,整段执行无害),"
                     "就与本版一致" % (len(want), len(have), deltas.ALIGN))]
    # 每条属于哪份增量(v1.5.9):现场拿着文件名就能核对导没导过那一份
    owned = sorted({stale.delta_of(stale.missing_finding(n)) for n in missing} - {""})
    return [Item("白名单", FAIL, "缺 %d 条(中间件 %d 条,本版本要 %d 条):%s%s%s。%s"
                 % (len(missing), len(have), len(want), "、".join(missing[:8]), "等" if len(missing) > 8 else "",
                    ("(本版在 %s 里新增)" % "、".join(owned)) if owned else "",
                    deltas.advice(missing=missing)), MIDDLEWARE)]


# ---------------------------------------------------------------- 白名单取数(v1.7.1)
# 现场第一次部署时最要紧的是:中间件的命令清单带不带 SQL 正文(不带的话本行自有条目一律不执行)、能执行的有多少、
# 不予执行的有多少各因为什么。数字由 gaussdb-whitelist 的同一份统计给(common/wl/doctor.summarize,与 whitelist.py doctor 一致)。
ADHOC_PREFIX = "adhoc."
WL_OPTIONAL = "可选导入,不导入不影响诊断技能与白名单申请"
ADHOC_NOT_IMPORTED = "宽口径条目,中间件上没导入(" + WL_OPTIONAL + ")"


def _wl_body_item(info: dict) -> Item:
    """清单不带正文时本行自有条目判不了只读、一律不执行(部分受限,标 ！);我方登记与宽口径条目正文已知,不受影响。"""
    if info.get("with_body"):
        return Item("白名单清单正文", OK, "中间件的命令清单带 SQL 正文:本行自有条目经只读判定后可以执行")
    return Item("白名单清单正文", WARN, "中间件的命令清单不返回 SQL 正文:本行自有条目因正文不可见不予执行,"
                "我方登记与宽口径条目不受影响;需要 GRMP 在命令清单接口返回 cmd(命令内容)", MIDDLEWARE)


def _wl_runnable_item(info: dict) -> Item:
    origin = info.get("origin") or {}
    n, total = int(info.get("runnable") or 0), int(info.get("total") or 0)
    detail = "可执行 %d 条(清单共 %d 条;按来源:我方登记 %d、宽口径 %d、本行自有 %d)" % (
        n, total, int(origin.get("ours") or 0), int(origin.get("adhoc") or 0), int(origin.get("site") or 0))
    return Item("白名单可执行条目", OK if n else WARN, detail if n else detail + ":白名单取数用不了,只能提交申请",
                "" if n else MIDDLEWARE)


def _wl_refused_item(info: dict) -> Item:
    reasons = {str(k): int(v or 0) for k, v in (info.get("not_runnable") or {}).items() if int(v or 0)}
    if not reasons:
        return Item("白名单不予执行条目", OK, "没有")
    parts = "、".join("%s %d 条" % (k, v) for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]))
    return Item("白名单不予执行条目", OK, "共 %d 条(%s):这些条目只列出、不执行" % (sum(reasons.values()), parts))


def _wl_adhoc_item(runner, registry) -> List[Item]:
    """宽口径条目包:本版登记了多少、中间件上导入了多少;没导入的点名在哪份增量里新增。"""
    client = getattr(runner, "client", None)
    names = sorted(n for n in (registry.names() if registry is not None else ()) if n.startswith(ADHOC_PREFIX))
    if client is None or not names:
        return []
    missing = [n for n in names if not client.registered(n)]
    if not missing:
        return [Item("宽口径条目包", OK, "%d 条都已导入" % len(names))]
    owned = sorted({stale.delta_of(stale.missing_finding(n)) for n in missing} - {""})
    return [Item("宽口径条目包", WARN, "未导入 %d 条(共 %d 条):%s%s%s。%s" % (
        len(missing), len(names), "、".join(missing[:6]), "等" if len(missing) > 6 else "",
        ("(本版在 %s 里新增)" % "、".join(owned)) if owned else "", WL_OPTIONAL), MIDDLEWARE)]


def _wl_switch_item() -> List[Item]:
    from common.wl import settings as wl_settings
    view = wl_settings.load()
    if view.warnings:
        return [Item("白名单取数开关", WARN, "取值写错,按默认处理:%s" % ";".join(view.warnings), DEPLOY)]
    return [Item("白名单取数开关", OK, "模式 %s(每个问题检索 / 执行 / 申请上限 %s)"
                 % (view.effective_mode, "/".join(str(x) for x in view.budget)))]


def check_wl(runner, registry) -> List[Item]:
    """白名单取数的部署自检:开关、清单带不带正文、可执行 / 不予执行条目数(按原因)、宽口径条目包导入情况。"""
    try:
        from common.wl import doctor
    except ImportError as exc:
        return [Item("白名单取数", WARN, "读不到白名单取数模块(%s):技能包可能没装全" % _err(exc), DEPLOY)]
    items = _wl_switch_item()
    try:
        info = doctor.summarize(runner)
    except Exception as exc:  # noqa: BLE001 —— 统计出错只记这一项
        return items + [Item("白名单清单正文", FAIL, "命令清单统计不出来:%s" % _err(exc), MIDDLEWARE)]
    return items + [_wl_body_item(info), _wl_runnable_item(info), _wl_refused_item(info)] + _wl_adhoc_item(runner, registry)


class Tally(NamedTuple):
    """自检取数时认出的旧版本脚本与取数正常的脚本,收尾时按实例记下(common/grmp/stale.remember)。"""
    found: list
    ok: set


def _stale_item(what: str, finding, mark: str = FAIL) -> Item:
    """还是旧版本的脚本:哪条、怎么认出来的、属于哪份增量、最省事怎么对齐(v1.5.9)。"""
    return Item(what, mark, "%s。%s" % (stale.describe(finding), stale.fix([finding])), MIDDLEWARE)


def check_scripts(runner, tally: Optional[Tally] = None) -> List[Item]:
    items = []
    tally = tally or Tally([], set())
    # v1.4.13 起不再交付两语句脚本(本行中间件拦截一条脚本里的两段 SQL),「中间件能否跑多条语句」这一项不再检查
    for name, values, new_cols, what in PROBES:
        try:
            rows = runner.run(name, values)
        except Exception as exc:  # noqa: BLE001
            items.append(Item(what, FAIL, "%s 执行失败:%s" % (name, _err(exc)), MIDDLEWARE + " / " + OPS))
            continue
        java = stale.java_columns(rows)
        if java:                                  # 取回 [B@…:这条还是旧正文(v1.5.9,12-03 现场)
            tally.found.append(stale.stale_finding(name, rows, java))
            items.append(_stale_item(what, tally.found[-1]))
            continue
        gone = [c for c in new_cols if rows and c not in rows[0]]
        if gone:
            f = stale.Finding(name, stale.STALE, "缺本版新加的列 %s,相关列显示「—」" % "、".join(gone))
            tally.found.append(f)
            items.append(_stale_item(what, f, WARN))
        elif name == "health.storage" and any(r.get("bytes") in (None, "") for r in rows or []):
            tally.ok.add(name)
            n = sum(1 for r in rows if r.get("bytes") in (None, ""))
            items.append(Item(what, WARN, "执行账号对 %d 个库 / 表空间没有权限查看占用,这几项报告里写「无权限查看」" % n, OPS))
        else:
            tally.ok.add(name)
            items.append(Item(what, OK, "%s 正常" % name))
    return items


def check_remembered(conn, tally: Tally) -> List[Item]:
    """之前(健康检查、上次自检)在这个实例上认出、这次自检没碰到的旧版本脚本:点名、属于哪份增量、怎么对齐(v1.5.9)。
    清单接口不返回正文,自检自己只能从少数几条试跑的取回值里认出旧版本 —— 别的技能认出过的,在这里一并说。"""
    seen = {f.script for f in tally.found}
    old = [f for f in stale.recall(session.target_of(conn)) if f.script not in seen and f.script not in tally.ok]
    if not old:
        return []
    when = "、".join(sorted({f.seen_at for f in old if f.seen_at})) or "之前"
    return [Item("脚本正文(之前取数时发现)", FAIL, "%s 取数时发现:%s" % (when, stale.one_line(old)), MIDDLEWARE)]


def check_routing(conn, runner, used: Optional[set] = None, marks: bool = True) -> List[Item]:
    """切到业务库(dbName,2026-11-11 本行切库方案):本会话切过去没有;本行白名单里的标注与本版是否一致。

    used:本版用到的脚本。标注只比这些 —— 本版不再调用的旧脚本(如 v1.4.13 起不交付的两语句脚本)本行可以留着,
    增量不生成删除,按它们报「不一致」导完增量也消不掉(2026-11-12 回归)。
    marks=False:本地脚本定义读不到时只查「业务库切换」,标注比对由调用方标「无法比对」。"""
    client = getattr(runner, "client", None)
    if client is None:
        return []
    try:
        reg = {n for n in routing.BUSINESS_DB_SCRIPTS if client.registered(n)}
        missing = sorted(n for n in reg if not client.declares(n, routing.PARAM))
        others = sorted(n for n in client.names() if n not in routing.BUSINESS_DB_SCRIPTS
                        and (used is None or n in used) and client.declares(n, routing.PARAM))
    except Exception as exc:  # noqa: BLE001
        return [Item("业务库切换", WARN, "命令清单取不到:%s" % _err(exc), MIDDLEWARE)]
    items = []
    if conn.route_db:
        try:
            got = str((runner.run(routing.PROBE) or [{}])[0].get("db") or "")
        except Exception as exc:  # noqa: BLE001
            got = "(调用失败:%s)" % _err(exc)
        ok = got.lower() == conn.route_db.lower()
        items.append(Item("业务库切换", OK if ok else FAIL,
                          "已切到「%s」:表、索引、执行计划、统计信息、存储过程在这个库上取" % got if ok else
                          "会话记的是「%s」,探针带 dbName 回的是「%s」:中间件没按 dbName 切库" % (conn.route_db, got),
                          "" if ok else MIDDLEWARE))
    elif not reg or not any(client.declares(n, routing.PARAM) for n in reg):
        items.append(Item("业务库切换", WARN, "本行白名单还没有带 dbName 的脚本:对象类取数(执行计划、表结构、索引等)只能在 postgres 上做。"
                          "按本版增量白名单导入后,登录时带 --database <业务库> 即可切库", MIDDLEWARE))
    else:
        items.append(Item("业务库切换", WARN, "本会话没有切到业务库(登录时没给业务库名,或核实没通过 —— 见登录输出)。"
                          "要诊断某个业务库的表、执行计划,登录时带 --database <业务库>", ""))
    if not marks:
        return items
    if missing or others:
        parts = []
        if missing:
            parts.append("%d 条该切库的没带 dbName(%s%s),它们仍在 postgres 上执行"
                         % (len(missing), "、".join(missing[:4]), "等" if len(missing) > 4 else ""))
        if others:
            parts.append("%d 条读 SQL 历史 / WDR 快照 / 实例级视图的带了 dbName(%s%s),本版对它们明确带 postgres,照常可用"
                         % (len(others), "、".join(others[:4]), "等" if len(others) > 4 else ""))
        # 2026-11-19:原先只说「按本版增量导入」,现场往往还缺更早的增量 —— 按对不上的脚本推出从哪一份起导
        items.append(Item("白名单切库标注", WARN, ";".join(parts) + "。" + deltas.advice(misrouted=set(missing) | set(others)),
                          MIDDLEWARE))
    elif reg:
        items.append(Item("白名单切库标注", OK, "与本版一致(%d 条在业务库执行)" % len(reg)))
    return items


def check_switches(runner) -> List[Item]:
    try:
        rows = runner.run("config.settings", {})
    except Exception as exc:  # noqa: BLE001
        return [Item("数据库监控开关", WARN, "读不到参数:%s" % _err(exc), MIDDLEWARE)]
    got: Dict[str, str] = {str(r.get("name")): str(r.get("setting") or "") for r in rows or []}
    items = []
    for name, expect, effect in SWITCHES:
        if name not in got:
            continue                      # 这个内核没有这个参数:不报
        val = got[name]
        good = (val.lower() != expect[1:]) if expect.startswith("!") else (val.lower() == expect)
        items.append(Item("参数 %s" % name, OK if good else WARN,
                          "= %s" % val if good else "= %s:%s;需要时由运维开启" % (val, effect), "" if good else OPS))
    return items


def check_compat(conn) -> List[Item]:
    """业务库兼容模式(v1.5.1):登录时探针取到的 datcompatibility。只在切到业务库时有意义。"""
    if not conn.route_db:
        return []
    if compat.mode_of(conn):
        return [Item("业务库兼容模式", OK, compat.label(conn))]
    return [Item("业务库兼容模式", WARN, "取不到:探针 %s 还是旧版(本版白名单增量未导入),按 A 兼容处理。业务库是 M 兼容时请导入"
                 "本版增量后重新登录 —— 否则技能不知道要按 M 兼容的写法处理" % routing.PROBE, MIDDLEWARE)]


def _trial_params(registry, name: str):
    """按本地脚本定义给这条脚本配安全参数;读不到定义时按参数名猜不了,返回 None。"""
    if registry is None:
        return None
    try:
        rec = registry.find(name)
    except Exception:  # noqa: BLE001
        return None
    keys = [p.key for p in (getattr(rec, "params", None) or ())]
    if any(k not in TRIAL_VALUES for k in keys):
        return None
    return {k: TRIAL_VALUES[k] for k in keys}


# M 兼容库上 json 类型的列经中间件取不到原值(v1.5.2):这几条有 text 类型的替身,调用方遇到时自动改用替身
M_JSON_FALLBACK = {"sqltune.plan_json": "sqltune.plan_yaml"}

NOT_DELIVERED = "本版不交付:没有技能调用这条脚本,不用试跑(中间件白名单里留着也无妨)"


def _used_or_none(registry) -> Optional[set]:
    """本版有技能调用的脚本;本地脚本定义整个读不到时返回 None(那时谁交付、谁不交付都判断不了)。

    业务库名单(common/grmp/routing.py)是数据,里面有 2 条不交付的(v1.5.3 起按这里跳过):技能包只带交付的定义,
    原先这 2 条会被报成「读不到本地脚本定义(scripts/ 没放进技能目录)」,原因写错(1.5.1 起);
    容器里带着全部定义,原先会真去试跑 —— 两种部署结论不一致。"""
    try:
        if registry is None or not registry.names():
            return None
        return used_names(registry)
    except Exception:  # noqa: BLE001 —— 判断不了就按原样逐条试跑
        return None


def trial_business(conn, runner, registry, tally: Optional[Tally] = None) -> List[List[str]]:
    """--m-trial:业务库脚本各跑一次。返回表格行 [脚本, 结果, 说明]。只读:目录查询与不执行的估算计划。

    v1.5.2 起不只看报不报错,还看取回来的值:M 兼容库上中间件会把某些类型的列按 Java 对象转成文字(布尔列成了 [B@…,
    原值丢失),这种情况脚本照样「成功」,1.5.1 的试跑就是这样漏过去的。
    """
    client = getattr(runner, "client", None)
    mysql = compat.is_mysql_like(conn)
    used = _used_or_none(registry)
    rows = []
    for name in sorted(routing.BUSINESS_DB_SCRIPTS):
        if mysql and name in M_NOT_APPLICABLE:
            rows.append([name, SKIP, "不适用:" + M_NOT_APPLICABLE[name]])
            continue
        adhoc = name.startswith(ADHOC_PREFIX)     # 宽口径条目(v1.7.1):随包交付、可选导入,技能代码里没有全名
        if used is not None and name not in used and not adhoc:
            rows.append([name, SKIP, NOT_DELIVERED])
            continue
        if client is not None and not client.registered(name):
            rows.append([name, SKIP, ADHOC_NOT_IMPORTED] if adhoc else
                        [name, WARN, "中间件白名单里没有这条脚本(按本版增量导入)"])
            continue
        values = _trial_params(registry, name)
        if values is None:
            rows.append([name, WARN, "读不到本地脚本定义,配不了试跑参数(技能包的 scripts/ 没放进技能目录)"])
            continue
        try:
            got = runner.run(name, values)
        except Exception as exc:  # noqa: BLE001
            if name in ADM_SCRIPTS and not mysql:
                rows.append([name, WARN, "读不到 ADM_SOURCE(%s):默认只有系统管理员可读,需要时由 DBA 授权" % _err(exc)])
            else:
                rows.append([name, FAIL, _err(exc)])
            continue
        broken = _java_object_columns(got)
        if broken and name in M_JSON_FALLBACK and mysql:
            rows.append([name, SKIP, "不适用:本库上这一列(json 类型)取回来是 %s,取不到原值;sqltune 改用 %s 取计划,"
                         "那一条的试跑结果见本表" % (_first_bad(got, broken), M_JSON_FALLBACK[name])])
            continue
        if broken:
            # v1.5.9:点名属于哪份增量(这条脚本本版最近一次在哪份里更新),收尾时按实例记下
            f = stale.stale_finding(name, got, broken)
            if tally is not None:
                tally.found.append(f)
            rows.append([name, FAIL, stale.describe(f)])
            continue
        if tally is not None:
            tally.ok.add(name)
        rows.append([name, OK, "%d 行" % len(got or []) if got else "0 行(安全参数下没有数据,取值形态无从核对)"])
    return rows


def _java_object_columns(got) -> List[str]:
    """哪些列出现了 [B@… 这类 Java 对象文字(值已丢失)。"""
    from common.grmp.values import is_java_object_text
    bad = []
    for row in got or []:
        if isinstance(row, dict):
            bad.extend(k for k, v in row.items() if k not in bad and is_java_object_text(v))
    return bad


def _first_bad(got, cols) -> str:
    from common.grmp.values import is_java_object_text
    for row in got or []:
        for k in cols:
            if isinstance(row, dict) and is_java_object_text(row.get(k)):
                return repr(row.get(k))
    return "?"


def trial_summary(rows: List[List[str]], conn) -> List[Item]:
    bad = [r for r in rows if r[1] == FAIL]
    warn = [r for r in rows if r[1] == WARN]
    what = "业务库脚本试跑(%s)" % (compat.mode_of(conn) or "兼容模式未知")
    if bad:
        return [Item(what, FAIL, "%d 条报错:%s。逐条结果见下表,把整份输出发给我方" % (len(bad), "、".join(r[0] for r in bad[:6])),
                     DEPLOY)]
    if warn:
        return [Item(what, WARN, "%d 条未能试跑或受限,见下表" % len(warn), MIDDLEWARE)]
    return [Item(what, OK, "%d 条全部通过" % sum(1 for r in rows if r[1] == OK))]


# ---------------------------------------------------------------- 一句话结论(2026-12-01 v1.5.5)
# 试跑发现:健康检查全部查不了时,模型按提示词跑了自检,把整张表转述给用户(764 字)。用户要的只是
# 「整个实例查不了、原因、找谁」。所以表格上面先给一段结论(同一原因的几项合成一句、点名找谁),
# 另给 --brief 只出这段结论 —— 自检是诊断失败时顺手跑的一步时,模型只看得到结论,也就只转述结论。

_OPAQUE_BRIEF = "中间件没带回数据库的原始报错(在中间件日志里),请按出错时间查中间件日志(常见是执行账号权限或白名单)"
_BRIEF_REASON_MAX = 60


def _brief_reason(detail: str) -> str:
    """一项的说明 → 结论里的原因:中间件只回「执行失败」的换成人话(不复述报错原文);其余去掉「脚本名 执行失败:」前缀、限长。"""
    if BANK_OPAQUE in detail:
        return _OPAQUE_BRIEF
    text = detail.split("执行失败:", 1)[-1].strip()
    return text[:_BRIEF_REASON_MAX] + ("…" if len(text) > _BRIEF_REASON_MAX else "")


def _fail_sentence(owner: str, group: List[Item]) -> str:
    whats = "、".join(i.what for i in group)
    reasons = list(dict.fromkeys(_brief_reason(i.detail) for i in group))
    why = reasons[0] if len(reasons) == 1 else "原因各不相同,见完整自检"
    return "%s用不了:%s%s" % (whats, why, (";找%s" % owner) if owner else "")


def conclusion(items: List[Item]) -> str:
    """整份自检的一段结论:用不了的按「找谁」分组、同一原因只说一次;部分受限的只点名。全部正常就一句。"""
    bad = [i for i in items if i.mark == FAIL]
    warn = [i for i in items if i.mark == WARN]
    if not bad and not warn:
        return "结论:全部正常。"
    owners = list(dict.fromkeys(i.owner for i in bad))
    parts = [_fail_sentence(o, [i for i in bad if i.owner == o]) for o in owners]
    text = "结论:" + ("。".join(parts) if parts else "没有用不了的项")
    if warn:
        text += "。另有 %d 项部分受限:%s" % (len(warn), "、".join(i.what for i in warn))
    return text + "。"


def render_brief(items: List[Item]) -> str:
    """--brief:只出结论。诊断失败时顺手跑的自检用它 —— 回答里只转述结论与找谁,不转述表格。"""
    return "# 部署自检(结论)\n\n" + conclusion(items) + "\n"


def render_report(items: List[Item], trial: Optional[List[List[str]]] = None) -> str:
    bad = [i for i in items if i.mark != OK]
    head = "# 部署自检\n\n" + ("全部正常。\n\n" if not bad else "%d 项需要处理(✕ 功能不可用,！ 部分受限)。\n\n%s\n\n"
                                % (len(bad), conclusion(items)))
    out = head + render.table(["检查项", "结果", "说明", "找谁"], [[i.what, i.mark, i.detail, i.owner or "—"] for i in items])
    if trial:
        out += ("\n\n## 业务库脚本试跑(%d 条)\n\n安全参数:不存在的对象名 `%s`、`SELECT 1` 的估算计划;只读,不改任何东西。\n\n"
                % (len(trial), TRIAL_OBJECT)) + render.table(["脚本", "结果", "说明"], trial)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--conn", default="", help="连接名(省略则用 gaussdb-login 建立的会话)")
    ap.add_argument("--m-trial", action="store_true",
                    help="另把在业务库执行的脚本(%d 条)用安全参数各试跑一次(只读),逐条列结果与取值形态 —— M 兼容业务库核对用"
                         % len(routing.BUSINESS_DB_SCRIPTS))
    ap.add_argument("--brief", action="store_true",
                    help="只输出一段结论(用不了的几项、原因、找谁),不出表格 —— 诊断失败时顺手跑自检用,回答里只转述这段")
    cli.add_session_arg(ap)
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)
    show = render_brief if args.brief else render_report
    items = check_install()
    try:
        conn = config.resolve(args.conn or None)
        runner = access.runner_for(conn)
    except Exception as exc:  # noqa: BLE001
        items.append(Item("登录会话", FAIL, "%s。先用 gaussdb-login 登录再自检" % _err(exc), ""))
        print(show(items), end="")
        return 1
    registry, why = _registry()
    if conn.driver == "grmp":
        items += _safe("业务库兼容模式", check_compat, conn)
        if registry is None:
            items.append(Item("白名单", WARN, why, DEPLOY))
            items += _safe("业务库切换", check_routing, conn, runner, None, False)
            items.append(Item("白名单切库标注", WARN, why, DEPLOY))
        else:
            items += _safe("白名单", check_whitelist, conn, registry)
            items += _safe("业务库切换", lambda: check_routing(conn, runner, used_names(registry)))
        items += _safe("白名单取数", check_wl, runner, registry)
    tally = Tally([], set())
    items += _safe("关键脚本试跑", check_scripts, runner, tally) + _safe("数据库监控开关", check_switches, runner)
    trial = None
    if args.m_trial:
        try:
            trial = trial_business(conn, runner, registry, tally)
            items += trial_summary(trial, conn)
        except Exception as exc:  # noqa: BLE001 —— 试跑本身出错也照常出报告
            items.append(Item("业务库脚本试跑", FAIL, "试跑出错:%s" % _err(exc), DEPLOY))
    if conn.driver == "grmp":
        # 之前在这个实例上认出过的旧版本脚本一并说;这次认出的记下来,登录与健康检查读得到(v1.5.9)
        items += _safe("脚本正文(之前取数时发现)", check_remembered, conn, tally)
        stale.remember(session.target_of(conn), tally.found, tally.ok)
    print(render_brief(items) if args.brief else render_report(items, trial), end="")
    return 0 if all(i.mark != FAIL for i in items) else 1


if __name__ == "__main__":
    raise SystemExit(main())
