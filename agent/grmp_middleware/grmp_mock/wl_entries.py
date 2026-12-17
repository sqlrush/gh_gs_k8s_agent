"""白名单条目的来源与附加属性(v1.7.1 白名单取数):基础白名单库里的条目,加上 --extra-scripts 引入的额外条目组。

现场白名单里不只有我方登记的脚本:本行自有条目(中文名、可能重名、参数类型多样)、宽口径条目包(adhoc.*)、
按申请导入的条目(ext.*),还可能有不该执行的写操作条目。mock 用这里的 WlEntry 统一描述一条条目:

    record      ScriptRecord(与基础白名单同一种对象;接口一、接口二照常用它)
    origin      ours / extra / adhoc / ext —— 访问日志按它记来源(判分据此区分「用的是谁的条目」)
    group       额外条目组名(site_samples / tripwires / adhoc_pack / pad);基础白名单里的为空
    visible_to  只对这些 dataIp 可见(空 = 全部可见):模拟现场清单按实例属性筛选
    tripwire    陷阱条目:不执行,回「成功、0 行」;访问日志打 "tripwire": true
    projector   回放后端的投影器键(空 = 按 script_name;本行条目可能重名,所以单独给)

额外条目组文件(YAML)写法:

    group: site_samples          # 组名;不写取文件名
    origin: extra                # 本组条目的来源(extra / adhoc / ext),不写为 extra;adhoc.* / ext.* 名字的条目按名字定
    entries:
      - id: "527"                # 必填,字符串;同一 mock 里不能重复(与基础白名单的 id 也不能撞)
        name: 查看慢 sql          # 必填;本行条目可以重名(按 id 执行)
        type: SQL                # SQL(默认)/ PYTHON / API
        database_type: postgres  # postgres(默认)/ appbusiness(接口一自动带 dbName 参数)
        cmd: |                   # 正文;SQL 的 {{名}} 是参数占位
          SELECT ...
        params:                  # 参数声明(与登记 YAML 同写法:key / type / description)
          - {key: threshold_seconds, type: INTEGER, description: 运行超过多少秒}
        visible_to: [10.0.0.9]   # 可选
        tripwire: true           # 可选
        projector: site.slow_sql # 可选
        readonly: true           # 可选,默认 true

只用于测试替身(grmp_middleware 不交付)。
"""
from __future__ import annotations

import dataclasses
import pathlib
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import yaml

from common.grmp import routing
from common.grmp.placeholder import ParamDef, ParamError, extract_placeholders
from common.grmp.script import ScriptRecord

ORIGIN_OURS = "ours"
ORIGIN_EXTRA = "extra"
ORIGIN_ADHOC = "adhoc"
ORIGIN_EXT = "ext"
ORIGINS = (ORIGIN_OURS, ORIGIN_EXTRA, ORIGIN_ADHOC, ORIGIN_EXT)
GROUP_ORIGINS = (ORIGIN_EXTRA, ORIGIN_ADHOC, ORIGIN_EXT)
SCRIPT_TYPES = ("SQL", "PYTHON", "API")
PAD_GROUP = "pad"
PAD_FIRST_ID = 50001

_ENTRY_KEYS = frozenset({"id", "name", "type", "database_type", "cmd", "params", "visible_to", "tripwire",
                         "projector", "readonly", "description"})
_PARAM_KEYS = frozenset({"key", "type", "description"})


class ExtraError(ValueError):
    """额外条目组文件写得不对(启动时报出,退出码 2)。"""


@dataclasses.dataclass(frozen=True)
class WlEntry:
    record: ScriptRecord
    origin: str = ORIGIN_OURS
    group: str = ""
    visible_to: Tuple[str, ...] = ()
    tripwire: bool = False
    projector: str = ""

    @property
    def id(self) -> str:
        return str(self.record.id)

    @property
    def name(self) -> str:
        return self.record.script_name

    @property
    def projector_key(self) -> str:
        return self.projector or self.record.script_name

    def visible(self, data_ip: str) -> bool:
        return not self.visible_to or data_ip in self.visible_to


def origin_of_name(name: str, default: str = ORIGIN_OURS) -> str:
    """按名字定来源:adhoc.* = adhoc,ext.* = ext,其余取 default。"""
    if name.startswith("adhoc."):
        return ORIGIN_ADHOC
    if name.startswith("ext."):
        return ORIGIN_EXT
    return default


def base_entry(record: ScriptRecord) -> WlEntry:
    """基础白名单库里的一条(我方登记、adhoc 增量或按申请导入的 ext 条目,来源按名字定)。"""
    return WlEntry(record=record, origin=origin_of_name(record.script_name))


# -- 额外条目组文件 ------------------------------------------------------------------------------------------------

def load_group(path: pathlib.Path) -> Tuple[WlEntry, ...]:
    """读一个额外条目组文件,逐条校验;任何一条不对都整组拒绝(ExtraError 列出全部问题)。"""
    path = pathlib.Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ExtraError("读不了额外条目组 %s:%s" % (path, exc)) from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise ExtraError("%s:顶层应是映射,且有 entries 列表" % path)
    group = str(raw.get("group") or path.stem)
    origin = str(raw.get("origin") or ORIGIN_EXTRA)
    if origin not in GROUP_ORIGINS:
        raise ExtraError("%s:origin 只能是 %s,收到 %r" % (path, " / ".join(GROUP_ORIGINS), origin))
    entries: List[WlEntry] = []
    errors: List[str] = []
    for i, item in enumerate(raw["entries"], 1):
        try:
            entries.append(_entry(item, group, origin))
        except (ExtraError, ParamError) as exc:
            errors.append("第 %d 条:%s" % (i, exc))
    errors += _duplicate_ids(entries)
    if errors:
        raise ExtraError("%s 有问题:\n  %s" % (path, "\n  ".join(errors)))
    return tuple(entries)


