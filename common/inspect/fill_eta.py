"""日检的「约 N 天写满」估算:复制槽钉住 WAL 时,数据盘还能撑多久。

**为什么要有。** 不活跃的复制槽一直钉着 WAL,写入有多快,盘就涨多快。三样数分散在台账里:平台的存储空间
(api.*.instance.volume_usage 的已用 / 总量)、健康检查「WAL / Write Sources 概况」的 xlog 生成速度、健康检查
WAL_SLOT_INACTIVE 发现里的积压量;健康检查自己取不到文件系统余量,只会说「剩余空间不可知」,模型也凑不齐这三样,
写不出写满时间。这里由程序把它们对齐,合成一条实测记进台账,写作时可直接引用。

**怎么算。** 不另写公式:剩余 = 平台总量 − 已用,增速 = xlog MB/s × 3600,交给健康检查 walslots.py 的
slot_risk_hours(estimate_slot_risk_window 用的同一个算法)得出小时数,÷ 24 写成「约 N 天写满」;
estimate_slot_risk_window 的原话一并放进 values.window。单位与健康检查一致:G / M / K 按 1024 进位,平台 GB 同。

**缺一样就不记。** 没有未活跃的复制槽、没取到日志生成速度、没取到平台存储已用 / 总量,或剩余 / 增速算出来不是正数,
都不记,返回的说明里写明缺什么(调用方可放进「查不了的部分」或回执)。

记录:source 为 SOURCE(管控接口一类来源:磁盘总量只有平台给得出;积压量与增速另有健康检查的库内实测),
槽 phenomenon,对象是槽名,values.basis 是依据的三个台账编号。
"""
from __future__ import annotations

import dataclasses
import functools
import importlib.util
import os
import pathlib
import re
import sys
from typing import Any, Mapping, Optional, Sequence, Tuple

from . import factlog
from .facts import SLOT_PHENOMENON, Fact

