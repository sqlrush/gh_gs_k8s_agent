"""持久状态已确认(v1.7.7 B):当次实测取到的结构 / 配置状态本身就是现象的直接机制时,「状态持续存在」承担时间吻合。

**为什么。** 实测已取到持久状态时,答案原先仍写成潜在根因,例如:
序列 last_value=118003 落后于表内最大主键 120500,用户报 voucher_id=118001 重复键;
索引 ux_trade_no indisusable=f,按 trade_no 查询变慢;子表 t_invoice / t_payment
外键列 cust_id has_leading_index=f,删父表 t_customer 很慢;写流水的触发器被禁用。
证据门的时间吻合要一条落在故障时段里的读数,因果闭环要读数自己写出「导致 / 阻塞 / 扫描」这类连接词;结构状态是此刻读的、
读数里只有状态原值,这两条过不了,只能按潜在根因收口。

**认什么。** 当次实测(白名单、技能)取到的一行状态,属于下面几类,且用户说的现象正是这类状态的直接后果:
  · 索引不可用 / 失效(indisusable、indisvalid 为否)↔ 查询变慢,问题点名了这一行里的表或索引;
  · 外键列缺前导索引(has_leading_index 这类列为否)↔ 删 / 改父表慢,问题点名了父表或子表;
  · 序列落后于表内最大键值(同一行 last_value 小于 max_*)↔ 重复键 / 主键冲突;
  · 触发器被禁用(tgenabled = D)↔ 靠触发器写的记录不再新增;
  · 表为 UNLOGGED(relpersistence = u)↔ 重启后数据没了;
  · 参数取值:session_replication_role = replica ↔ 触发器不触发、记录不再新增;
    default_transaction_read_only = on ↔ 只读事务报错。超时类参数不在此列(配置上限,证据门另有规矩 TIMEOUT_METRICS)。
认出时这条读数承担时间吻合(状态持续存在)、量级(状态决定了这条路径上的每一次)与因果闭环(状态就是现象的直接机制);
外键列缺前导索引时,逐行外键检查扫子表(全表扫描)是状态本身的机制,算有实测支持。

**不放宽什么。** 问到某一次具体事件(cumulative_scope 的 single)或只问此刻(此刻 / 这会儿、又没有反复出现的说法)时要求不变;
台账里有记录写明这个状态是在现象出现之后才形成的(「现象早于禁用」「禁用晚于报错」这类)时不认。
写作同步:按持久状态确认的结论用确认语气;状态从何时形成本次没有记录的,用户问到起始时间时才写明没取到(WRITING_RULE,
v1.7.8:原先要求另起一句写「形成时刻待核」,用户没问也照写)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from . import cumulative_scope
from .readings import RECURRING

_CELL = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^，,；;（）()\s]+)")
_METRIC_NAME = re.compile(r"[a-z_][a-z0-9_]*")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_FALSE = frozenset({"f", "false", "no", "n", "0", "否"})
_USABLE = frozenset({"indisusable", "indisvalid", "is_usable", "is_valid", "index_usable", "index_valid"})
_LEADING = re.compile(r"has_(?:leading_|fk_)?index(?:ed)?|(?:fk_)?(?:leading_)?indexed|leading_index")
_TG_ENABLED = ("tgenabled", "tg_enabled", "trigger_enabled")
_PARAM_NAME = ("name", "parameter", "param", "guc", "setting_name")
_PARAM_VALUE = ("setting", "value", "current_value", "reset_val")

# 用户说的现象(问题原文)
_SLOW = re.compile(r"慢|耗时|超时|很久|卡住|卡顿|响应|性能|走不了索引|不走索引|扫描", re.I)
_CHILD_SLOW = re.compile(r"(?:删|清理|清除|注销|更新|改).{0,40}(?:慢|耗时|分钟|很久|卡|超时)|外键", re.I)
_DUPLICATE = re.compile(r"duplicate key|重复键|主键冲突|唯一键冲突|唯一约束|already exists", re.I)
_NOT_WRITTEN = re.compile(r"触发器|(?:流水|记录|日志|审计|明细|历史表).{0,24}(?:不涨|没有新增|不再新增|没有新的|停了|不增加|没写|"
                          r"没有记录|再也没有|没有增加)")
_LOST = re.compile(r"非日志表|unlogged|重启.{0,30}(?:空|丢|不见|没了)|中间表.{0,22}空|数据.{0,8}(?:丢|没了)", re.I)
_READ_ONLY = re.compile(r"read-only transaction|只读事务|只读", re.I)
# 台账里写明状态是在现象出现之后才形成的说法
_LATER = re.compile(r"(?:现象|症状|变慢|报错|故障|问题|冲突|停增|不涨).{0,24}(?:早于|先于).{0,24}"
                    r"(?:禁用|停用|失效|不可用|变更|修改|改动|重建|重置|删除|设置|创建)"
                    r"|(?:禁用|停用|失效|不可用|变更|修改|改动|重建|重置|设置|创建).{0,16}(?:晚于|迟于).{0,24}"
                    r"(?:现象|症状|变慢|报错|故障|问题)")

WRITING_RULE = ("- 结论类型：持久状态已确认。当次实测取到的%s就是用户说的现象的直接机制，状态一直在，开头用确认语气、写出状态原值；"
                "这个状态从什么时候起形成本次没有记录的，不因此把结论写成未确证；用户问到从什么时候开始时，"
                "再写明本次没有取到形成时刻。")


@dataclass(frozen=True)
class Kind:
    label: str                                   # 写进提示与写作要求的说法
    test: Callable[[Mapping[str, str]], bool]    # 这一行的「列=值」是不是这类状态
    symptom: "re.Pattern[str]"                   # 问题原文里的现象
    named: bool = False                          # 现象说法太宽(「慢」),问题还要点名这一行里的对象
    implied: str = ""                            # 状态本身带出的机制(逐行外键检查扫子表)


def _false(value: Any) -> bool:
    return str(value).strip().lower() in _FALSE


def _unusable_index(cells: Mapping[str, str]) -> bool:
    return any(_false(v) for k, v in cells.items() if k in _USABLE)


def _missing_leading(cells: Mapping[str, str]) -> bool:
    return any(_false(v) for k, v in cells.items() if _LEADING.fullmatch(k))


def _sequence_behind(cells: Mapping[str, str]) -> bool:
    last = cells.get("last_value", "")
    if not _NUMBER.fullmatch(last):
        return False
    return any(float(last) < float(v) for k, v in cells.items() if k.startswith("max_") and _NUMBER.fullmatch(v))


def _trigger_disabled(cells: Mapping[str, str]) -> bool:
    if any(cells.get(k, "").upper() == "D" for k in _TG_ENABLED):
        return True
    trigger_row = any("trig" in k or k.startswith("tg") for k in cells)
    return trigger_row and any(_false(cells[k]) for k in ("enabled", "is_enabled") if k in cells)


def _unlogged(cells: Mapping[str, str]) -> bool:
    return cells.get("relpersistence", "").lower() == "u"


def _setting(cells: Mapping[str, str], param: str) -> str:
    if param in cells:
        return cells[param]
    named = any(cells.get(k, "").lower() == param for k in _PARAM_NAME)
    return next((cells[k] for k in _PARAM_VALUE if named and k in cells), "")


def _replica_role(cells: Mapping[str, str]) -> bool:
    return _setting(cells, "session_replication_role").lower() == "replica"


def _read_only(cells: Mapping[str, str]) -> bool:
    return _setting(cells, "default_transaction_read_only").lower() in ("on", "true", "1")


KINDS = (
    Kind("索引不可用状态", _unusable_index, _SLOW, named=True),
    Kind("外键列缺前导索引的状态", _missing_leading, _CHILD_SLOW, named=True, implied="逐行外键检查全表扫描子表"),
    Kind("序列落后于表内最大键值的状态", _sequence_behind, _DUPLICATE),
    Kind("触发器被禁用的状态", _trigger_disabled, _NOT_WRITTEN),
    Kind("表为 UNLOGGED 的状态", _unlogged, _LOST),
    Kind("参数 session_replication_role 为 replica 的取值", _replica_role, _NOT_WRITTEN),
    Kind("参数 default_transaction_read_only 为 on 的取值", _read_only, _READ_ONLY),
)


def cells(item: Any) -> Dict[str, str]:
    """读数里的「列=值」(列名小写,同名取第一个);指标名像列名时,指标与取值也算一格。"""
    out: Dict[str, str] = {}
    for name, value in _CELL.findall(str(getattr(item, "summary", "") or "")):
        out.setdefault(name.lower(), value)
    metric = str(getattr(item, "metric", "") or "").strip().lower()
    value = getattr(item, "value", None)
    if value is not None and _METRIC_NAME.fullmatch(metric):
        out.setdefault(metric, str(value).strip())
    return out


def scope_allows(query_text: str) -> bool:
    """问到某一次具体事件、或只问此刻的现象时不认(与累计主次已确认同一口径)。"""
    q = str(query_text or "")
    if cumulative_scope.question_scope(q) == cumulative_scope.SINGLE_SCOPE:
        return False
    return not (cumulative_scope.NOW.search(q) and not RECURRING.search(q))


def _measured(item: Any) -> bool:
    return getattr(item, "kind", "measured") == "measured" and bool(getattr(item, "confirmed", True))


def _named(item: Any, query_text: str) -> bool:
    from .grounding import identifiers, item_text, names_object
    facts = item_text(item)
    return any(names_object(name, facts) for name in identifiers(query_text))


def _formed_later(item: Any, ledger: Any) -> bool:
    objects = set(getattr(item, "objects", ()) or ())
    return any(_LATER.search(str(other.summary or "")) for other in ledger.items
               if other.id == item.id or objects.intersection(other.objects or ()))


def state_of(item: Any, ledger: Any) -> Optional[Kind]:
    """这条读数是持久状态、且正是用户说的现象的直接机制时给出它的类别;否则 None。"""
    query = str(getattr(ledger, "query_text", "") or "")
    if not _measured(item) or not scope_allows(query):
        return None
    found = cells(item)
    if not found:
        return None
    kind = next((k for k in KINDS if k.test(found) and k.symptom.search(query)), None)
    if kind is None or (kind.named and not _named(item, query)) or _formed_later(item, ledger):
        return None
    return kind


def implied_mechanisms(rows: Sequence[Any], ledger: Any) -> str:
    """几条读数里持久状态本身带出的机制说法(给 grounding._missing_mechanism 当实测依据);没有时为空串。"""
    return " ".join(kind.implied for kind in (state_of(it, ledger) for it in rows) if kind is not None and kind.implied)


def writing_rules(ledger: Any, judgment: Any) -> List[str]:
    """已确证根因所引的读数里有持久状态时,结论类型那一句;没有时为空(与之前一致)。"""
    by_id = ledger.by_id()
    labels = []
    for rc in judgment.confirmed_root_causes():
        ids = (*rc.confirm_check.chain_closed_ids, *rc.confirm_check.time_match_ids)
        labels.extend(kind.label for kind in (state_of(by_id[i], ledger) for i in ids if i in by_id) if kind is not None)
    labels = list(dict.fromkeys(labels))
    return [WRITING_RULE % "、".join(labels)] if labels else []
