"""平台监控指标的单位:平台读数写进事实、告警核实与拐点的摘要时带上单位(百分比写成「35.8%」)。

**为什么要有。** 平台曲线的值只是数(35.8),摘要不带单位,写作时自然补成「35.8%」,数字就和台账对不上出处;
读的人也分不清 35.8 是百分比、个数还是 MB/s。

单位从哪来(不猜):
  1. 平台「查询监控指标分组」(api.tpops.monitor.metric_groups)给的单位原文。一次会话只查一次(会话 memo);
     它是辅助查询 —— 与参数模板 id 的辅助查询同一规矩 —— 只 fetch、不记覆盖账本:没取到只是不带单位,
     不该在「查不了的部分」里多出一条。平台的 Count / Count/s 写成「个」「次/秒」,其余照原文。
  2. 取不到时按指标名常量表补:名字以 _usage / _ratio 结尾的是百分比;几个会话数、IOPS 指标按名字写明的含义。
  3. 再取不到就不带单位(文档没写单位的,如响应时间 P95,不猜)。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

MEMO_KEY = "inspect.metric_units"
TRANSLATE = {"count": "个", "count/s": "次/秒", "percent": "%"}
FALLBACK: Mapping[str, str] = {
    "sys069_iops": "次/秒",
    "rds143_gaussv5_online_session": "个",
    "rds117_gaussv5_active_session": "个",
    "rds118_gaussv5_wait_session": "个",
    "rds195_gaussv5_locks_session": "个",
}
PERCENT_SUFFIXES = ("_usage", "_ratio")


def _clean(unit: Any) -> str:
    text = str(unit or "").strip()
    return TRANSLATE.get(text.lower(), text)


def _fetch(session: Any) -> Dict[str, str]:
    """查一次指标分组(不记账)。没开通、报错、会话不支持时返回空表。"""
    try:
        from ..mgmt import apis, flatten
        from ..mgmt.metrics import GROUPS
    except ImportError:
        return {}
    pick, fetch = getattr(session, "pick", None), getattr(session, "fetch", None)
    if pick is None or fetch is None or not pick(apis.T_METRIC_GROUPS):
        return {}
    try:
        res = fetch(apis.T_METRIC_GROUPS, {"name": list(GROUPS)})
    except Exception:                 # noqa: BLE001 —— 单位只是锦上添花:取不到就按常量表,不让取证失败
        return {}
    if not getattr(res, "ok", False):
        return {}
    return {str(m.get("name")): _clean(m.get("unit"))
            for g in flatten.records(res.raw, "series") for m in flatten.records(g, "metrics")
            if m.get("name") and _clean(m.get("unit"))}


def platform_units(session: Any) -> Mapping[str, str]:
    """本会话里平台给的「指标名 → 单位」(一次会话只查一次);没有管控会话或没取到为空表。"""
    if session is None:
        return {}
    memo = getattr(session, "memo", None)
    if memo is None:
        return _fetch(session)
    try:
        return memo(MEMO_KEY, lambda: _fetch(session))
    except Exception:                 # noqa: BLE001
        return {}


def unit_of(metric: str, units: Optional[Mapping[str, str]] = None) -> str:
    """一个指标的单位:平台给的优先,其次常量表,都没有为空串(不猜)。"""
    name = str(metric or "").strip()
    given = (units or {}).get(name)
    if given:
        return given
    if name in FALLBACK:
        return FALLBACK[name]
    return "%" if name.lower().endswith(PERCENT_SUFFIXES) else ""


def attach(value_text: str, unit: str) -> str:
    """数后面接单位,不加空格(「35.8%」「160个」「12.5MB/s」);没有单位原样返回。"""
    return "%s%s" % (value_text, unit or "")


__all__ = ["attach", "platform_units", "unit_of"]
