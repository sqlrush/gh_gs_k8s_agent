#!/usr/bin/env python3
"""生成管控 API 登记(agent/scripts/registry/api/<product>/<名>.yaml):附录 A 定范围,接口目录给字段。

    python3 agent/tools/gen_api_registry.py            # 生成或更新
    python3 agent/tools/gen_api_registry.py --check    # 只比对;有文件缺失、过期或多余时退出码 1

为什么生成而不是手写:104 个接口的参数位置、类型、必填和敏感响应字段都在接口目录(catalog.yaml,逐条对过 PDF)
里,手抄既慢又容易漏掉 download_url 这类必须剔除的字段;客户端适配层和 mock 也按同一条规则从目录取参数名,
由程序生成才能保证三边一致。规则(巡检镜像设计 §4.2,格式见 common/grmp/api_entry.py):

- 参数:project_id 由 GRMP 填,不声明;其余路径参数 in: path;查询参数 in: query;请求体参数 in: body,
  a[].b 写成 path: "a[0].b",key 取叶子名;整体是对象或对象数组的父字段不单独声明,只声明子字段。
  key 一律小写蛇形;重名时加父字段前缀,没有父字段时加位置前缀(请求体里与路径同名的 instance_id → body_instance_id)。
- 类型:String → STRING;Integer/Long/int → INTEGER,描述写明毫秒时间戳的 → EPOCH_MS;查询串里的 String 若描述写明
  毫秒时间戳也按 EPOCH_MS(查询串里整数和字符串没有差别);请求体里的 String 一律 STRING(JSON 类型要和文档一致);
  Array of strings / Array → STRING_LIST;Boolean → BOOLEAN;「文档未说明」按描述判断,判不了用 STRING。
- 只读:目录 readonly 不是 true 的接口、声明了会触发动作的参数,一律报错不生成。固定值只在必要时写,写明原因。
- 响应:keep 取响应字段的顶层字段(顶层是数组时留空 = 全回);任何一段键名命中 api_entry.SENSITIVE_KEY 的路径进 drop。
- 限制:timeout_s 一律 10;带起止时间参数的写 max_window_hours(监控指标 24,其余记录查询 168,目录写了更小跨度取更小),
  起止参数不叫 start_time/end_time 时同时写 window: [起, 止]。

输出确定:同样的输入逐字节得到同样的文件;每个文件先按 api_entry 解析校验、再与预期数据逐项比对,不合格就不写。
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import pathlib
import re
import sys
import types
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

AGENT = pathlib.Path(__file__).resolve().parents[1]
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))

from common.grmp import api_entry  # noqa: E402

REPO = AGENT.parent
# 附录 A 已随设计文档入库(与交付前定稿的清单逐行相同),默认读仓库里的这份,生成可在任何检出上复现
DEFAULT_APPENDIX = REPO / "docs" / "specs" / "2026-12-11-v1.7.0-巡检镜像设计.md"
CATALOG_ENV = "HW_API_CATALOG"
DEFAULT_CATALOG_PARTS = ("hw-api-catalog", "out", "catalog.yaml")
DEFAULT_OUT = AGENT / "scripts" / "registry" / "api"

TIMEOUT_S = 10
RECORD_WINDOW_HOURS = 168                      # 告警、操作日志、任务、慢 SQL 这类记录查询
WINDOW_HOURS = {"api.tpops.monitor.metrics": 24}   # 监控指标:分钟级曲线,一次一天足够定位拐点
PRODUCT_LABEL = {"gaussdb": "GaussDB", "tpops": "TPOPS"}
LOCATION_LABEL = {"path": "路径", "query": "查询串", "body": "请求体"}
LOCATIONS = ("path", "query", "body")
UNKNOWN = "文档未说明"
NEW_VERSION_MARK = "（新版）"
SAME_AS_LEFT = "同左"
NEW_VERSION_NOTE = "仅 25.1.32 文档有此接口,现场版本不支持时按未开通处理"
OPTIONAL_GUESS_NOTE = "(必填性文档未写明,按选填登记)"
NO_PAGING_NOTE = "无分页,调用方须缩短时间窗"
_SLOWSQL_DETAIL_NOTES = (
    "各版本文档的请求参数都没有 offset/limit 或 page_no/page_size,一次返回时间窗内这条 SQL 的全部执行记录,"
    "total 是总条数", NO_PAGING_NOTE)
# 全角标点折成半角:与仓库现有登记、注释的写法一致(「、」「。」保留)
_HALF = str.maketrans({"，": ",", "（": "(", "）": ")", "：": ":", "；": ";"})

_INT_TYPES = frozenset({"integer", "long", "int"})
_LIST_TYPES = frozenset({"array of strings", "array"})
_CONTAINER_TYPES = frozenset({"object", "array of objects"})
# 只读兜底:这些参数名意味着「让平台做事」,出现即拒绝(slow-sql-execute-node 的 action 已改成固定值)
_ACTION_KEY = re.compile(r"^(action|operation|op|command|cmd|switch|trigger|collect)$")
_WINDOW_START = re.compile(r"^(start|begin)_time(_utc)?$|_time_start$")
_WINDOW_END = re.compile(r"^end_time(_utc)?$|_time_end$")
_DECLARED_SPAN = re.compile(r"跨度[^。]*?(\d+)\s*(天|小时)")
_SNAKE_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SOURCE_RE = re.compile(
    r"^(?P<prod>GaussDB|TPOPS)-(?P<ver>[0-9.]+)-API参考(?:-HCS)?\.pdf §(?P<sec>[0-9.]+) (?P<chap>.+?)[，,]PDF 第")
_CATEGORY_RE = re.compile(r"^\*\*(?P<cat>[^*（]+)（(?P<count>\d+)）\*\*\s*$")
_ROW_RE = re.compile(
    r"^\|\s*(?P<star>★?)\s*\|\s*`(?P<name>api\.[a-z0-9_.]+)`\s*\|\s*(?P<plat>[GT])\s*·\s*(?P<title>.+?)\s*\|"
    r"\s*`(?P<method>GET|POST)\s+(?P<path>[^`\s]+)`\s*\|\s*(?P<use>.+?)\s*\|\s*$")
_NOTE_RE = re.compile(r"【(?P<note>[^】]+)】")
_APPENDIX_HEAD = "## 附录 A"
_PLAT = {"G": "gaussdb", "T": "tpops"}
_FLOW_UNSAFE = re.compile(r"[,\[\]{}#]|: ")


class GenError(Exception):
    """输入不合格或生成结果过不了校验。生成中止,不写任何文件。"""


# -- 例外表 -------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Fixed:
    field: str          # 目录里的字段名;GET 进查询串、POST 进请求体
    value: Any
    reason: str         # 写进登记文件的注释


@dataclasses.dataclass(frozen=True)
class Override:
    """规则覆盖不到的地方逐条写明原因。键都是目录里的字段名。"""
    fixed: Tuple[Fixed, ...] = ()
    keep_all: bool = False                              # response.keep 留空(全回):返回形式文档没写清
    notes: Tuple[str, ...] = ()                         # 追加进 description 的联调提示
    param_desc: Tuple[Tuple[str, str], ...] = ()        # 目录描述不全时改写参数说明(类型判断随之生效)
    required: Tuple[Tuple[str, bool], ...] = ()         # 目录必填写「文档未说明」时的裁定
    window: Tuple[str, str, str] = ()                   # 有多组起止参数时选哪组:(起, 止, 原因);原因写进登记注释


OVERRIDES: Mapping[str, Override] = types.MappingProxyType({
    "api.gaussdb.instance.list": Override(fixed=(Fixed(
        "datastore_type", "GaussDB", "只看 GaussDB 实例:同一平台可能纳管多种引擎,按 dataIp 匹配实例时不能混进别的"),)),
    "api.tpops.monitor.metrics": Override(fixed=(Fixed(
        "is_latest_point_only", "false", "要时间窗内的整段曲线做拐点定位,不能只取最近一个点"),)),
    "api.gaussdb.slowsql.nodes": Override(fixed=(Fixed(
        "action", "slow", "文档写明只支持 slow;固定后智能体既不用传也改不了"),)),
    "api.tpops.slowsql.nodes": Override(fixed=(Fixed(
        "action", "slow", "本接口只用来查慢 SQL 的执行节点,文档写明慢 SQL 取 slow"),)),
    "api.gaussdb.wdr.download": Override(keep_all=True, notes=(
        "登记不做顶层字段筛选(keep 留空),敏感键名仍由 GRMP 兜底剔除",
        "job_id 的位置文档前后不一(参数表在查询串、请求示例在请求体),按参数表登记,联调时核对")),
    "api.tpops.wdr.download": Override(keep_all=True, notes=(
        "三个版本的成功示例都是 {},响应表只列了异常字段;登记不做顶层字段筛选(keep 留空),敏感键名仍由 GRMP 兜底剔除",)),
    "api.tpops.instance.components": Override(notes=(
        "文档响应表是顶层数组、示例是含 nodes 的对象,登记不做顶层字段筛选,联调时按实际返回核对",)),
    "api.tpops.instance.features": Override(notes=(
        "25.1.32 文档请求头表写 X-Auth-Token,与 TPOPS 通用的 X-Mini-Token 不一致,联调时核对",)),
    "api.tpops.backup.config": Override(notes=(
        "24.7.30.10 文档请求头表写 X-Auth-Token,与 TPOPS 通用的 X-Mini-Token 不一致,联调时核对",)),
    "api.gaussdb.sql_limit.tasks": Override(required=(("task_id", False),), notes=(
        "task_id 在 24.7.30.10 的 URI 参数表标为必选,但路径没有占位、查询表与示例都没有;按选填查询参数登记,联调时核对",)),
    "api.tpops.topsql.list": Override(param_desc=(
        ("start_time", "起始时间,ISO 8601 UTC 字符串,如 2023-09-07T09:11:39.86Z(取自文档请求示例)"),
        ("end_time", "结束时间,ISO 8601 UTC 字符串,如 2023-09-08T11:11:39.866Z(取自文档请求示例)")), notes=(
        "25.1.32 路径改为 POST /v3/instances/{instance_id}/top-sqls",)),
    "api.tpops.wdr.results": Override(param_desc=(
        ("start_time", "查询开始时间,格式 yyyy-mm-ddThh:mm:ssZ,如 2024-03-15T17:20:33+0800,+ 须编码为 %2B"),
        ("end_time", "查询结束时间,格式 yyyy-mm-ddThh:mm:ssZ,如 2024-03-16T17:20:33+0800,+ 须编码为 %2B"))),
    "api.gaussdb.inspection.records": Override(param_desc=(
        ("inspection_start_time_range.start_time", "巡检执行开始时间,毫秒时间戳,如 1705892651000"),
        ("inspection_start_time_range.end_time", "巡检执行结束时间,毫秒时间戳,如 1705892651000"))),
    "api.tpops.inspection.records": Override(param_desc=(
        ("inspection_start_time_range[].start_time", "巡检执行开始时间,毫秒时间戳的字符串,如 1705892651000"),
        ("inspection_start_time_range[].end_time", "巡检执行结束时间,毫秒时间戳的字符串,如 1705892651000"))),
    "api.gaussdb.wdr.results": Override(notes=(
        "文档请求示例把路径写成 wdr-snapshot,以 URI 的 wdr-snapshots 为准,联调时核对",)),
    "api.tpops.backup.detail": Override(notes=(
        "job_id 与 backup_id 至少给一项;25.1.32 文档参数表列在请求体、GET 示例在查询串,按示例登记为查询参数",)),
    "api.tpops.backup.restore_detail": Override(notes=(
        "25.1.32 文档把 job_id 列在请求体参数表、GET 示例在查询串,按示例登记为查询参数",)),
    "api.gaussdb.plugin.extensions": Override(notes=(
        "文档参数表把 plugin_name、db_name 列在请求体,GET 示例在查询串,按示例登记为查询参数",)),
    "api.tpops.monitor.metric_groups": Override(notes=(
        "name 是列表,查询串里按重复键展开(name=A&name=B);文档示例只传一个分组",)),
    "api.tpops.inspection.tasks": Override(window=(
        "last_execute_time_start", "last_execute_time_end",
        "三组起止参数里按上次执行时间限跨度:巡检里查的是漏巡、任务没跑,看的是最近执行过哪些任务;"
        "创建时间、下次执行时间两组照常可传,跨度由平台判")),
    "api.gaussdb.slowsql.detail": Override(notes=_SLOWSQL_DETAIL_NOTES),
    "api.tpops.slowsql.detail": Override(notes=_SLOWSQL_DETAIL_NOTES),
})
_NO_OVERRIDE = Override()


@dataclasses.dataclass(frozen=True)
class DocFields:
    """接口目录的 response_fields 是筛选过的子集;这里补各版本文档响应表里有、目录没列的字段(错误码表除外)。"""
    keep: Tuple[str, ...] = ()      # 补进 response.keep 的顶层字段
    drop: Tuple[str, ...] = ()      # 补进 response.drop 的敏感路径(按 sensitive_prefix 截好)


# 分页计数(total_count/count/total/limit/offset/total_page)不能丢:巡检靠它判断记录是否只取到了一部分。
# 其余是小的标量(版本、时间、实例名等),对象与时间信息槽用得上。目录补列了哪个字段,生成器会报错要求从这里删掉。
_PAGED = ("total_count",)
DOC_FIELDS: Mapping[str, DocFields] = types.MappingProxyType({
    "api.gaussdb.backup.config": DocFields(("default_backup_method", "default_backup_media_type",
                                            "backup_parallel_degree")),          # 仅 25.1.32
    "api.gaussdb.config.applied_history": DocFields(_PAGED),
    "api.gaussdb.config.change_history": DocFields(_PAGED),
    "api.gaussdb.config.instance": DocFields(("datastore_name", "created")),
    "api.gaussdb.config.template_detail": DocFields(("description", "instance_mode", "created_at", "updated_at")),
    "api.gaussdb.config.templates": DocFields(("count",)),
    "api.gaussdb.db.users": DocFields(_PAGED, ("users[].attribute.rolpassworddeadline",)),
    "api.gaussdb.dr.monitor": DocFields(("dest_disaster_status",)),
    "api.gaussdb.ffic.files": DocFields(drop=("ffic_log_file_infos[].download_status",)),
    "api.gaussdb.inspection.item_results": DocFields(("total_count", "instance_id", "start_time", "end_time")),
    "api.gaussdb.inspection.records": DocFields(_PAGED),
    "api.gaussdb.log.persistence_status": DocFields(("instance_name", "cluster_mode", "file_save_days"),
                                                    ("obs_bucket.url", "current_nodes[].obs_bucket.url")),
    "api.gaussdb.resource.pools": DocFields(_PAGED),
    "api.gaussdb.slowsql.detail": DocFields(("total",)),
    "api.gaussdb.sql_limit.tasks": DocFields(("limit", "offset", "total_count")),
    "api.gaussdb.sql_limit.templates": DocFields(("limit", "offset")),
    "api.gaussdb.task.list": DocFields(_PAGED),
    "api.gaussdb.tenant.config": DocFields(("created", "datastore_version", "datastore_name")),
    "api.tpops.agent.list": DocFields(("instance_list",)),                        # 仅 24.1.30
    "api.tpops.alarm.records": DocFields(_PAGED),
    "api.tpops.backup.config": DocFields(("backup_parallel_degree",)),            # 仅 25.1.32
    "api.tpops.config.instance": DocFields(("datastore_name", "created")),
    "api.tpops.db.relation_locks": DocFields(("rel_lock_count", "row_lock_count", "other_lock_count")),
    "api.tpops.db.users": DocFields(_PAGED, ("users[].attribute.rolpassworddeadline",)),
    "api.tpops.inspection.item_results": DocFields(("total_count", "instance_id", "start_time", "end_time")),
    "api.tpops.inspection.items": DocFields(_PAGED),
    "api.tpops.inspection.records": DocFields(_PAGED),
    "api.tpops.inspection.scenes": DocFields(_PAGED),
    "api.tpops.inspection.task_detail": DocFields(("inspection_time", "task_start_time", "inspection_day")),
    "api.tpops.inspection.tasks": DocFields(_PAGED),
    "api.tpops.slowsql.detail": DocFields(("total",)),
    "api.tpops.sql_limit.tasks": DocFields(("limit", "offset", "total_count")),
    "api.tpops.sql_limit.templates": DocFields(("limit", "offset")),
    "api.tpops.topsql.list": DocFields(("limit", "offset", "total_page")),
    "api.tpops.wdr.results": DocFields(drop=("wdr_snapshots[].download_url",)),  # 仅 24.1.30
})
_NO_DOC = DocFields()


# -- 输入 ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class AppendixRow:
    name: str
    core: bool
    category: str
    title: str
    new: bool
    method: str
    path: str
    purpose: str
    note: str


def half(text: Any) -> str:
    """全角逗号、括号、冒号、分号折成半角,去掉首尾空白。"""
    return str(text or "").translate(_HALF).strip()


def _strip_period(text: str) -> str:
    return text.rstrip("。").strip()


def parse_appendix(text: str) -> Tuple[AppendixRow, ...]:
    """附录 A 的表格行。给设计文档时只读「## 附录 A」之后的部分;每个分类的条数须与标题里的数一致。"""
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(_APPENDIX_HEAD)), 0)
    rows: List[AppendixRow] = []
    expected: Dict[str, int] = {}
    category = ""
    for line in lines[start:]:
        head = _CATEGORY_RE.match(line)
        if head:
            category = head.group("cat").strip()
            expected = {**expected, category: int(head.group("count"))}
            continue
        m = _ROW_RE.match(line)
        if m:
            rows.append(_appendix_row(m, category))
    _check_appendix(rows, expected)
    return _resolve_same_as_left(rows)


