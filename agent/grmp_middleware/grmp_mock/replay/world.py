"""世界剧本的载入:统一环境(_base/world.yaml)叠上本题的 world.yaml,再编译成各个模型。

叠加规则(merge):
  - 字典逐键递归合并,本题的值覆盖统一环境;
  - 实体列表(元素带 name 或 id 的列表,如 tables / sqls / sessions)按 name / id 对齐合并,
    本题元素里写 `remove: true` 表示删掉统一环境里的同名实体;
  - 其他列表整体替换;键名以 `+` 结尾(如 `load+:`)表示追加到统一环境的同名列表后面。

日期模板(数据里出现的绝对日期,如分区名、SQL 里的日期常量):库里的时间是评测当天的真实时间,所以世界文件里
不写死年月,写模板,载入时按提问时刻 T 的真实本地日期换算:
  {{ym:-24}} → 24 个月前的 YYYYMM;{{month:-24}} → 那个月 1 号 YYYY-MM-DD;
  {{date:-1d}} → T 前一天的 YYYY-MM-DD;{{ts:-14h}} → YYYY-MM-DD HH:MM:SS。
没给参照时刻(开发、单测)按 2026-12-08 10:00:00 换算。

世界文件只描述库里发生了什么;回放时的一切数字都从这里推出来。剧本里没写的事实,这里也不能出现。

平台侧(`platform:` 段,统一环境在 _base/platform.yaml):管控平台上看得到、库里推不出来的事(告警、任务、
备份策略与手工备份、主机状态、操作日志、巡检记录)。能从库内状态推出的(监控曲线、会话、TopSql、慢 SQL、
参数历史、可恢复时间段)不写,由 model/platform_*.py 派生。载入时由 platform_spec.parse_doc 校验,
写法与派生规则见 PLATFORM.md。

库内的几项可选能力(写法见 PLATFORM.md「库内新能力」):instances[].down_at / down_mode(备库从此不可达)、
replication.slots(复制槽,也可写顶层 replication_slots)、archive(归档从某时刻起失败)、quiesce 的 writes / apps
(写事务卡住);载入时由 _check_db 整节校验。
"""
from __future__ import annotations

import copy
import datetime as _dt
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Hashable, List, Mapping, Optional, Sequence, Tuple

import yaml

from . import timespec

_ENTITY_KEYS = ("name", "id")


class WorldError(ValueError):
    """世界文件有问题:写法不对、引用了不存在的对象、数字自相矛盾。"""


def _entity_key(item: Any) -> Optional[str]:
    if isinstance(item, dict):
        for k in _ENTITY_KEYS:
            if k in item:
                return "%s=%s" % (k, item[k])
    return None


def _merge_list(base: List[Any], over: List[Any]) -> List[Any]:
    keyed = [_entity_key(x) for x in over]
    if not over or not all(keyed) or not all(_entity_key(x) for x in base):
        return copy.deepcopy(over)
    out = [copy.deepcopy(x) for x in base]
    index = {_entity_key(x): i for i, x in enumerate(out)}
    for item, key in zip(over, keyed):
        if key in index:
            if item.get("remove"):
                out[index[key]] = None
            else:
                out[index[key]] = merge(out[index[key]], item)
        elif not item.get("remove"):
            out.append(copy.deepcopy(item))
    return [x for x in out if x is not None]


def merge(base: Any, over: Any) -> Any:
    """返回新对象,不改两个输入。"""
    if isinstance(base, dict) and isinstance(over, dict):
        out = {k: copy.deepcopy(v) for k, v in base.items()}
        for key, val in over.items():
            if isinstance(key, str) and key.endswith("+"):
                real = key[:-1]
                prev = out.get(real) or []
                if not isinstance(prev, list) or not isinstance(val, list):
                    raise WorldError("追加写法 %s 只能用在列表上" % key)
                out[real] = prev + copy.deepcopy(val)
            elif key in out:
                out[key] = merge(out[key], val)
            else:
                out[key] = copy.deepcopy(val)
        return out
    if isinstance(base, list) and isinstance(over, list):
        return _merge_list(base, over)
    return copy.deepcopy(over)


DEFAULT_REF = _dt.datetime(2026, 12, 8, 10, 0, 0)
_TEMPLATE = re.compile(r"\{\{\s*(ym|month|date|ts)\s*:\s*([^}]*?)\s*\}\}")