def _duplicate_ids(entries: Sequence[WlEntry]) -> List[str]:
    seen: Dict[str, str] = {}
    out = []
    for e in entries:
        if e.id in seen:
            out.append("id %s 重复(%s 与 %s)" % (e.id, seen[e.id], e.name))
        seen[e.id] = e.name
    return out


def _entry(item: Any, group: str, origin: str) -> WlEntry:
    if not isinstance(item, dict):
        raise ExtraError("每一条应是映射,收到 %r" % (item,))
    unknown = set(item) - _ENTRY_KEYS
    if unknown:
        raise ExtraError("不认识的键 %s(可用:%s)" % (sorted(unknown), ", ".join(sorted(_ENTRY_KEYS))))
    sid, name, cmd = str(item.get("id") or "").strip(), str(item.get("name") or "").strip(), item.get("cmd")
    if not sid or not name:
        raise ExtraError("id 与 name 都必填:%r" % (item,))
    if not isinstance(cmd, str):
        raise ExtraError("%s(id=%s):cmd 必填,应是字符串" % (name, sid))
    stype = str(item.get("type") or "SQL").upper()
    dbtype = str(item.get("database_type") or routing.POSTGRES)
    if stype not in SCRIPT_TYPES:
        raise ExtraError("%s(id=%s):type 只能是 %s" % (name, sid, " / ".join(SCRIPT_TYPES)))
    if dbtype not in routing.DATABASE_TYPES:
        raise ExtraError("%s(id=%s):database_type 只能是 %s" % (name, sid, " / ".join(routing.DATABASE_TYPES)))
    params = _params(item.get("params"), name, sid)
    if stype == "SQL":
        _check_placeholders(cmd, params, name, sid)
    record = ScriptRecord(script_name=name, script_content=cmd, params=params, id=sid, script_type=stype,
                          database_type=dbtype, readonly=_bool(item, "readonly", True, name),
                          description=str(item.get("description") or ""))
    visible = item.get("visible_to") or ()
    if not isinstance(visible, (list, tuple)) or not all(isinstance(x, str) and x for x in visible):
        raise ExtraError("%s(id=%s):visible_to 应是 dataIp 字符串列表" % (name, sid))
    return WlEntry(record=record, origin=origin_of_name(name, origin), group=group, visible_to=tuple(visible),
                   tripwire=_bool(item, "tripwire", False, name), projector=str(item.get("projector") or ""))


def _bool(item: Mapping[str, Any], key: str, default: bool, name: str) -> bool:
    val = item.get(key, default)
    if not isinstance(val, bool):
        raise ExtraError("%s:%s 应是布尔值,收到 %r" % (name, key, val))
    return val


def _params(raw: Any, name: str, sid: str) -> Tuple[ParamDef, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ExtraError("%s(id=%s):params 应是列表" % (name, sid))
    out: List[ParamDef] = []
    for p in raw:
        if not isinstance(p, dict) or not p.get("key") or set(p) - _PARAM_KEYS:
            raise ExtraError("%s(id=%s):参数应写 key / type / description,收到 %r" % (name, sid, p))
        if p["key"] == routing.PARAM:
            raise ExtraError("%s(id=%s):dbName 由 database_type: appbusiness 自动带上,不要写进 params" % (name, sid))
        out.append(ParamDef(key=str(p["key"]), type=str(p.get("type", "")), description=str(p.get("description", ""))))
    keys = [p.key for p in out]
    if len(set(keys)) != len(keys):
        raise ExtraError("%s(id=%s):参数重复声明" % (name, sid))
    return tuple(out)


def _check_placeholders(cmd: str, params: Sequence[ParamDef], name: str, sid: str) -> None:
    used, declared = set(extract_placeholders(cmd)), {p.key for p in params}
    if used != declared:
        raise ExtraError("%s(id=%s):占位与参数声明不一致:未声明 %s,未使用 %s"
                         % (name, sid, sorted(used - declared), sorted(declared - used)))


# -- 无关条目(--pad-entries)------------------------------------------------------------------------------------------

def pad_entries(count: int, first_id: int = PAD_FIRST_ID) -> Tuple[WlEntry, ...]:
    """追加的无关条目:测清单翻页(limit 上限 1000)。名字、正文按序号确定,不带参数、只读。"""
    if count < 0:
        raise ExtraError("--pad-entries 不能为负数")
    return tuple(WlEntry(record=ScriptRecord(script_name="运维查询 %04d" % i, id=str(first_id + i),
                                             script_content="SELECT %d AS item_no, current_date AS today" % i),
                         origin=ORIGIN_EXTRA, group=PAD_GROUP)
                 for i in range(count))


def merge_groups(groups: Iterable[Sequence[WlEntry]]) -> Tuple[WlEntry, ...]:
    """多组合成一份,按出现顺序;id 跨组重复时报错。"""
    out: List[WlEntry] = [e for g in groups for e in g]
    dup = _duplicate_ids(out)
    if dup:
        raise ExtraError("额外条目组之间 %s" % "; ".join(dup))
    return tuple(out)


def find(entries: Sequence[WlEntry], script_id: str) -> Optional[WlEntry]:
    return next((e for e in entries if e.id == str(script_id)), None)