def _resolve_same_as_left(rows: Sequence[AppendixRow]) -> Tuple[AppendixRow, ...]:
    """附录里 T 行的备注写「同左」指同分类里前一条 G 行的备注;单独成文时换成原文,免得说明里只剩「同左」。"""
    out: List[AppendixRow] = []
    for row in rows:
        if row.note == SAME_AS_LEFT:
            prev = next((r for r in reversed(out) if r.category == row.category and r.note), None)
            if prev is None:
                raise GenError("附录行 %s 的备注写「同左」,但同分类前面没有可引用的备注" % row.name)
            row = dataclasses.replace(row, note=prev.note)
        out.append(row)
    return tuple(out)


def _appendix_row(m: "re.Match[str]", category: str) -> AppendixRow:
    if not category:
        raise GenError("附录行 %s 出现在任何分类标题之前" % m.group("name"))
    name, raw_title = m.group("name"), m.group("title")
    if name.split(".")[1] != _PLAT[m.group("plat")]:
        raise GenError("附录行 %s 的平台标记 %s 与名字不一致" % (name, m.group("plat")))
    note = _NOTE_RE.search(m.group("use"))
    return AppendixRow(
        name=name, core=m.group("star") == "★", category=half(category),
        title=half(raw_title.replace(NEW_VERSION_MARK, "")), new=NEW_VERSION_MARK in raw_title,
        method=m.group("method"), path=m.group("path"),
        purpose=half(_NOTE_RE.sub("", m.group("use"))), note=half(note.group("note")) if note else "")


