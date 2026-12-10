"""主库上判定「卡在备机回放」时,附一条可照抄的下一步:登录那台备库再体检(v1.6.2)。

**为什么要有。** 回放被备库上的查询挡住、max_standby_streaming_delay=-1 一直等,这些只有到备库上体检
(standby_replay + replblock)才看得到。主库这边原来只在 MEANING["replay"] 结尾说一句「连到备库跑健康检查可看到…」,
没有别名、没有命令 —— 读报告的人(模型)要自己把复制视图里的节点名对到登记别名,往往就停在主库上交了结论。

**别名怎么取。** 调登录那边的共用接口 common/env_profile/standby_probe.standby_alias_for(复制视图的节点名 → 登记别名;
先用已有结果,对不上才对尚未对上的别名逐个现查节点名,有总超时)。对上了给这台的别名;对不上把登记的备库别名都列出来,
并写明「先登录各备库,本机未回放量大的那台就是」。不写任何地址。

**只在卡在回放段时附。** 卡在网络 / 发送 / 落盘时不附,免得把人带到备库上查回放。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses
from typing import Callable, List, Optional

import replseg
from model import DimResult
from thresholds import Thresholds

LOGIN_CMD = "python3 $GSDB_SKILLS_DIR/gaussdb-login/scripts/login.py --alias %s"
HEALTH_CMD = "python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session <新句柄> --include repl"
PURPOSE = "会看本机回放是否停住、与回放冲突的长查询、max_standby_streaming_delay"
LOOKUP_TIMEOUT_S = 5.0
ANY_ALIAS = "<备库别名>"


def replay_stuck(rows, th: Thresholds) -> List[str]:
    """卡在备机回放段(超阈值、占比最大的是回放段)的备节点名,按出现顺序。"""
    out = []
    for row in rows or []:
        seg = replseg.parse(row)
        if seg is not None and seg.over(th) and seg.bottleneck() == "replay":
            out.append(str(row.get("application_name") or "").strip())
    return out


def _commands(alias: str) -> str:
    return "`%s` → `%s`" % (LOGIN_CMD % alias, HEALTH_CMD)


def step_text(node: str, lookup) -> str:
    """一台备节点的下一步。lookup 是 standby_alias_for 的结果(None = 取不到)。"""
    alias = lookup.alias_for(node) if lookup is not None else ""
    if alias:
        return "下一步：登录这台备库再体检（%s）：%s" % (PURPOSE, _commands(alias))
    names = "、".join(getattr(a, "name", str(a)) for a in (getattr(lookup, "remaining", ()) or ()))
    known = "，登记的备库别名有：%s" % names if names else ""
    return ("下一步：复制视图里的备节点 %s 没对上登记别名%s；先登录各备库再体检（%s），本机未回放量大的那台就是：%s"
            % (node or "（未报节点名）", known, PURPOSE, _commands(ANY_ALIAS)))


# 对别名要用本次的连接(现查会经中间件连别的实例)。只有入口(health.main)按 --session / -c 配好才查;
# 没配(单测、被别的技能当库调用)时不查,下一步照给、别名写占位
_LOOKUP: Optional[Callable] = None


def lookup_for(conn_name: str) -> Callable:
    """按连接名造对别名的函数(health.main 调 configure(lookup_for(...)))。"""
    def run(rows, nodes):
        from common import config
        from common.env_profile import standby_probe
        return standby_probe.standby_alias_for(rows, config.resolve(conn_name), nodes=nodes,
                                               timeout_s=LOOKUP_TIMEOUT_S)
    return run


def configure(lookup_fn: Optional[Callable]) -> None:
    global _LOOKUP
    _LOOKUP = lookup_fn


def _lookup(rows, nodes, lookup_fn: Optional[Callable]):
    fn = lookup_fn or _LOOKUP
    if fn is None:
        return None
    try:
        return fn(rows, nodes)
    except Exception:      # noqa: BLE001  信任边界:对不上别名只少给一个别名,不能让复制维度出错
        return None


def into(rows, th: Thresholds, d: DimResult, lookup_fn: Optional[Callable] = None) -> str:
    """卡在回放段的备节点:REPL_LAG 证据后面附上下一步;返回给抬头的一句(没有返回空串)。"""
    nodes = replay_stuck(rows, th)
    if not nodes:
        return ""
    lookup = _lookup(rows, nodes, lookup_fn)
    steps = {n: step_text(n, lookup) for n in nodes}
    d.findings[:] = [dataclasses.replace(f, evidence="%s。%s" % (f.evidence, steps[_node_of(f, nodes)]))
                     if f.code == "REPL_LAG" and _node_of(f, nodes) is not None else f for f in d.findings]
    return steps[nodes[0]]


def _node_of(f, nodes) -> Optional[str]:
    """REPL_LAG 的指标是「备库 <节点名> replay 延迟」(节点名按 24 字截断前的原名写)。"""
    return next((n for n in nodes if f.metric == "备库 %s replay 延迟" % n), None)
