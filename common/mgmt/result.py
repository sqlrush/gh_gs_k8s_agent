"""适配层交出去的两样东西:一次取数的结果(MgmtResult)和一条覆盖账本(Coverage)。

**为什么失败也是一个结果而不是异常。** 巡检第 1 轮三路并行取证(§3.3),库外这一路的每个接口都可能未开通、
平台报错或超时;用异常表达时编排代码要在每个调用点 try,漏一处就让整轮取证崩掉。这里统一回 MgmtResult:
status 说成败,rows 只在 ok 时有内容,note 是一句人话(写进「查不了的部分」用)。**失败时 rows 一定是空的,
但空 rows 不等于「平台说没有」** —— 读的人必须先看 status(与 SQL 结果「status==finished 且 result 存在」同一条规矩)。
"""
from __future__ import annotations

import dataclasses
from typing import Any, Dict, Mapping, Optional, Tuple

from ..grmp.errors import BAD_PARAMS, NOT_ENABLED, PLATFORM_ERROR, TIMEOUT

OK = "ok"
NO_INSTANCE = "no_instance"
STATUSES = (OK, NOT_ENABLED, PLATFORM_ERROR, TIMEOUT, BAD_PARAMS, NO_INSTANCE)

# 每种状态的一句话开头(note 会在后面接具体原因)
STATUS_TEXT: Mapping[str, str] = {
    OK: "已取到",
    NOT_ENABLED: "本环境未开通",
    PLATFORM_ERROR: "平台报错",
    TIMEOUT: "调用超时",
    BAD_PARAMS: "参数不合法",
    NO_INSTANCE: "管控平台上没找到本实例",
}


@dataclasses.dataclass(frozen=True)
class MgmtResult:
    """一次管控 API 取数的结果。

    rows 与 SQL 结果同一口径的扁平行:字段名小写蛇形,时间是数据库时钟 'YYYY-MM-DD HH:MM:SS',数值保留数值。
    rows 里的字典视为只读(适配层每次都新建,不会回头改)。source 是人话来源(正文注明数据出处用);
    fetched_at 是取数时刻(数据库时钟);raw 是剔过敏感字段的原始响应(证据台账用,不参与比较、不进 repr)。"""

    api: str
    status: str
    rows: Tuple[Mapping[str, Any], ...] = ()
    note: str = ""
    source: str = ""
    fetched_at: str = ""
    raw: Any = dataclasses.field(default=None, compare=False, repr=False)

    @property
    def ok(self) -> bool:
        return self.status == OK

    def with_rows(self, rows: Tuple[Mapping[str, Any], ...], note: str = "", api: Optional[str] = None) -> "MgmtResult":
        """换成适配后的行(返回新对象);note 追加在原 note 后面。"""
        merged = "；".join(x for x in (self.note, note) if x)
        return dataclasses.replace(self, rows=tuple(rows), note=merged, api=api or self.api)

    def to_dict(self, with_raw: bool = False) -> Dict[str, Any]:
        """可 JSON 序列化的形态(证据台账、状态 JSON 用)。"""
        out = {"api": self.api, "status": self.status, "rows": [dict(r) for r in self.rows], "note": self.note,
               "source": self.source, "fetched_at": self.fetched_at}
        if with_raw:
            out["raw"] = self.raw
        return out


@dataclasses.dataclass(frozen=True)
class Coverage:
    """覆盖账本的一条:这个接口这次查成了没有。status 取 STATUSES 之一;note 是给「查不了的部分」的一句人话。

    calls / failures 是本次会话里调它的次数与失败次数(一个接口按不同参数可能调多次,有一次失败就不算 ok)。"""

    api: str
    status: str
    note: str
    source: str = ""
    calls: int = 0
    failures: int = 0

    @property
    def ok(self) -> bool:
        return self.status == OK

    def line(self) -> str:
        """「查不了的部分」里的一行:来源(接口名):状态,原因。"""
        head = "%s(%s)" % (self.source, self.api) if self.source else self.api
        return "%s:%s" % (head, self.note or STATUS_TEXT.get(self.status, self.status))

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


def failed(api: str, status: str, note: str, source: str = "", fetched_at: str = "") -> MgmtResult:
    """一个没取到数的结果(rows 为空)。"""
    return MgmtResult(api=api, status=status, rows=(), note=note, source=source, fetched_at=fetched_at)
