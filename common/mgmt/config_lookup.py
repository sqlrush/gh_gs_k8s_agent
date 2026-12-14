"""本实例所用参数模板的 id:查参数修改历史(api.gaussdb.config.change_history)要它,而实例列表不给
configuration_id(GaussDB API 参考「查询数据库实例列表」的响应字段里没有,只有创建实例、恢复到新实例的响应里有)。按下面的顺序找,一次会话只找一次:

1. 实例列表里有 configuration_id / config_id 就用(个别版本给);
2. 参数模板列表(api.gaussdb.config.templates)里名为「<实例名>-params」的模板 —— 平台给实例建自定义模板的默认命名;
3. 还没有,逐个看自定义模板的应用记录(api.gaussdb.config.applied_history),应用到本实例且成功的,取最近一次应用的。

找不到时不猜:交回卡住那一步的状态(没开通 / 平台报错 / 超时照实;都查了还对不上记 bad_params)和一句说明,
由调用方记在自己的接口名下。

**辅助接口不单独记覆盖账本。** 它们只是前置查询:某个模板的应用记录没取到、但别的路径拿到了 id,参数修改历史照样查成了,
不该在「查不了的部分」里多出一条;都没拿到时,由参数修改历史记一笔「没查」,note 写明卡在哪一步。
"""
from __future__ import annotations

import dataclasses
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ..grmp.errors import BAD_PARAMS, NOT_ENABLED
from . import apis, clock as _clock, flatten
from .instance import InstanceInfo
from .session import MgmtSession

TEMPLATE_SUFFIX = "-params"
PAGE_SIZE = 100
MAX_PAGES = 5                    # 500 个模板还翻不完的环境少见,再翻只是白耗时
MAX_APPLIED_PROBES = 10          # 按名字对不上时,最多看这么多个自定义模板的应用记录
APPLY_OK = frozenset({"", "SUCCESS", "SUCCEEDED", "COMPLETED"})


@dataclasses.dataclass(frozen=True)
class ConfigRef:
    """找模板 id 的结果:config_id 非空即找到,how 说明从哪来;找不到时 status / note 说明卡在哪。"""

    config_id: str = ""
    how: str = ""
    status: str = ""
    note: str = ""


def find(s: MgmtSession, info: InstanceInfo) -> ConfigRef:
    """本实例参数模板的 id(会话内只找一次)。"""
    return s.memo("config_ref:%s" % info.instance_id, lambda: _resolve(s, info))


def _resolve(s: MgmtSession, info: InstanceInfo) -> ConfigRef:
    if info.config_id:
        return ConfigRef(info.config_id, "实例列表的 configuration_id")
    templates, stop = _templates(s)
    if stop is not None:
        return stop
    wanted = info.name + TEMPLATE_SUFFIX if info.name else ""
    named = [t for t in templates if wanted and str(t.get("name") or "") == wanted and t.get("id")]
    if named:
        return ConfigRef(str(named[0]["id"]), "参数模板列表里名为 %s 的模板" % wanted)
    return _by_applied(s, info, templates, wanted)


def _templates(s: MgmtSession) -> Tuple[List[Mapping[str, Any]], Optional[ConfigRef]]:
    """翻页取全部参数模板。没开通 / 某页失败时交回 ConfigRef(失败已记账)。"""
    api = apis.G_CONFIG_TEMPLATES
    if s.pick(api) is None:              # 不记账的开通判断(见模块说明)
        return [], ConfigRef(status=NOT_ENABLED, note="参数模板列表接口(%s)本环境未开通" % api)
    found: List[Mapping[str, Any]] = []
    for page in range(MAX_PAGES):
        res = s.fetch(api, {"offset": page * PAGE_SIZE, "limit": PAGE_SIZE})
        if not res.ok:
            return [], ConfigRef(status=res.status, note="查参数模板列表没成功(%s)" % res.note)
        items = flatten.records(res.raw, "configurations")
        found.extend(items)
        if len(items) < PAGE_SIZE:
            break
    return found, None


def _by_applied(s: MgmtSession, info: InstanceInfo, templates: Sequence[Mapping[str, Any]],
                wanted: str) -> ConfigRef:
    """按名字对不上:看自定义模板的应用记录,取最近一次成功应用到本实例的那个模板。"""
    api = apis.G_CONFIG_APPLIED
    head = "参数模板列表(%d 个)里没有名为 %s 的模板" % (len(templates), wanted or "<实例名>-params")
    custom = [t for t in templates if t.get("id") and t.get("user_defined") is not False][:MAX_APPLIED_PROBES]
    if not custom:
        return ConfigRef(status=BAD_PARAMS, note=head + ",也没有自定义模板可查应用记录")
    if s.pick(api) is None:
        return ConfigRef(status=NOT_ENABLED, note=head + ",模板应用记录接口(%s)本环境未开通" % api)
    hits: List[Tuple[str, str]] = []
    failure = None
    for tpl in custom:
        res = s.fetch(api, {"config_id": str(tpl["id"]), "offset": 0, "limit": PAGE_SIZE})
        if not res.ok:
            failure = failure or res
            continue
        hits.extend((_clock.to_db(h.get("applied_at"), s.clock) or "", str(tpl["id"]))
                    for h in flatten.records(res.raw, "histories") if _applied_here(h, info))
    if hits:
        at, cid = max(hits)
        return ConfigRef(cid, "模板应用记录(最近一次应用到本实例:%s)" % (at or "时间不明"))
    if failure is not None:
        return ConfigRef(status=failure.status, note=head + ",查模板应用记录没成功(%s)" % failure.note)
    return ConfigRef(status=BAD_PARAMS, note=head + ",看了 %d 个自定义模板的应用记录,都没有成功应用到本实例的"
                     % len(custom))


def _applied_here(history: Mapping[str, Any], info: InstanceInfo) -> bool:
    return (str(history.get("instance_id") or "") == info.instance_id
            and str(history.get("apply_result") or "").strip().upper() in APPLY_OK)


__all__: List[str] = ["ConfigRef", "find"]
