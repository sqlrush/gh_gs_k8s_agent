"""按需现查:主库复制视图里的备节点 → 部署时登记的实例别名(诊断里用,登录时不调)。

登录主库时的「备节点 ↔ 实例别名」(standby_map.py)只用已有结果:地址相同,或别名实例此前登录过、
档案里记着节点名。复制网段与业务网段分开、备库又还没登录过时两条都对不上。诊断要引导用户「去登录那台备库」
时(如首诊复制一路判定落后集中在某台备库的回放段),才调本模块:对**还没对上**的登记别名逐个调一次已有白名单
脚本 wdr.node_name(`SHOW pgxc_node_name`,单行),按节点名对上。

约束:
- 最多现查 MAX_PROBES 个别名,整批共享 timeout_s 的截止时间(守护线程,超时项不拖住进程);
- 只在 api 模式(别名是 api 模式的部署配置);本次连接的实例自己不查;
- 现查连接沿用本次连接的中间件端点与应用,只换 dataIp 与库名;
- 不写任何 IP;对不上如实给出「未能对应」与尚未对上的登记别名,不猜。

调用写法(首诊复制一路,rows 是 health.replication 的结果行;conn 不给时取本次会话的连接):

    from common.env_profile.standby_probe import standby_alias_for
    found = standby_alias_for(rows, nodes=[lagging_node], timeout_s=min(5.0, deadline - time.monotonic()))
    found.alias_for(lagging_node)      # 对上的别名;对不上为空串
    found.hint(lagging_node)           # 一句引导(对上:用哪个别名登录;对不上:登记的备库别名有哪些)
"""
from __future__ import annotations

import dataclasses
import math
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple, Union

from .. import io_util
from ..grmp.safe_call import SafeResult, safe_run
from . import node_name, standby_map

MAX_PROBES = 4
PROBE_TIMEOUT_S = 5.0
NO_SESSION = "取不到本次会话的连接"


@dataclasses.dataclass(frozen=True)
class AliasLookup:
    """一次对应的结果。pairs 逐台备节点;remaining 是尚未对上的登记别名;failures 是现查失败的「别名:原因」。"""
    pairs: Tuple[standby_map.Pairing, ...] = ()
    remaining: Tuple[Any, ...] = ()
    probed: Tuple[str, ...] = ()
    failures: Tuple[str, ...] = ()

    def by_node(self) -> Dict[str, str]:
        """节点名 → 别名(只含对上的)。"""
        return {p.standby.node: p.alias for p in self.pairs if p.alias and p.standby.node}

    def alias_for(self, node: str) -> str:
        return self.by_node().get(str(node or "").strip(), "")

    def hint(self, node: str, purpose: str = "查本机的日志回放") -> str:
        """给诊断输出用的一句引导;不含 IP。purpose 是登录那台备库要做什么(接在「登录这台备库」后面)。"""
        node = str(node or "").strip()
        hit = next((p for p in self.pairs if p.alias and p.standby.node == node), None)
        if hit is not None:
            note = "%s；" % hit.note if hit.note else ""
            return ("复制视图里的备节点 %s 是部署时登记的别名 %s（%s%s），用 `--alias %s` 登录这台备库%s"
                    % (node, hit.alias, note, hit.how, hit.alias, purpose))
        names = "、".join(standby_map.alias_text(a) for a in self.remaining)
        tail = "，登记的备库别名有：%s" % names if names else "，登记的别名里已没有其他实例可选"
        failed = "（现查节点名失败：%s）" % "；".join(self.failures) if self.failures else ""
        return "复制视图里的备节点 %s 未能对应%s%s" % (node or "（未报节点名）", tail, failed)


def _as_rows(standbys: Iterable[Union[Mapping[str, Any], str]]) -> Dict[str, Any]:
    rows = [r if isinstance(r, Mapping) else {"application_name": str(r)} for r in standbys]
    return {"standbys": rows}


def _registered(conn: Any) -> Tuple[Any, ...]:
    return tuple(standby_map.alias_context(conn).get("aliases") or ())


def _current_conn() -> Any:
    """本次会话的连接(GSDB_SESSION / --session 选定的那条);取不到时为 None。"""
    from .. import config
    try:
        return config.resolve()
    except (config.ConfigError, OSError, ValueError):
        return None


def probe_connection(conn: Any, alias: Any) -> Any:
    """沿用本次连接的中间件端点、应用与凭据,只换 dataIp 与库名(不带本次会话的切库状态)。"""
    return dataclasses.replace(conn, name=alias.name, data_ip=alias.ip, database=alias.database,
                               route_db="", exec_database="")