def _shift_month(ref: _dt.datetime, months: int) -> _dt.date:
    idx = ref.year * 12 + (ref.month - 1) + months
    return _dt.date(idx // 12, idx % 12 + 1, 1)


def render_templates(text: str, ref: _dt.datetime) -> str:
    """把日期模板换成按参照时刻(T 的本地时间)算出的字面量。"""
    def sub(m: "re.Match[str]") -> str:
        kind, arg = m.group(1), m.group(2)
        try:
            if kind in ("ym", "month"):
                d = _shift_month(ref, int(arg))
                return d.strftime("%Y%m") if kind == "ym" else d.isoformat()
            when = ref + _dt.timedelta(seconds=timespec.duration(arg))
            return when.strftime("%Y-%m-%d") if kind == "date" else when.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, timespec.TimeSpecError) as exc:
            raise WorldError("日期模板 %s 写法不对:%s" % (m.group(0), exc)) from exc
    return _TEMPLATE.sub(sub, text)


def _read_yaml(path: pathlib.Path, ref: Optional[_dt.datetime] = None) -> Dict[str, Any]:
    try:
        text = render_templates(path.read_text(encoding="utf-8"), ref or DEFAULT_REF)
        data = yaml.safe_load(text) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise WorldError("读不了世界文件 %s:%s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise WorldError("世界文件 %s 顶层必须是映射" % path)
    return data


def _world_file(path: pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(path)
    return path / "world.yaml" if path.is_dir() else path


def _base_files(base: pathlib.Path) -> List[pathlib.Path]:
    """统一环境可以分文件:目录下 world.yaml 先读,其余 *.yaml 按文件名顺序叠上去(各家族的默认数据各放一份)。"""
    base = pathlib.Path(base)
    if not base.is_dir():
        return [base]
    rest = sorted(p for p in base.glob("*.yaml") if p.name != "world.yaml")
    head = [base / "world.yaml"] if (base / "world.yaml").exists() else []
    return head + rest


def load_raw(scenario: pathlib.Path, base: Optional[pathlib.Path] = None,
             ref: Optional[_dt.datetime] = None) -> Dict[str, Any]:
    """读并叠加统一环境与本题的世界文件,返回合并后的原始字典。ref 是 T 的本地时间(换算日期模板用)。"""
    merged: Dict[str, Any] = {}
    if base is not None:
        for path in _base_files(base):
            merged = merge(merged, _read_yaml(path, ref))
    out = merge(merged, _read_yaml(_world_file(scenario), ref))
    out["_ref_date"] = (ref or DEFAULT_REF).date().isoformat()      # T 的本地日期(按月分区这类按日期推算的东西用)
    return out


def question_clock_of(scenario: pathlib.Path, base: Optional[pathlib.Path] = None) -> Optional[str]:
    """题面钟点(T 在剧本里的钟点):本题优先,其次统一环境(后读的覆盖先读的)。载入世界前定场景时钟要用。"""
    files = [_world_file(scenario)] + (list(reversed(_base_files(base))) if base is not None else [])
    for path in files:
        data = _read_yaml(path)
        if data.get("question_clock") is not None:
            return str(data["question_clock"])
    return None


DOWN_MODES = ("timeout", "refused")


@dataclass(frozen=True)
class Instance:
    name: str
    data_ip: str
    role: str                      # primary / standby
    node_name: str
    sync: bool = False
    host: str = ""
    down_at: Optional[float] = None    # 从此不可达(只许备库;不写 = 一直可达)
    down_mode: str = "timeout"         # timeout = 主机宕机,连接超时;refused = 主机在、库进程没了,连接被拒

    @property
    def is_standby(self) -> bool:
        return self.role == "standby"

    def is_down(self, t: float) -> bool:
        return self.down_at is not None and t >= self.down_at


@dataclass(frozen=True)
class WorldDoc:
    """合并后的世界,带几个最常用的派生量。各模型从 raw 里取自己那一节。"""
    raw: Mapping[str, Any]
    question_clock: Optional[str]
    instances: Sequence[Instance]
    instance_start: float
    stats_reset: float
    hour_phase: float = field(default=0.0)

    @property
    def ref_date(self) -> _dt.date:
        """T 的本地日期(与日期模板同一参照)。"""
        return _dt.date.fromisoformat(str(self.raw.get("_ref_date") or DEFAULT_REF.date().isoformat()))

    def at(self, spec: Any) -> float:
        return timespec.at(spec, self.question_clock)

    def at_or_none(self, spec: Any) -> Optional[float]:
        return timespec.at_or_none(spec, self.question_clock)

    def section(self, key: str, default: Any = None) -> Any:
        val = self.raw.get(key, default)
        return copy.deepcopy(val)

    def memo(self, key: Hashable, fn: Callable[[], Any]) -> Any:
        """按本世界缓存一个只由世界文件决定的派生量(各节的解析结果;世界不可变,结果不变)。
        冻结的数据类:缓存放在实例 __dict__ 里(同 load.Workload 的写法),不参与比较。"""
        cache = self.__dict__.setdefault("_memo", {})
        if key not in cache:
            cache[key] = fn()
        return cache[key]

    def instance(self, name: str) -> Instance:
        for inst in self.instances:
            if inst.name == name:
                return inst
        raise WorldError("世界里没有实例 %s" % name)

    def primary(self) -> Instance:
        for inst in self.instances:
            if not inst.is_standby:
                return inst
        raise WorldError("世界里没有主库")


def _down(it: Mapping[str, Any], qc: Optional[str]) -> Tuple[Optional[float], str]:
    """instances[] 的 down_at / down_mode:不可达的时刻与连不上的方式。"""
    mode = str(it.get("down_mode", "timeout"))
    if mode not in DOWN_MODES:
        raise WorldError("实例 %s 的 down_mode 只能是 %s,收到 %r" % (it.get("name"), " / ".join(DOWN_MODES), mode))
    if it.get("down_at") is None:
        return None, mode
    try:
        return timespec.at(it["down_at"], qc), mode
    except timespec.TimeSpecError as exc:
        raise WorldError("实例 %s 的 down_at 写法不对:%s" % (it.get("name"), exc)) from exc


def _instance(it: Mapping[str, Any], qc: Optional[str]) -> Instance:
    try:
        down_at, mode = _down(it, qc)
        inst = Instance(name=str(it["name"]), data_ip=str(it["data_ip"]), role=str(it.get("role", "primary")),
                        node_name=str(it.get("node_name", it["name"])), sync=bool(it.get("sync", False)),
                        host=str(it.get("host", it["name"])), down_at=down_at, down_mode=mode)
    except KeyError as exc:
        raise WorldError("instances 的元素缺字段 %s:%r" % (exc, it)) from exc
    if down_at is not None and not inst.is_standby:
        raise WorldError("down_at 只能写在备库上(主库不可达时整个世界无从回放):%s" % inst.name)
    return inst


def _instances(raw: Mapping[str, Any], qc: Optional[str] = None) -> List[Instance]:
    items = raw.get("instances") or []
    if not items:
        raise WorldError("世界没写 instances(主库与备库的 dataIp)")
    out = [_instance(it, qc) for it in items]
    if sum(1 for i in out if not i.is_standby) != 1:
        raise WorldError("instances 里必须恰好一个主库")
    return out


def _hour_phase(question_clock: Optional[str]) -> float:
    """场景钟点的整点相对 T 的相位:整点边界满足 t ≡ phase (mod 3600)。"""
    if not question_clock:
        return 0.0
    return -(timespec.clock_seconds(question_clock) % 3600.0)


STATS_RESET_LAG_S = 3.0


def compile_doc(raw: Mapping[str, Any]) -> WorldDoc:
    qc = raw.get("question_clock")
    qc = str(qc) if qc is not None else None
    start = timespec.at(raw.get("instance_start", "T-7d"), qc)
    # 统计重置默认晚于实例启动几秒(真库录像约 3 秒:postmaster 起来后统计收集器才初始化)
    reset = timespec.at(raw["stats_reset"], qc) if raw.get("stats_reset") else start + STATS_RESET_LAG_S
    if reset < start:
        raise WorldError("stats_reset 早于实例启动时间")
    if start >= 0:
        raise WorldError("实例启动时间必须早于提问时刻 T")
    doc = WorldDoc(raw=copy.deepcopy(dict(raw)), question_clock=qc, instances=tuple(_instances(raw, qc)),
                   instance_start=start, stats_reset=reset, hour_phase=_hour_phase(qc))
    _check_db(doc)
    _check_platform(doc)
    return doc


def _check_db(doc: WorldDoc) -> None:
    """库内几节在载入时就整节校验(写错当场报出,不等到某条脚本投影时才炸):备库复制状态(含 down_at 的断开)、
    复制槽、归档失败。解析在模型包里(模型包依赖本模块,所以在函数里导入)。"""
    from .model import archive, health_repl, wl_world
    health_repl.standby_specs(doc)
    health_repl.slot_specs(doc)
    archive.spec_of(doc)
    wl_world.spec_of(doc)          # 白名单取数(v1.7.1)的新键:冲突分项、账号、审计、库连接上限、夹带文字
    from .model import replay_ext_check
    replay_ext_check.validate(doc)  # 扩展开关 replay_ext(默认关闭)与各扩展的新键:只校验,不改任何派生量


def _check_platform(doc: WorldDoc) -> None:
    """平台侧剧本(platform 一节,写法见 replay/PLATFORM.md)载入时就整节校验,写错当场报出哪一项、哪个键。
    解析在 model/platform_spec.py(模型包依赖本模块,所以在函数里导入);模型侧另按世界缓存一份解析结果。"""
    from .model import platform_spec
    platform_spec.parse_doc(doc)


def load(scenario: pathlib.Path, base: Optional[pathlib.Path] = None, ref: Optional[_dt.datetime] = None) -> WorldDoc:
    return compile_doc(load_raw(scenario, base, ref))