def _check_appendix(rows: Sequence[AppendixRow], expected: Mapping[str, int]) -> None:
    if not rows:
        raise GenError("附录里没有找到任何接口行")
    names = [r.name for r in rows]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise GenError("附录里重复出现:%s" % ", ".join(dup))
    for cat, count in expected.items():
        got = sum(1 for r in rows if r.category == half(cat))
        if got != count:
            raise GenError("附录分类「%s」标题写 %d 个,表里有 %d 行" % (cat, count, got))


def load_catalog(path: pathlib.Path) -> Dict[str, Mapping[str, Any]]:
    try:
        raw = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise GenError("读接口目录 %s 失败:%s" % (path, exc)) from exc
    if not isinstance(raw, list) or not all(isinstance(x, dict) and x.get("id") for x in raw):
        raise GenError("接口目录 %s 须为带 id 的条目列表" % path)
    return {str(x["id"]): x for x in raw}


# -- 参数 ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Param:
    key: str
    type: str
    location: str
    path: str
    required: bool
    description: str


def _snake(name: str) -> str:
    return _SNAKE_SPLIT.sub("_", name).lower()


def _fields(raw: Mapping[str, Any]) -> List[Tuple[str, Mapping[str, Any]]]:
    out = []
    for loc in LOCATIONS:
        for item in raw.get("%s_params" % loc) or []:
            if not (loc == "path" and item.get("name") in api_entry.GRMP_FILLED):
                out.append((loc, item))
    return out