def _default_runner(conn: Any) -> Any:
    from .. import access
    return access.runner_for(conn)


def _cap(runner: Any, timeout_s: float) -> Any:
    client = getattr(runner, "client", None)
    if hasattr(client, "cap_timeout"):
        client.cap_timeout(max(1, int(math.ceil(timeout_s))))
    return runner


def _probe(targets: Sequence[Any], conn: Any, make_runner: Callable[[Any], Any],
           timeout_s: float) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """逐个别名现查节点名 → ({别名: 节点名}, 失败说明)。runner 在主线程里造好(造 runner 会设方言)。"""
    failures = []
    tasks: Dict[str, Callable[[], SafeResult]] = {}
    for alias in targets:
        try:
            runner = _cap(make_runner(probe_connection(conn, alias)), timeout_s)
        except Exception as exc:   # 造连接失败(配置、凭据)只影响这一个别名
            failures.append("%s:%s" % (alias.name, str(exc).splitlines()[0][:80] if str(exc) else type(exc).__name__))
            continue
        tasks[alias.name] = (lambda r=runner: safe_run(r, node_name.SCRIPT))
    results, _ = io_util.run_daemon_tasks(
        tasks, max_workers=max(1, len(tasks)), timeout_s=timeout_s,
        on_error=lambda name, exc: SafeResult(script=node_name.SCRIPT, ok=False, error=str(exc).splitlines()[0][:80]),
        on_timeout=lambda name, budget: SafeResult(script=node_name.SCRIPT, ok=False, error="超时(>%.0fs)" % budget),
    )
    names: Dict[str, str] = {}
    for alias_name, res in results.items():
        got = node_name.parse(res)
        if got:
            names[alias_name] = got
        else:
            failures.append("%s:%s" % (alias_name, res.reason or "没有返回节点名"))
    return names, tuple(failures)


def standby_alias_for(standbys: Iterable[Union[Mapping[str, Any], str]], conn: Any = None, *,
                      nodes: Optional[Iterable[str]] = None, aliases: Optional[Sequence[Any]] = None,
                      make_runner: Optional[Callable[[Any], Any]] = None,
                      load: Optional[Callable[[str], Any]] = None,
                      timeout_s: float = PROBE_TIMEOUT_S, max_probes: int = MAX_PROBES) -> AliasLookup:
    """备节点 → 登记别名。standbys 是 health.replication 的行(或直接给节点名);nodes 只要这几台对上就不再现查;
    conn 不给时取本次会话的连接(取不到就不现查,failures 里写明)。

    先用已有结果(地址、各别名档案里的节点名),还有要找的备节点没对上时,才对尚未对上的登记别名现查。
    """
    if conn is None:
        conn = _current_conn()
        if conn is None:
            return AliasLookup(pairs=standby_map.pair(standby_map.standbys_of(_as_rows(standbys)), ()),
                               failures=(NO_SESSION,))
    standby_rows = _as_rows(standbys)
    sbs = standby_map.standbys_of(standby_rows)
    pool = tuple(aliases) if aliases is not None else _registered(conn)
    self_ip = str(getattr(conn, "data_ip", "") or "")
    known = standby_map.cached_node_names(pool, self_ip, load)
    pairs = standby_map.pair(sbs, pool, self_ip=self_ip, node_names=known)
    wanted = {str(n).strip() for n in nodes} if nodes is not None else {sb.node for sb in sbs}
    if all(p.alias for p in pairs if p.standby.node in wanted):
        return AliasLookup(pairs=pairs, remaining=standby_map.unmatched_aliases(pairs, pool, self_ip))
    targets = [a for a in standby_map.unmatched_aliases(pairs, pool, self_ip) if a.name not in known]
    targets = targets[:max(0, int(max_probes))]
    found, failures = _probe(targets, conn, make_runner or _default_runner, timeout_s) if targets else ({}, ())
    pairs = standby_map.pair(sbs, pool, self_ip=self_ip, node_names={**known, **found})
    return AliasLookup(pairs=pairs, remaining=standby_map.unmatched_aliases(pairs, pool, self_ip),
                       probed=tuple(a.name for a in targets), failures=failures)


__all__ = ["AliasLookup", "MAX_PROBES", "NO_SESSION", "PROBE_TIMEOUT_S", "probe_connection", "standby_alias_for"]
