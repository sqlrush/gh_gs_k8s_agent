"""巡检取证的最小事实单元:分析模块(现象画像、拐点定位、告警核实、平台探查)产出 Fact,
编排层把 Fact 记进证据台账。两边只靠这个结构对接,分析模块不直接碰台账。

- source 写清出处:库内白名单脚本写 "sql:<脚本名>",管控接口写 "api:<登记名>";正文引用库外数据时据此注明平台接口。
- at 一律是数据库时钟('YYYY-MM-DD HH:MM:SS'),库外时间由 common/mgmt 的适配层换算好再进来。
- summary 是一句中文,数字照抄取数结果、带单位;写作时可直接引用。
- slot 对应设计 §3.2 的七个信息槽。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Any, Mapping, Optional, Tuple

SLOT_OBJECT = "object"          # ① 对象:实例、主备、版本、组件
SLOT_TIME = "time"              # ② 时间:起点、是否仍在
SLOT_PHENOMENON = "phenomenon"  # ③ 现象:什么异常、多严重
SLOT_SCOPE = "scope"            # ④ 范围:会话、SQL、对象、应用
SLOT_CHANGE = "change"          # ⑤ 变化:前后变了什么
SLOT_CAUSE = "cause"            # ⑥ 因果证据
SLOT_EXCLUSION = "exclusion"    # ⑦ 排除
SLOTS: Tuple[str, ...] = (SLOT_OBJECT, SLOT_TIME, SLOT_PHENOMENON, SLOT_SCOPE, SLOT_CHANGE, SLOT_CAUSE,
                          SLOT_EXCLUSION)
SLOT_LABELS = {SLOT_OBJECT: "对象", SLOT_TIME: "时间", SLOT_PHENOMENON: "现象", SLOT_SCOPE: "范围",
               SLOT_CHANGE: "变化", SLOT_CAUSE: "因果证据", SLOT_EXCLUSION: "排除"}

SOURCE_SQL = "sql"
SOURCE_API = "api"
_SOURCE = re.compile(r"^(sql|api):[a-z][a-z0-9_.]*$")
_DB_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class FactError(ValueError):
    """Fact 字段不合法。分析模块的 bug,不该静默放过。"""


@dataclasses.dataclass(frozen=True)
class Fact:
    source: str
    summary: str
    slot: str
    at: str = ""
    values: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    # 这条事实是触发方声称、尚待核实的内容(告警原文、人给的线索),还是本次实测
    claimed: bool = False

    def __post_init__(self) -> None:
        if not _SOURCE.match(self.source):
            raise FactError("source 须为 sql:<脚本名> 或 api:<登记名>,收到 %r" % self.source)
        if self.slot not in SLOTS:
            raise FactError("slot 须为 %s 之一,收到 %r" % ("/".join(SLOTS), self.slot))
        if not self.summary.strip():
            raise FactError("summary 不能为空")
        if self.at and not _DB_TIME.match(self.at):
            raise FactError("at 须为数据库时钟 YYYY-MM-DD HH:MM:SS,收到 %r" % self.at)
        object.__setattr__(self, "values", dict(self.values))

    @property
    def kind(self) -> str:
        return self.source.split(":", 1)[0]

    @property
    def name(self) -> str:
        return self.source.split(":", 1)[1]

    def with_slot(self, slot: str) -> "Fact":
        return dataclasses.replace(self, slot=slot)


def independent_kinds(facts: Tuple[Fact, ...]) -> Tuple[str, ...]:
    """一组事实里有几类独立来源(库内 SQL / 管控接口)。根因至少两类才写「确证」(设计 §3.7 第 4 条)。"""
    return tuple(sorted({f.kind for f in facts if not f.claimed}))


def first(facts: Tuple[Fact, ...], slot: str) -> Optional[Fact]:
    return next((f for f in facts if f.slot == slot), None)