def _is_container(name: str, all_names: Iterable[str]) -> bool:
    return any(other.startswith(name + ".") or other.startswith(name + "[].") for other in all_names)


def param_type(loc: str, doc_type: Any, desc: str) -> str:
    t = str(doc_type or "").strip().lower()
    stamp = "时间戳" in desc and "毫秒" in desc
    if t in _INT_TYPES:
        return "EPOCH_MS" if stamp else "INTEGER"
    if t == "string":
        return "EPOCH_MS" if stamp and loc == "query" else "STRING"
    if t in _LIST_TYPES:
        return "STRING_LIST"
    if t == "boolean":
        return "BOOLEAN"
    if t == UNKNOWN.lower():
        if stamp:
            return "EPOCH_MS"
        return "INTEGER" if re.search(r"偏移量|记录数|条数", desc) else "STRING"
    raise GenError("参数类型 %r 没有对应的登记类型" % doc_type)


def build_params(name: str, raw: Mapping[str, Any], ov: Override) -> Tuple[Param, ...]:
    fields = _fields(raw)
    all_names = [str(item.get("name")) for _, item in fields]
    fixed = {f.field for f in ov.fixed}
    if fixed - set(all_names):
        raise GenError("%s: 固定值 %s 不是接口目录里的字段" % (name, ", ".join(sorted(fixed - set(all_names)))))
    out: List[Param] = []
    for loc, item in fields:
        field = str(item.get("name"))
        if _is_container(field, all_names):
            if str(item.get("type", "")).lower() not in _CONTAINER_TYPES:
                raise GenError("%s: 字段 %s 有子字段,但类型不是对象" % (name, field))
            continue
        if loc != "path" and field in fixed:
            continue
        out.append(_param(name, loc, item, ov, tuple(out)))
    bad = [p.key for p in out if _ACTION_KEY.match(p.key)]
    if bad:
        raise GenError("%s: 参数 %s 会让平台执行动作,不能开放给智能体" % (name, ", ".join(bad)))
    return tuple(out)


