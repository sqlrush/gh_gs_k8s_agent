"""管控 API 投影器:参数模板与实例参数。数据取 model/platform_changes(模板、平台值、修改历史、实例参数差异)与 identity.meta。

  api.gaussdb.config.templates  GET  /gaussdb/v3.2/{project_id}/configurations  GaussDB API 参考 §4.4.1
  api.gaussdb.config.instance  GET  /gaussdb/v3.2/{project_id}/instances/{id}/configurations  §4.4.2
  api.gaussdb.config.template_detail  GET  /gaussdb/v3.1/{project_id}/configurations/{config_id}  §4.4.6
  api.gaussdb.config.template_compare  POST /v3/{project_id}/configurations/comparison  §4.4.9
  api.gaussdb.config.applied_history  GET  /gaussdb/v3/{project_id}/configurations/{config_id}/applied-histories §4.4.13
  api.gaussdb.config.change_history  GET  /gaussdb/v3/{project_id}/configurations/{config_id}/histories  §4.4.14
  api.gaussdb.config.instance_difference  GET  /gaussdb/v3/{project_id}/configurations/{id}/difference  §4.4.15
  api.tpops.config.instance  GET  /gaussdb/v3.2/instances/{id}/configurations  TPOPS API 参考 §4.3.2
(GaussDB 均为 24.7.30.10 版 API 参考。)

口径:
  - 模板只有两个(platform_changes.templates):系统默认模板与本实例在用的自定义模板(名 = 实例名 + "-params")。
    假设自定义模板由默认模板复制而来,此后只经平台修改:默认模板的参数值 = 世界 params(实例配置文件的基线),
    自定义模板的参数值 = platform_values(基线 + 不晚于此刻的 via: platform 改动)。于是两个模板的比较结果正好是平台改过的参数。
  - config_id(以及比较接口的 source_id / target_id)不是这两个模板之一:回 404 DBS.200058「参数组不存在。」
    (GaussDB API 参考 24.7.30.10 错误码表 The parameter template does not exist)。
  - 参数值一律用 platform_changes.display 的平台写法(内存类写成 64MB / 16GB,整除才换);
    类型、是否重启、取值范围、说明取 identity.meta(pg_settings 同源):vartype bool / integer / real / string / enum →
    boolean / integer / float / string / list;context 为 postmaster 的需要重启,internal 的只读;
    取值范围:数值型 "min-max"(内核单位,与 pg_settings 一致),布尔 "on,off",枚举为可选值逗号分隔,字符串为空串;
    meta 里没有的参数按 string、不需重启、范围空串给。风险参数一律 false、风险说明空串(世界里没有风险参数的事实)。
  - 修改历史:只记在自定义模板上,取 param_history(via: platform、不晚于此刻),新的在前;old_value / new_value 平台写法,
    update_result SUCCESS,updated_at 照文档(Z 指时区偏移,+0800)写成带 +0800 的串。默认模板没有修改历史(空列表)。
  - 应用记录:自定义模板在实例创建时应用一次,此后每次平台修改(按时刻去重)各应用一次到本实例,全部 SUCCESS、error_code 空串,
    applied_at 带 +0800;默认模板没有直接应用到本实例的记录(空列表)。
  - 实例参数差异:取 platform_changes.differences(任一节点实际值与平台值不同即列出),instance_value 为实例实际值、
    platform_value 为平台值,都用平台写法。只有 via: sql 的改动(或单台实例上的改动)会出现在这里。
  - 实例参数:参数列表取平台值(platform_values,与修改历史同源),created = 实例创建时刻,updated = 最近一次平台修改时刻
    (没有则为创建时刻);"yyyy-MM-dd HH:mm:ss" 写法不带时区,按 UTC 写(与 platform_time.parse_time 对无时区串的理解一致)。
  - 时刻假设:默认模板创建于 T 前 400 天;实例(与自定义模板)创建于 T 前 180 天。
  - 分页:offset 是从 0 起的条数偏移,limit 默认 100(1–100)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ...api_platform import ApiPlatformError, param_error
from ..model import platform_changes as pc
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from . import _api_util as u

NO_TEMPLATE = (404, "DBS.200058", "参数组不存在。")
DATASTORE_NAME = "GaussDB"
DEFAULT_DATASTORE_VERSION = "V2.0-1.3"           # 与 api_instance / api_backup 同源:identity.datastore_version,没写用它
HA_MODE = "ha"
DEFAULT_DESCRIPTION = "Default parameter template for GaussDB centralized HA instances."
CUSTOM_DESCRIPTION = "ParamGroup for instance."
DEFAULT_TEMPLATE_AGE_S = 400 * u.DAY
INSTANCE_AGE_S = 180 * u.DAY
LIST_DEFAULT_LIMIT = 100
APPLY_SUCCESS = "SUCCESS"
TYPE_MAP = {"bool": "boolean", "integer": "integer", "real": "float", "string": "string", "enum": "list"}
NUMERIC_TYPES = ("integer", "real")
RESTART_CONTEXTS = ("postmaster",)
READONLY_CONTEXTS = ("internal",)
BOOL_RANGE = "on,off"


# -- 模板与时刻 ------------------------------------------------------------------------

def _plain_utc(st, t: float) -> str:
    """不带时区的 "yyyy-mm-dd hh:mm:ss",按 UTC。"""
    return pt.iso_z(st, t).replace("T", " ").rstrip("Z")


def _version(st) -> str:
    ident = st.model.doc.section("identity") or {}
    return str(ident.get("datastore_version") or DEFAULT_DATASTORE_VERSION)


def _template(st, config_id: Any, key: str = "config_id") -> pc.Template:
    if config_id in (None, ""):
        raise param_error(key)
    hit = next((x for x in pc.templates(st) if x.config_id == str(config_id)), None)
    if hit is None:
        raise ApiPlatformError(*NO_TEMPLATE)
    return hit


def _created(tpl: pc.Template) -> float:
    return -(INSTANCE_AGE_S if tpl.user_defined else DEFAULT_TEMPLATE_AGE_S)


def instance_created() -> float:
    """实例(与自定义模板)创建的场景时刻。"""
    return -INSTANCE_AGE_S


def _last_edit(st) -> Optional[float]:
    edits = pc.param_history(st, st.t)
    return edits[0].at if edits else None


def _updated(st, tpl: pc.Template) -> float:
    last = _last_edit(st) if tpl.user_defined else None
    return last if last is not None else _created(tpl)


def _values(st, tpl: pc.Template) -> Dict[str, str]:
    """模板里的参数原值(内核写法):默认模板 = 世界基线;自定义模板 = 平台值。"""
    return pc.platform_values(st, st.t) if tpl.user_defined else dict(st.model.identity.params)


# -- 参数行 --------------------------------------------------------------------------

def _meta(st, name: str) -> Mapping[str, Any]:
    return st.model.identity.meta.get(name) or {}


def _range(meta: Mapping[str, Any]) -> str:
    kind = str(meta.get("vartype") or "")
    if kind in NUMERIC_TYPES and meta.get("min_val") not in (None, "") and meta.get("max_val") not in (None, ""):
        return "%s-%s" % (meta["min_val"], meta["max_val"])
    if kind == "bool":
        return BOOL_RANGE
    if kind == "enum":
        return str(meta.get("enumvals") or "").strip("{}")
    return ""


def _common(st, name: str, raw: str) -> Dict[str, Any]:
    meta = _meta(st, name)
    return {"value": pc.display(st, name, raw), "type": TYPE_MAP.get(str(meta.get("vartype") or ""), "string"),
            "description": str(meta.get("short_desc") or ""),
            "restart": str(meta.get("context") or "") in RESTART_CONTEXTS,
            "readonly": str(meta.get("context") or "") in READONLY_CONTEXTS, "range": _range(meta)}


def _instance_row(st, name: str, raw: str) -> Dict[str, Any]:
    c = _common(st, name, raw)
    return {"name": name, "value": c["value"], "type": c["type"], "description": c["description"],
            "restart_required": c["restart"], "value_range": c["range"], "risk_description": "",
            "is_risk_parameter": False}


def _template_row(st, name: str, raw: str) -> Dict[str, Any]:
    c = _common(st, name, raw)
    return {"name": name, "value": c["value"], "need_restart": c["restart"], "readonly": c["readonly"],
            "value_range": c["range"], "data_type": c["type"], "description": c["description"],
            "risk_description": "", "is_risk_parameter": False}


# -- 模板列表、详情、比较 ------------------------------------------------------------------

def _summary(st, tpl: pc.Template) -> Dict[str, Any]:
    return {"id": tpl.config_id, "name": tpl.name,
            "description": CUSTOM_DESCRIPTION if tpl.user_defined else DEFAULT_DESCRIPTION,
            "created": _plain_utc(st, _created(tpl)), "updated": _plain_utc(st, _updated(st, tpl)),
            "datastore_version": _version(st), "datastore_name": DATASTORE_NAME, "ha_mode": HA_MODE,
            "user_defined": tpl.user_defined}


def templates(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    items = [_summary(st, x) for x in pc.templates(st)]
    return {"count": len(items), "configurations": u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT)}


def template_detail(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    tpl = _template(st, typed.get("config_id"))
    values = _values(st, tpl)
    return {"id": tpl.config_id, "name": tpl.name,
            "description": CUSTOM_DESCRIPTION if tpl.user_defined else DEFAULT_DESCRIPTION,
            "engine_version": _version(st), "instance_mode": HA_MODE,
            "created_at": pt.iso_offset(st, _created(tpl)), "updated_at": pt.iso_offset(st, _updated(st, tpl)),
            "configuration_parameters": [_template_row(st, k, values[k]) for k in sorted(values)]}


def template_compare(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    source = _values(st, _template(st, typed.get("source_id"), "source_id"))
    target = _values(st, _template(st, typed.get("target_id"), "target_id"))
    out = []
    for name in sorted(set(source) | set(target)):
        a, b = pc.display(st, name, source.get(name, "")), pc.display(st, name, target.get(name, ""))
        if a != b:
            out.append({"name": name, "source_value": a, "target_value": b})
    return {"differences": out}


# -- 修改历史、应用记录 ------------------------------------------------------------------

def _history_item(st, e: pc.ParamEdit) -> Dict[str, Any]:
    return {"parameter_name": e.name, "old_value": pc.display(st, e.name, e.old),
            "new_value": pc.display(st, e.name, e.new), "update_result": APPLY_SUCCESS,
            "updated_at": pt.iso_offset(st, e.at)}


def change_history(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    tpl = _template(st, typed.get("config_id"))
    items = [_history_item(st, e) for e in pc.param_history(st, st.t)] if tpl.user_defined else []
    return {"histories": u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT), "total_count": len(items)}


def applied_times(st) -> List[float]:
    """自定义模板应用到本实例的时刻(新的在前):实例创建时一次,此后每次平台修改一次(同一时刻只算一次)。"""
    times = {round(e.at, 3) for e in pc.param_history(st, st.t)} | {instance_created()}
    return sorted(times, reverse=True)


def applied_history(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    tpl = _template(st, typed.get("config_id"))
    ids = pn.ids(st)
    items = [{"instance_id": ids.instance_id, "instance_name": ids.instance_name, "apply_result": APPLY_SUCCESS,
              "applied_at": pt.iso_offset(st, at), "error_code": ""}
             for at in (applied_times(st) if tpl.user_defined else [])]
    return {"histories": u.page(items, typed, default_limit=LIST_DEFAULT_LIMIT), "total_count": len(items)}


# -- 实例参数与差异 ----------------------------------------------------------------------

def _instance_times(st) -> Tuple[float, float]:
    last = _last_edit(st)
    return instance_created(), last if last is not None else instance_created()


def config_instance(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    values = pc.platform_values(st, st.t)
    created, updated = _instance_times(st)
    return {"created": _plain_utc(st, created), "updated": _plain_utc(st, updated),
            "datastore_version": _version(st), "datastore_name": DATASTORE_NAME,
            "configuration_parameters": [_instance_row(st, k, values[k]) for k in sorted(values)]}


def instance_difference(st, typed: Mapping[str, Any], request) -> Dict[str, Any]:
    u.check_instance(st, typed.get("instance_id"))
    return {"differences": [{"name": name, "instance_value": actual, "platform_value": plat}
                            for name, actual, plat in pc.differences(st, st.t)]}


API_PROJECTORS = {
    "api.gaussdb.config.templates": templates,
    "api.gaussdb.config.template_detail": template_detail,
    "api.gaussdb.config.template_compare": template_compare,
    "api.gaussdb.config.instance": config_instance,
    "api.gaussdb.config.instance_difference": instance_difference,
    "api.gaussdb.config.change_history": change_history,
    "api.gaussdb.config.applied_history": applied_history,
    "api.tpops.config.instance": config_instance,
}
