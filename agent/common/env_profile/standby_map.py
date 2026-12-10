"""主库复制视图里的备节点 ↔ 部署时登记的实例别名(登录摘要「备节点 ↔ 实例别名」一行)。

复制视图(health.replication,建档时进 config_layer.replication.standbys)里的备节点按**节点名**
(application_name,形如 dn_xxxx)和**复制通道地址**(client_addr)出现;部署时登记的实例别名
(config.yaml 的 instance_aliases)只有别名、数据 IP、库名、说明。两边对不上,模型就不知道该
`--alias` 登录哪台备库去查回放、备库上的锁等待。

对应规则(只用已有的采集结果,不加 SQL):
1. **按地址**:client_addr 去掉掩码后与某个登记别名的 IP 相同;
2. **按节点名**:登记别名的实例此前登录过、档案里记着它的本机节点名(node_name.py,建档时采的
   pgxc_node_name),与 application_name 相同;调用方也可以直接给出「别名 → 节点名」(standby_probe.py 现查);
3. 都对不上就如实写「未能对应」,并列出还没对上的登记别名让模型自己登录核对 —— 不猜。

复制网段与业务网段分开部署时(常见),第 1 条对不上是正常的,不是配置错。

输出里**不写任何 IP**:AGENTS.md 只放行用户自己连接的实例 IP,别名的 IP、备库复制地址都不在其内
(与 login.py --list 不列 IP 同一条线);对上时写明依据是地址还是节点名即可。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from . import node_name

HEAD = "备节点 ↔ 实例别名"
SELF_HEAD = "本机节点名"
BY_ADDR = "按地址对上"
BY_NODE = "按节点名对上"
MAX_STANDBYS = 8

_SYNC_LABELS = {
    "sync": "同步备",
    "async": "异步备",
    "potential": "候选同步备",
    "quorum": "quorum 同步备",
}


@dataclass(frozen=True)
class Standby:
    """复制视图里的一台备节点。addr 是去掉掩码后的复制通道地址,只用于匹配、不输出。"""
    node: str
    addr: str
    sync_state: str
    state: str


@dataclass(frozen=True)
class Pairing:
    """一台备节点的对应结果;alias 为空 = 未能对应。"""
    standby: Standby
    alias: str = ""
    note: str = ""
    how: str = ""


def host_of(addr: Any) -> str:
    """去掉 client_addr 的掩码后缀(「地址/32」→「地址」);IPv6 的方括号一并去掉。空值得空串。"""
    text = str(addr or "").strip()
    return text.split("/", 1)[0].strip().strip("[]")


def standbys_of(replication: Optional[Mapping[str, Any]]) -> Tuple[Standby, ...]:
    """config_layer.replication → 备节点列表。没有节点名也没有地址的行丢掉(对不上任何东西)。"""
    rows = (replication or {}).get("standbys") or []
    out = []
    for row in rows[:MAX_STANDBYS]:
        if not isinstance(row, Mapping):
            continue
        node = str(row.get("application_name") or "").strip()
        addr = host_of(row.get("client_addr"))
        if node or addr:
            out.append(Standby(node=node, addr=addr, sync_state=str(row.get("sync_state") or "").strip(),
                               state=str(row.get("state") or "").strip()))
    return tuple(out)


def candidates(aliases: Iterable[Any], self_ip: str = "") -> Tuple[Any, ...]:
    """可能是备库的登记别名:除去本次登录的实例(IP 相同)。"""
    me = host_of(self_ip)
    return tuple(a for a in aliases if host_of(getattr(a, "ip", "")) != me or not me)


def _pick(sb: Standby, pool: Sequence[Any], node_names: Mapping[str, str]) -> Tuple[Optional[Any], str]:
    if sb.addr:
        hit = next((a for a in pool if host_of(a.ip) == sb.addr), None)
        if hit is not None:
            return hit, BY_ADDR
    if sb.node:
        hit = next((a for a in pool if str(node_names.get(a.name) or "").strip() == sb.node), None)
        if hit is not None:
            return hit, BY_NODE
    return None, ""


def pair(standbys: Sequence[Standby], aliases: Iterable[Any], *, self_ip: str = "",
         node_names: Optional[Mapping[str, str]] = None) -> Tuple[Pairing, ...]:
    """逐台备节点找登记别名;一个别名只对一台(先到先得),对不上的 alias 留空。"""
    pool = list(candidates(aliases, self_ip))
    names = dict(node_names or {})
    out = []
    for sb in standbys:
        hit, how = _pick(sb, pool, names)
        if hit is None:
            out.append(Pairing(standby=sb))
            continue
        pool = [a for a in pool if a is not hit]
        out.append(Pairing(standby=sb, alias=hit.name, note=str(getattr(hit, "note", "") or ""), how=how))
    return tuple(out)


def unmatched_aliases(pairings: Sequence[Pairing], aliases: Iterable[Any], self_ip: str = "") -> Tuple[Any, ...]:
    used = {p.alias for p in pairings if p.alias}
    return tuple(a for a in candidates(aliases, self_ip) if a.name not in used)


def _sync_text(sb: Standby) -> str:
    label = _SYNC_LABELS.get(sb.sync_state.lower(), sb.sync_state)
    state = "" if sb.state.lower() in ("", "streaming") else sb.state
    bits = [b for b in (label, state) if b]
    return "（%s）" % "，".join(bits) if bits else ""


def alias_text(alias: Any) -> str:
    note = str(getattr(alias, "note", "") or "").strip()
    return "%s（%s）" % (alias.name, note) if note else alias.name


def _pairing_text(p: Pairing) -> str:
    node = (p.standby.node or "（未报节点名）") + _sync_text(p.standby)
    if not p.alias:
        return "%s → 未能对应" % node
    target = "%s（%s；%s）" % (p.alias, p.note, p.how) if p.note else "%s（%s）" % (p.alias, p.how)
    return "%s → %s" % (node, target)


def _tail(pairings: Sequence[Pairing], rest: Sequence[Any]) -> str:
    if all(p.alias for p in pairings):
        return ""
    if not rest:
        return "。未能对应的备节点，登记的别名里已没有其他实例可选"
    return ("。未能对应，登记的备库别名有：%s（除本实例外、尚未对上的登记别名；复制网段与业务网段分开部署时地址对不上属正常，"
            "登录后看「主备」一行确认是备机，摘要里有「%s」时按它对）" % ("、".join(alias_text(a) for a in rest), SELF_HEAD))


def summary_line(replication: Optional[Mapping[str, Any]], aliases: Sequence[Any], *, self_ip: str = "",
                 node_names: Optional[Mapping[str, str]] = None, label: str = "") -> str:
    """主库登录摘要里的一行;没有备节点、或部署时没有登记任何别名时返回空串(不出这一行)。"""
    standbys = standbys_of(replication)
    if not standbys or not aliases:
        return ""
    pairings = pair(standbys, aliases, self_ip=self_ip, node_names=node_names)
    rest = unmatched_aliases(pairings, aliases, self_ip)
    when = "%s；" % label if label else ""
    head = ("- **%s**（%s本实例复制视图里 %d 台备节点；要查某台备库本机的日志回放、锁等待，用对应别名 `--alias <别名>` 登录）："
            % (HEAD, when, len(standbys)))
    return head + "；".join(_pairing_text(p) for p in pairings) + _tail(pairings, rest)


def node_name_of(profile: Any) -> str:
    """档案里记下的本机节点名(node_name.of_profile);没有档案或没采到时为空串。"""
    return node_name.of_profile(profile)


def cached_node_names(aliases: Iterable[Any], self_ip: str = "",
                      load: Optional[Callable[[str], Any]] = None) -> Dict[str, str]:
    """各登记别名(除本实例)此前登录时落盘的档案里的节点名:{别名: 节点名}。只读本地档案,不查库。"""
    from .store import instance_key_of, load_profile
    loader = load or load_profile
    out: Dict[str, str] = {}
    for alias in candidates(aliases, self_ip):
        # 登录别名默认进它登记的库;用户也可能 --alias <别名> --database postgres,两份档案都认
        for db in dict.fromkeys((alias.database, "postgres")):
            name = node_name_of(loader(instance_key_of(alias.ip, db)))
            if name:
                out[alias.name] = name
                break
    return out


def self_line(profile: Any) -> str:
    """备机登录摘要里的一行:本机在主库复制视图里叫什么。采不到节点名时不出。"""
    name = node_name_of(profile)
    if not name:
        return ""
    return ("- **%s**：%s（本机即主库复制视图里的备节点 %s；主库登录摘要「%s」也按这个名字列）"
            % (SELF_HEAD, name, name, HEAD))


def alias_context(conn: Any) -> dict:
    """登录 / 查看会话时给 format_login_summary 的 data_ip 与 aliases(只在 api 模式;别名是 api 模式的部署配置)。

    读不到 config.yaml(写坏了)时不出这一行,不让登录失败;登录输出里 --list 的告警会另外指出配置问题。
    """
    if getattr(conn, "driver", "") != "grmp":
        return {}
    from .. import config
    try:
        aliases = tuple(config.instance_aliases())
    except (config.ConfigError, OSError, ValueError):
        return {}
    data_ip = str(getattr(conn, "data_ip", "") or "")
    return {"data_ip": data_ip, "aliases": aliases, "node_names": cached_node_names(aliases, data_ip)}


__all__ = [
    "BY_ADDR", "BY_NODE", "HEAD", "MAX_STANDBYS", "Pairing", "SELF_HEAD", "Standby", "alias_context", "alias_text",
    "cached_node_names", "candidates", "host_of", "node_name_of", "pair", "self_line", "standbys_of", "summary_line",
    "unmatched_aliases",
]