def _param(name: str, loc: str, item: Mapping[str, Any], ov: Override, before: Sequence[Param]) -> Param:
    field = str(item.get("name"))
    if str(item.get("type", "")).lower() in _CONTAINER_TYPES:
        raise GenError("%s: 对象字段 %s 没有子字段,无法登记" % (name, field))
    parts = field.split(".")
    leaf = _snake(parts[-1].replace("[]", ""))
    key, desc = leaf, dict(ov.param_desc).get(field) or _strip_period(half(item.get("desc")))
    clash = next((p for p in before if p.key == leaf), None)
    if clash is not None:
        key = "%s_%s" % (_snake(parts[-2].replace("[]", "")) if len(parts) > 1 else loc, leaf)
        desc = "%s(与%s参数 %s 同名,登记名加前缀;两处通常取同一个值)" % (desc, LOCATION_LABEL[clash.location], leaf)
    if any(p.key == key for p in before) or (loc != "body" and key != field):
        raise GenError("%s: 参数 %s 的登记名 %s 冲突或与平台字段名不符" % (name, field, key))
    required, desc = _required(loc, field, item, ov, desc)
    return Param(key=key, type=param_type(loc, item.get("type"), desc), location=loc,
                 path=field.replace("[]", "[0]") if loc == "body" else key, required=required, description=desc)


def _required(loc: str, field: str, item: Mapping[str, Any], ov: Override, desc: str) -> Tuple[bool, str]:
    if loc == "path":
        return True, desc
    decided = dict(ov.required)
    if field in decided:
        return decided[field], desc
    value = item.get("required")
    if isinstance(value, bool):
        return value, desc
    return False, desc + OPTIONAL_GUESS_NOTE


# -- 响应、限制、说明 -----------------------------------------------------------------

def _dedupe(items: Iterable[str]) -> Tuple[str, ...]:
    seen: List[str] = []
    for x in items:
        if x and x not in seen:
            seen.append(x)
    return tuple(seen)


def _response_names(raw: Mapping[str, Any]) -> Tuple[bool, Tuple[str, ...]]:
    """(顶层是否数组, 去掉顶层 [] 之后的字段路径)。顶层数组的元素若是标量,目录记作「[数组元素]」,没有字段路径。"""
    names = [str(f.get("name") or "") for f in raw.get("response_fields") or []]
    root_array = any(n.startswith("[") for n in names)
    stripped = (re.sub(r"^\[\]\.?", "", n) for n in names)
    return root_array, tuple(n for n in stripped if n and not n.startswith("["))


def sensitive_prefix(field: str) -> Optional[str]:
    """字段路径里第一段命中敏感键名的位置,截到这一段为止(末段不带 [])。没命中返回 None。"""
    segs = field.split(".")
    for i, seg in enumerate(segs):
        bare = seg.replace("[]", "")
        if api_entry.SENSITIVE_KEY.search(bare):
            return ".".join(segs[:i] + [bare])
    return None


def build_response(raw: Mapping[str, Any], ov: Override,
                   doc: DocFields = _NO_DOC) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """(keep, drop)。keep 是目录响应字段的顶层名,再补文档响应表里目录漏列的;根是数组或 keep_all 时留空(全回)。"""
    root_array, names = _response_names(raw)
    drop = _dedupe(sensitive_prefix(n) or "" for n in names)
    tops = _dedupe(n.split(".")[0].replace("[]", "") for n in names)
    _check_doc_fields(doc, tops, drop, root_array or ov.keep_all)
    drop = drop + doc.drop
    if root_array or ov.keep_all:
        return (), drop
    return tuple(t for t in tops if t not in drop) + doc.keep, drop


