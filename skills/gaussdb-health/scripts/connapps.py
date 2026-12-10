"""按应用汇总的连接(v1.6.2):Connections 维度只有按状态的会话数,说不出连接是哪些应用占的。

**为什么要有。** 用户问「连接冲到上限、几个应用拿不到连接」时,体检里只有连接使用率与 active / idle / IIT 各多少条;
登录摘要里倒有「应用@地址」的前几组,但不在体检报告(也就不在台账)里,读报告的人点不出是哪个应用占满的。

**取数与口径。** 复用登录建档就在用的 env.app_connections(不加白名单脚本),合计调 common/env_profile/apps.py 的
by_app —— 与登录摘要同一个函数、同一个口径:按应用名合计(跨客户端地址、库、账号合并),不含内核后台线程。
取回的分组达到上限时写明合计可能偏少;中间件上还是旧正文(没有连接建立时间)时,连接数照给、时间两列写「取不到」并说明。

**输出。** 单独一张表 Connections by App(跟着 Connections 一起出,--include conn 时也有);Connections 的抬头末尾带上
连接最多的前几个应用。连接使用率越阈值(与概览的 CONN_HIGH 同一判据)时,再出一条点名「连接最多的应用」的发现。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
from dataclasses import dataclass
from typing import Optional, Tuple

from model import DIM_CONN_APPS, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import summarize_err

from common import access  # noqa: E402
from common.env_profile import apps as app_conns  # noqa: E402
from common.grmp.values import as_int  # noqa: E402

HEADERS = ["应用", "连接数", "其中空闲", "客户端地址数", "最早一条已连多久", "最晚一条多久前建立"]
TOP_IN_HEADLINE = 3
OVERVIEW_SCRIPT = "health.overview"      # 连接使用率(与概览维同一判据);概览取过就复用(snaprunner 缓存)
SCOPE = "按应用名合计，不分客户端地址，不含内核后台线程"
NO_TIME = "取不到"


@dataclass(frozen=True)
class AppConns:
    """env.app_connections 按应用合计的结果。error 非空表示没取到。"""
    groups: Tuple[dict, ...] = ()
    total: int = 0
    capped: bool = False
    time_note: str = ""
    error: str = ""


def summarize(rows) -> AppConns:
    """env.app_connections 的行 → 按应用合计(纯函数)。"""
    parsed = app_conns.parse_app_rows(rows or ())
    groups = app_conns.by_app(parsed)
    old_body = parsed and app_conns.time_columns_state(parsed) != app_conns.TIME_OK
    return AppConns(groups=groups, total=sum(g["conn_cnt"] for g in groups),
                    capped=len(parsed) >= app_conns.ROW_LIMIT,
                    time_note=app_conns.OLD_BODY_NOTE if old_body else "")


def fetch(runner) -> AppConns:
    try:
        rows = runner.run(app_conns.SCRIPT, {"limit": app_conns.ROW_LIMIT})
    except access.QueryError as exc:
        return AppConns(error=summarize_err(exc) or "原因不明")
    return summarize(rows)


def _name(g: dict) -> str:
    return g.get("app_name") or app_conns.UNSET_APP


def _secs(sec: Optional[int], suffix: str = "") -> str:
    return NO_TIME if sec is None else app_conns.human_secs(sec) + suffix


def _short(g: dict) -> str:
    """抬头里的一个应用:名字、条数、最晚一条多久前建立(取不到时不写)。"""
    newest = g.get("newest_conn_sec")
    tail = "，最晚一条 %s前建立" % app_conns.human_secs(newest) if newest is not None else ""
    return "%s %d 条（空闲 %d%s）" % (_name(g), g["conn_cnt"], g["idle_cnt"], tail)


def top_apps_text(a: AppConns, n: int = TOP_IN_HEADLINE) -> str:
    """Connections 抬头末尾那一句;取不到或没有应用时返回空串。"""
    if a.error or not a.groups:
        return ""
    return "连接最多的应用：" + "、".join(_short(g) for g in a.groups[:n])


def _rows(a: AppConns, top: int) -> list:
    rows = [[_name(g), str(g["conn_cnt"]), str(g["idle_cnt"]), str(g["host_cnt"]),
             _secs(g.get("oldest_conn_sec")), _secs(g.get("newest_conn_sec"), "前")] for g in a.groups[:top]]
    rest = a.groups[top:]
    if rest:
        rows.append(["其余 %d 个应用" % len(rest), str(sum(g["conn_cnt"] for g in rest)),
                     str(sum(g["idle_cnt"] for g in rest)), "", "", ""])
    return rows


def _conn_usage(runner) -> Optional[Tuple[float, int, int]]:
    """(连接使用率%, 连接数, max_connections);取不到返回 None。"""
    try:
        rows = runner.run(OVERVIEW_SCRIPT)
    except access.QueryError:
        return None
    r = next((x for x in rows or [] if isinstance(x, dict)), None)
    if r is None:
        return None
    backends, max_conn = as_int(r.get("numbackends")), as_int(r.get("max_conn"))
    return (100.0 * backends / max_conn, backends, max_conn) if max_conn > 0 else None


def _top_app_finding(a: AppConns, usage: Tuple[float, int, int], th: Thresholds) -> Optional[Finding]:
    """连接使用率越阈值(同概览 CONN_HIGH)时,点名连接最多的那个应用。严重度跟 CONN_HIGH 一致。"""
    pct, backends, max_conn = usage
    if pct <= th.conn_pct_notice or not a.groups or a.total <= 0:
        return None
    sev, thr = ((Severity.WARN, th.conn_pct_warn) if pct > th.conn_pct_warn
                else (Severity.NOTICE, th.conn_pct_notice))
    g = a.groups[0]
    share = 100.0 * g["conn_cnt"] / a.total
    newest = g.get("newest_conn_sec")
    when = "，最晚一条 %s前建立" % app_conns.human_secs(newest) if newest is not None else ""
    evidence = ("连接使用率 %.0f%%（%d/%d），超过 %.0f%%；env.app_connections %s。该应用：%s。"
                "最晚一条刚建立说明它还在新建连接（连接池扩容、发版重连或连接没有归还）；"
                "其余应用见 Connections by App 表" % (pct, backends, max_conn, thr, SCOPE, app_conns.app_text(g)))
    return Finding(DIM_CONN_APPS, "CONN_TOP_APP", sev, "连接最多的应用 %s" % _name(g),
                   "%d 条（占全部客户端连接 %.0f%%%s）" % (g["conn_cnt"], share, when),
                   "连接使用率 >%.0f%%" % thr, evidence)


def build(runner, a: AppConns, th: Thresholds, top: int) -> DimResult:
    """Connections by App 维度。取不到时降级并写明原因(不影响 Connections 维度)。"""
    if a.error:
        return degraded(DIM_CONN_APPS, a.error)      # 与别的维度同一写法:原因合并、详情编号照旧
    if not a.groups:
        return DimResult(dimension=DIM_CONN_APPS, available=True, headers=list(HEADERS),
                         headline="没有客户端连接（%s）" % SCOPE)
    notes = [n for n in (a.time_note, "取回的分组达到上限 %d 组，合计可能偏少" % app_conns.ROW_LIMIT
                         if a.capped else "") if n]
    usage = _conn_usage(runner)
    # 活跃连接像故障现象(成百条,或逼近上限时也很多)的应用补一句先跑首诊 / 锁等待(与登录摘要同一判据 apps.busy_hint);
    # 排在前几名之后的这类应用也列出来,不让它藏在表格里
    limit = usage[2] if usage else None
    named = [g for i, g in enumerate(a.groups)
             if i < TOP_IN_HEADLINE or app_conns.busy_hint(g, a.total, limit)]
    head = "全部客户端连接 %d 条（%s）：%s" % (
        a.total, SCOPE, "；".join(app_conns.app_text(g) + app_conns.busy_hint(g, a.total, limit) for g in named))
    finding = _top_app_finding(a, usage, th) if usage else None
    # 说明写进抬头:文字报告里可用的维度只出抬头和表格,note 只进 JSON
    return DimResult(dimension=DIM_CONN_APPS, available=True, headers=list(HEADERS), rows=_rows(a, max(top, 1)),
                     findings=[finding] if finding else [],
                     headline=head + ("（%s）" % "；".join(notes) if notes else ""), note="；".join(notes))


def with_top_apps(conn: DimResult, a: AppConns) -> DimResult:
    """Connections 维度的抬头末尾带上连接最多的几个应用(不加 --dims 时概况那一条台账里也有应用构成)。"""
    extra = top_apps_text(a)
    if not conn.available or not extra:
        return conn
    return dataclasses.replace(conn, headline="%s；%s" % (conn.headline, extra))