SOURCE = "api:inspect.disk_fill_eta"
HEALTH_SKILL = "gaussdb-health"
MODULE_NAME = "_inspect_health_walslots"   # 加载进本进程用的名字(带前缀,不与平铺模块名冲突)
SLOT_CODE = "WAL_SLOT_INACTIVE"
WAL_CATEGORY = "WAL / Write Sources"
SUMMARY_METRIC = "概况"
UNIT = {"": 1, "B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}
GIB = float(1 << 30)
MIB = float(1 << 20)
NEED_SLOT = "未活跃复制槽的积压量（健康检查发现 WAL_SLOT_INACTIVE）"
NEED_RATE = "日志生成速度（健康检查 WAL / Write Sources 概况的 xlog MB/s）"
NEED_VOLUME = "平台存储已用 / 总量（api.gaussdb.instance.volume_usage）"
NO_ROOM = "平台存储剩余或日志生成速度不是正数（剩余 %s GB、速度 %s MB/s）"
SKIPPED = "没估写满时间：缺%s"
_LAG = re.compile(r"落后\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)B?", re.I)
_RATE = re.compile(r"xlog\s*([0-9]+(?:\.[0-9]+)?)\s*MB/s", re.I)
_SLOT_NAME = re.compile(r"复制槽\s*(\S+)")
_DB_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


@dataclasses.dataclass(frozen=True)
class FillEta:
    """估算结果:fact 为 None 时 missing 写明缺什么。"""
    fact: Optional[Fact]
    missing: Tuple[str, ...] = ()

    @property
    def note(self) -> str:
        return "" if self.fact is not None else SKIPPED % "、".join(self.missing)


# ---------------------------------------------------------------- 复用健康检查的算法

def _health_scripts() -> pathlib.Path:
    """健康检查脚本目录:优先 $GSDB_SKILLS_DIR;交付包里 common 与各技能同级,仓库里在 agent/skills 下。"""
    here = pathlib.Path(__file__).resolve().parents[2]
    roots = [pathlib.Path(os.environ["GSDB_SKILLS_DIR"])] if os.environ.get("GSDB_SKILLS_DIR") else []
    for root in roots + [here, here / "skills"]:
        path = root / HEALTH_SKILL / "scripts"
        if (path / "walslots.py").is_file():
            return path
    raise ImportError("找不到健康检查脚本目录(%s/scripts/walslots.py)" % HEALTH_SKILL)


@functools.lru_cache(maxsize=1)
def walslots() -> Any:
    """加载健康检查的 walslots。技能脚本按目录平铺导入(model、util、wal…):加载时先把本进程里同名的平铺模块挪开,
    临时把技能目录放进 sys.path;加载完撤掉目录与新进的平铺模块,再把挪开的放回,两边互不遮挡。"""
    scripts = _health_scripts()
    local, entry = {p.stem for p in scripts.glob("*.py")}, str(scripts)
    saved = {name: sys.modules.pop(name) for name in list(sys.modules) if name in local}
    sys.path.insert(0, entry)
    try:
        spec = importlib.util.spec_from_file_location(MODULE_NAME, scripts / "walslots.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[MODULE_NAME] = module           # dataclass 定义时要按模块名回查自己
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(MODULE_NAME, None)
        raise
    finally:
        if entry in sys.path:
            sys.path.remove(entry)
        for name in [n for n in sys.modules if n in local]:
            del sys.modules[name]
        sys.modules.update(saved)
    return module


# ---------------------------------------------------------------- 从台账取三样数

def _bytes(number: str, unit: str) -> int:
    return int(float(number) * UNIT[unit.upper()])


def _slot(items: Sequence[Any]) -> Optional[Tuple[Any, str, int, str]]:
    """积压最多的未活跃复制槽:(条目, 槽名, 积压字节, 健康检查原写法如 376.1G)。"""
    best = None
    for it in items:
        if not re.search(r"发现 %s\b" % SLOT_CODE, str(getattr(it, "summary", "") or "")):
            continue
        lag = _LAG.search(str(getattr(it, "value", "") or ""))
        if lag is None:
            continue
        name = _SLOT_NAME.search(str(getattr(it, "metric", "") or ""))
        objects = [o for o in getattr(it, "objects", ()) or () if o and o != "实例"]
        slot = name.group(1) if name else (objects[0] if objects else "")
        size = _bytes(*lag.groups())
        if best is None or size > best[2]:
            best = (it, slot, size, "".join(lag.groups()))
    return best


def _rate(items: Sequence[Any]) -> Optional[Tuple[Any, float]]:
    """最近一次体检的日志生成速度:(条目, MB/s)。"""
    found = None
    for it in items:
        if getattr(it, "category", "") == WAL_CATEGORY and getattr(it, "metric", "") == SUMMARY_METRIC:
            m = _RATE.search(str(getattr(it, "value", "") or ""))
            if m:
                found = (it, float(m.group(1)))
    return found


def _volume(items: Sequence[Any]) -> Optional[Tuple[Any, float, float]]:
    """最近一次平台存储空间:(条目, 已用 GB, 总量 GB)。"""
    found = None
    for it in items:
        value = getattr(it, "value", None)
        if not str(getattr(it, "source", "")).startswith(factlog.API_PREFIX) or not isinstance(value, Mapping):
            continue
        for row in value.get("rows") or ():
            if not isinstance(row, Mapping):
                continue
            used, total = row.get("used_gb"), row.get("total_gb")
            if isinstance(used, (int, float)) and isinstance(total, (int, float)):
                found = (it, float(used), float(total))
    return found


# ---------------------------------------------------------------- 估算与记账

def _at(volume_item: Any, slot_item: Any) -> str:
    value = getattr(volume_item, "value", None)
    fetched = str(value.get("fetched_at") or "") if isinstance(value, Mapping) else ""
    if _DB_TIME.match(fetched):
        return fetched
    ts = str(getattr(slot_item, "ts", "") or "")
    return ts if _DB_TIME.match(ts) else ""


def _fact(slot: Tuple[Any, str, int, str], rate: Tuple[Any, float], volume: Tuple[Any, float, float]) -> FillEta:
    (slot_item, name, lag, lag_text), (rate_item, mb_s), (vol_item, used, total) = slot, rate, volume
    ws = walslots()
    free_bytes, per_hour = (total - used) * GIB, mb_s * MIB * 3600.0
    hours = ws.slot_risk_hours(per_hour, int(free_bytes))
    if hours is None:
        return FillEta(None, (NO_ROOM % ("%.1f" % (total - used), "%.2f" % mb_s),))
    days, basis = hours / 24.0, (slot_item.id, rate_item.id, vol_item.id)
    summary = ("复制槽 %s 未活跃、积压 %s，保留的 WAL 回收不了：按日志生成速度 %.2f MB/s（每天约 %.1fG）、"
               "平台存储已用 %.1f GB / 共 %.1f GB（剩余 %.1f GB）估算，数据盘约 %.1f 天写满（依据 %s）"
               % (name, lag_text, mb_s, per_hour * 24.0 / GIB, used, total, total - used, days, "、".join(basis)))
    values = {"days": round(days, 1), "hours": round(hours, 1), "slot": name, "slot_lag_bytes": lag,
              "wal_mb_s": mb_s, "used_gb": used, "total_gb": total, "free_gb": round(total - used, 1),
              "basis": list(basis), "objects": [name] if name else [],
              "window": ws.estimate_slot_risk_window(lag, per_hour, int(free_bytes))}
    return FillEta(Fact(SOURCE, summary, SLOT_PHENOMENON, at=_at(vol_item, slot_item), values=values))


def estimate(ledger: Any) -> FillEta:
    """按台账现有实测估算;缺哪样在 missing 里写明。"""
    items = tuple(getattr(ledger, "items", ()) or ())
    slot, rate, volume = _slot(items), _rate(items), _volume(items)
    missing = tuple(need for need, got in ((NEED_SLOT, slot), (NEED_RATE, rate), (NEED_VOLUME, volume)) if got is None)
    if missing:
        return FillEta(None, missing)
    return _fact(slot, rate, volume)


def record(ledger: Any) -> Tuple[Any, Tuple[str, ...], str]:
    """估算并记账 → (新台账, 新增编号, 说明)。没记时台账原样返回,说明写缺什么;记过同一条不重复记。
    在 health_round.apply 里调用(check 那一路在台账锁内):不打印、不读写台账文件;健康检查脚本加载不了时也安静返回。"""
    try:
        result = estimate(ledger)
    except (ImportError, OSError) as exc:
        return ledger, (), SKIPPED % ("健康检查的估算函数（%s）" % exc)
    if result.fact is None:
        return ledger, (), result.note
    updated, ids = factlog.record(ledger, [result.fact])
    return updated, ids, ""


__all__ = ["FillEta", "SOURCE", "estimate", "record", "walslots"]