def _check_doc_fields(doc: DocFields, tops: Sequence[str], drop: Sequence[str], keep_everything: bool) -> None:
    """文档补充表只补目录真漏的:已在目录里的、敏感的、补给全回接口的 keep,都说明表过期或写错了。"""
    problems = ((["keep 留空(全回)的接口不该补 keep"] if keep_everything and doc.keep else [])
                + ["keep 的 %s 已在接口目录里" % k for k in doc.keep if k in tops]
                + ["keep 的 %s 命中敏感键名" % k for k in doc.keep if sensitive_prefix(k)]
                + ["drop 的 %s 不是敏感路径的截断形式" % d for d in doc.drop if sensitive_prefix(d) != d]
                + ["drop 的 %s 已被目录的 drop 覆盖" % d for d in doc.drop if covered(d, drop)])
    if problems:
        raise GenError("文档补充字段表(DOC_FIELDS)写错了:%s" % ";".join(problems))


def window_pairs(keys: Iterable[str]) -> Tuple[Tuple[str, str], ...]:
    """参数里成对的起止时间参数(按登记顺序):start_time/end_time、begin_time/end_time、start_time_utc/end_time_utc、
    x_time_start/x_time_end。只有起点或只有终点的不算。"""
    keys = tuple(keys)
    pairs = []
    for key in keys:
        if not _WINDOW_START.search(key):
            continue
        end = (key[:-len("start")] + "end" if key.endswith("_time_start")
               else "end_time_utc" if key.endswith("_utc") else "end_time")
        if end in keys:
            pairs.append((key, end))
    return tuple(pairs)


def has_window(keys: Iterable[str]) -> bool:
    return bool(window_pairs(keys))


def choose_window(name: str, params: Sequence[Param], ov: Override) -> Optional[Tuple[str, str]]:
    """登记的 limits.window 只能写一组。只有一组就是它;多组必须在例外表里指定选哪组并写原因。"""
    pairs = window_pairs(p.key for p in params)
    if not pairs:
        return None
    if ov.window:
        chosen = (ov.window[0], ov.window[1])
        if chosen not in pairs:
            raise GenError("%s: 例外表指定的起止参数 %s 不在 %s 里" % (name, list(chosen), [list(x) for x in pairs]))
        return chosen
    if len(pairs) > 1:
        raise GenError("%s: 有多组起止参数 %s,须在例外表里指定按哪组限跨度" % (name, [list(x) for x in pairs]))
    return pairs[0]


def _declared_span_hours(raw: Mapping[str, Any]) -> Optional[int]:
    spans = []
    for _, item in _fields(raw):
        for m in _DECLARED_SPAN.finditer(str(item.get("desc") or "")):
            spans.append(int(m.group(1)) * (24 if m.group(2) == "天" else 1))
    return min(spans) if spans else None


def build_limits(name: str, raw: Mapping[str, Any], params: Sequence[Param], ov: Override) -> Dict[str, Any]:
    """起止参数不叫 start_time/end_time 时写 window,api_entry.check_window 与 GRMP 才知道按哪两个参数量跨度。"""
    pair = choose_window(name, params, ov)
    if pair is None:
        return {"timeout_s": TIMEOUT_S}
    hours = WINDOW_HOURS.get(name, RECORD_WINDOW_HOURS)
    declared = _declared_span_hours(raw)
    limits = {"timeout_s": TIMEOUT_S, "max_window_hours": min(hours, declared) if declared else hours}
    return limits if pair == api_entry.DEFAULT_WINDOW else {**limits, "window": list(pair)}


def build_description(row: AppendixRow, ov: Override) -> str:
    parts = [row.note, *ov.notes, NEW_VERSION_NOTE if row.new else ""]
    return "".join(_strip_period(half(p)) + "。" for p in parts if p)


def build_source(row: AppendixRow, raw: Mapping[str, Any]) -> Tuple[str, str]:
    """(source 字段, 文件头「出处」行)。取目录列出的第一份文档章节;附录与目录的方法路径不一致时在 source 里注明。"""
    first = str((raw.get("source") or [""])[0])
    m = _SOURCE_RE.match(first)
    if not m:
        raise GenError("%s: 出处 %r 不是「产品-版本-API参考.pdf §章节 名称,PDF 第…」的格式" % (row.name, first))
    doc = "%s-%s API 参考 §%s" % (m.group("prod"), m.group("ver"), m.group("sec"))
    source = doc
    if (raw.get("method"), raw.get("path")) != (row.method, row.path):
        source = "%s;附录登记 %s %s,接口目录为 %s %s" % (doc, row.method, row.path, raw.get("method"), raw.get("path"))
    header = "# 出处:%s「%s」(%s %s)" % (doc, half(m.group("chap")), row.method, row.path)
    return source, header


# -- 组装 ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class Generated:
    relpath: str                        # 相对 api/ 目录,如 tpops/monitor.metrics.yaml
    header: Tuple[str, str]
    data: Mapping[str, Any]             # YAML 解析后应得到的内容;键序即输出顺序
    fixed: Tuple[Fixed, ...]
    catalog_sensitive: Tuple[str, ...]  # 目录响应字段里的敏感路径,drop 必须全覆盖
    limits_note: str = ""               # 多组起止参数时选哪组的原因,写在 limits 上一行
    doc_fields: DocFields = _NO_DOC     # 取自文档响应表的 keep/drop,在对应行上方注明


def build(row: AppendixRow, catalog: Mapping[str, Mapping[str, Any]]) -> Generated:
    cid = row.name[len("api."):]
    raw = catalog.get(cid)
    if raw is None:
        raise GenError("%s: 接口目录里没有 %s" % (row.name, cid))
    if raw.get("readonly") is not True:
        raise GenError("%s: 接口目录未标只读(readonly=%r),不能登记" % (row.name, raw.get("readonly")))
    ov = OVERRIDES.get(row.name, _NO_OVERRIDE)
    doc = DOC_FIELDS.get(row.name, _NO_DOC)
    product = row.name.split(".")[1]
    params = build_params(row.name, raw, ov)
    try:
        keep, drop = build_response(raw, ov, doc)
    except GenError as exc:
        raise GenError("%s: %s" % (row.name, exc)) from exc
    source, origin = build_source(row, raw)
    data = _data(row, product, source, build_description(row, ov), params, ov.fixed, keep, drop,
                 build_limits(row.name, raw, params, ov), raw)
    reason = _strip_period(half(raw.get("readonly_reason")))
    header = ("# 管控 API:%s %s。只读,%s。" % (PRODUCT_LABEL[product], row.title, reason), origin)
    _, names = _response_names(raw)
    return Generated(relpath="%s/%s.yaml" % (product, cid.split(".", 1)[1]), header=header, data=data,
                     fixed=ov.fixed, catalog_sensitive=_dedupe(sensitive_prefix(n) or "" for n in names),
                     limits_note=ov.window[2] if ov.window else "", doc_fields=doc)


def _data(row, product, source, description, params, fixed, keep, drop, limits, raw) -> Dict[str, Any]:
    head: Dict[str, Any] = {
        "name": row.name, "kind": api_entry.KIND_API, "product": product, "method": row.method,
        "path": row.path, "readonly": True, "core": row.core, "category": row.category, "title": row.title,
        "purpose": _strip_period(row.purpose) + "。", "source": source}
    tail: Dict[str, Any] = {
        "params": [_param_data(p) for p in params],
        **({"fixed": {f.field: f.value for f in fixed}} if fixed else {}),
        "response": {"keep": list(keep), "drop": list(drop)},
        "limits": limits, "versions": [str(v) for v in raw.get("versions") or []]}
    return {**head, **({"description": description} if description else {}), **tail}


def _param_data(p: Param) -> Dict[str, Any]:
    """与样例同形:path 只在与 key 不同时写,required 只在选填时写。"""
    return {"key": p.key, "type": p.type, "in": p.location,
            **({"path": p.path} if p.path != p.key else {}),
            **({"required": False} if not p.required else {}),
            "description": p.description}


# -- 输出 ---------------------------------------------------------------------------

def _plain_ok(text: str) -> bool:
    if not text or text != text.strip() or ": " in text or " #" in text:
        return False
    try:
        return yaml.safe_load(text) == text
    except yaml.YAMLError:
        return False


def scalar(value: Any, flow: bool = False) -> str:
    """能裸写就裸写(与样例一致),否则用双引号。流式写法里英文逗号、方括号等会截断取值,一律加引号。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if _plain_ok(text) and not (flow and _FLOW_UNSAFE.search(text)):
        return text
    return json.dumps(text, ensure_ascii=False)


def _quoted(text: str) -> str:
    return json.dumps(str(text), ensure_ascii=False)


def _flow_list(items: Sequence[Any]) -> str:
    return "[%s]" % ", ".join(scalar(x, flow=True) for x in items)


def _flow_map(mapping: Mapping[str, Any]) -> str:
    return "{%s}" % ", ".join("%s: %s" % (k, _flow_list(v) if isinstance(v, list) else scalar(v, flow=True))
                              for k, v in mapping.items())


def _param_line(item: Mapping[str, Any]) -> str:
    parts = ["%s: %s" % (k, _quoted(v) if k in ("path", "description") else scalar(v, flow=True))
             for k, v in item.items()]
    return "  - {%s}" % ", ".join(parts)


def render(gen: Generated) -> str:
    data = gen.data
    lines = list(gen.header)
    for key in ("name", "kind", "product", "method", "path", "readonly", "core", "category", "title",
                "purpose", "source", "description"):
        if key in data:
            lines.append("%s: %s" % (key, scalar(data[key])))
    lines.append("params:" if data["params"] else "params: []")
    lines.extend(_param_line(p) for p in data["params"])
    if gen.fixed:
        lines.append("fixed:")
        for f in gen.fixed:
            lines.extend(("  # %s" % f.reason, "  %s: %s" % (f.field, scalar(f.value))))
    lines.append("response:")
    for key in ("keep", "drop"):
        extra = getattr(gen.doc_fields, key)
        if extra:
            lines.append("  # %s 里的 %s 接口目录未列,取自文档响应表" % (key, "、".join(extra)))
        lines.append("  %s: %s" % (key, _flow_list(data["response"][key])))
    if gen.limits_note:
        lines.append("# %s" % gen.limits_note)
    lines.append("limits: %s" % _flow_map(data["limits"]))
    lines.append("versions: %s" % _flow_list(data["versions"]))
    return "\n".join(lines) + "\n"


def validate(gen: Generated, text: str) -> api_entry.ApiEntry:
    """写盘前的关:解析结果与预期逐项相同、过 api_entry 校验、keep 不含敏感字段、目录里的敏感字段都在 drop 里。"""
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise GenError("%s: 生成的 YAML 解析失败:%s" % (gen.relpath, exc)) from exc
    if loaded != dict(gen.data):
        raise GenError("%s: 生成的 YAML 解析后与预期不一致(多半是取值没加引号被截断)" % gen.relpath)
    try:
        entry = api_entry.parse_entry(loaded, gen.relpath)
    except api_entry.ApiEntryError as exc:
        raise GenError(str(exc)) from exc
    leaked = [k for k in entry.keep if sensitive_prefix(k)]
    missing = [s for s in gen.catalog_sensitive if not covered(s, entry.drop)]
    if leaked or missing:
        raise GenError("%s: keep 含敏感字段 %s;drop 漏了 %s" % (gen.relpath, leaked, missing))
    pairs = window_pairs(p.key for p in entry.params)
    if pairs and (entry.max_window_hours is None or entry.window not in pairs):
        raise GenError("%s: 带起止时间参数 %s,max_window_hours 或 window 没写对" % (gen.relpath, [list(x) for x in pairs]))
    return entry


def covered(field: str, drop: Sequence[str]) -> bool:
    """field 是否被 drop 里的某条路径覆盖(同一路径,或它的上级)。"""
    norm = field.replace("[]", "")
    return any(norm == d.replace("[]", "") or norm.startswith(d.replace("[]", "") + ".") for d in drop)


def generate(appendix: pathlib.Path, catalog: pathlib.Path) -> Dict[str, str]:
    """相对路径 → 文件全文,按路径排序。任何一条不合格都整体失败。"""
    try:
        rows = parse_appendix(pathlib.Path(appendix).read_text(encoding="utf-8"))
    except OSError as exc:
        raise GenError("读附录 %s 失败:%s" % (appendix, exc)) from exc
    stale = sorted((set(OVERRIDES) | set(DOC_FIELDS)) - {r.name for r in rows})
    if stale:
        raise GenError("例外表或文档补充字段表里有附录之外的接口:%s" % ", ".join(stale))
    entries = load_catalog(catalog)
    out: Dict[str, str] = {}
    for row in rows:
        gen = build(row, entries)
        text = render(gen)
        validate(gen, text)
        out = {**out, gen.relpath: text}
    return dict(sorted(out.items()))


def compare(out_dir: pathlib.Path, planned: Mapping[str, str]) -> List[str]:
    """现有文件与生成结果的差别,每条一句。空列表 = 已是最新。"""
    out_dir = pathlib.Path(out_dir)
    existing = {p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*.yaml")} if out_dir.is_dir() else set()
    problems = ["缺少 %s" % rel for rel in planned if rel not in existing]
    problems += ["过期 %s" % rel for rel, text in planned.items()
                 if rel in existing and (out_dir / rel).read_text(encoding="utf-8") != text]
    problems += ["多余 %s(不在附录里)" % rel for rel in sorted(existing - set(planned))]
    return problems


def write(out_dir: pathlib.Path, planned: Mapping[str, str]) -> List[str]:
    """只写内容有变化的文件;多余的文件不删,由调用方提示。返回写过的相对路径。"""
    written = []
    for rel, text in planned.items():
        target = pathlib.Path(out_dir) / rel
        if target.is_file() and target.read_text(encoding="utf-8") == text:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        written.append(rel)
    return written


def default_catalog() -> pathlib.Path:
    override = os.environ.get(CATALOG_ENV)
    return pathlib.Path(override).expanduser() if override else pathlib.Path.home().joinpath(*DEFAULT_CATALOG_PARTS)


def _summary(planned: Mapping[str, str]) -> str:
    texts = list(planned.values())
    core = sum(1 for t in texts if "\ncore: true\n" in t)
    by_product = {p: sum(1 for rel in planned if rel.startswith(p + "/")) for p in PRODUCT_LABEL}
    return "%d 个接口(GaussDB %d、TPOPS %d,核心 %d)" % (len(texts), by_product["gaussdb"], by_product["tpops"], core)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="从附录 A 与接口目录生成管控 API 登记")
    ap.add_argument("--appendix", type=pathlib.Path, default=DEFAULT_APPENDIX,
                    help="附录 A 所在的 Markdown(默认:仓库里的巡检镜像设计)")
    ap.add_argument("--catalog", type=pathlib.Path, default=None,
                    help="接口目录 catalog.yaml(默认:环境变量 %s,否则 ~/%s)" % (CATALOG_ENV, "/".join(DEFAULT_CATALOG_PARTS)))
    ap.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT, help="登记目录(默认 scripts/registry/api)")
    ap.add_argument("--check", action="store_true", help="只比对,不写文件;不是最新时退出码 1")
    args = ap.parse_args(argv)
    try:
        planned = generate(args.appendix, args.catalog or default_catalog())
    except GenError as exc:
        print("生成失败:%s" % exc, file=sys.stderr)
        return 2
    if args.check:
        problems = compare(args.out, planned)
        for line in problems:
            print(line, file=sys.stderr)
        print("%s:%s" % (_summary(planned), "登记不是最新" if problems else "登记已是最新"))
        return 1 if problems else 0
    written = write(args.out, planned)
    extra = [p for p in compare(args.out, planned) if p.startswith("多余")]
    for line in extra:
        print("%s,未删除,请人工确认" % line, file=sys.stderr)
    print("%s:写入 %d 个文件,其余未变" % (_summary(planned), len(written)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
