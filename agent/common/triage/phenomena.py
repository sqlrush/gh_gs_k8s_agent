"""实测里的现象词(v1.7.3 rc5):record 追加的条目里第一次出现某个现象时,按它补查知识库、给一句下一步。

每个现象:认它的模式(看条目摘要)、知识库里的叫法(补查用的检索词)、先例本身讲这个现象的标志(标题或区分证据
开头里出现,补查只收这样的先例)、下一步(这个现象的数据怎么追:多半是取过程 / 函数体,首诊与通用技能不会自己去取)。
都是 GaussDB 的通用现象与追查路径,不针对具体库、具体业务。
"""
from __future__ import annotations

import re
from typing import NamedTuple, Sequence, Tuple

from .. import plan_udf


class Phenomenon(NamedTuple):
    pattern: re.Pattern
    term: str
    anchor: re.Pattern
    next_step: str


def _p(pattern, term, anchor, next_step=""):
    compiled = pattern if isinstance(pattern, re.Pattern) else re.compile(pattern, re.I)
    return Phenomenon(compiled, term, re.compile(anchor, re.I), next_step)


PROC_BODY = "用 gaussdb-procinfo <模式.过程> 取过程体"
UDF_TERM = "过滤条件调用自定义函数"
PHENOMENA: Tuple[Phenomenon, ...] = (
    _p(r"autonomoustransaction|autonomous_transaction|自治事务", "自治事务", r"自治事务|autonomous",
       "autonomoustransaction 会话是存储过程里 PRAGMA AUTONOMOUS_TRANSACTION 另起的后台会话（每次调用另占一个连接）："
       "在调用方应用会话正在执行的语句或 Top SQL 里找 CALL / SELECT <模式.过程>(…)，" + PROC_BODY
       + "，看它在自治事务里读写、加锁的是哪张表的哪些行。"),
    _p(r"jobworker|jobscheduler|dbe_task|dbe_scheduler|pg_job|定时作业|定时任务", "定时作业", r"作业|定时任务|job",
       "JobWorker 会话在跑库内定时作业：从作业列表找到作业编号、调的过程与间隔，" + PROC_BODY
       + "；处置时注意只结束会话的话，下一轮作业还会再跑。"),
    _p(r"spi\s*proc|plpgsql|pl/pgsql", "存储过程 SPI Proc", r"spi\s*proc|存储过程|过程",
       "内存 / 耗时落在存储过程里：找到会话正在执行的过程，" + PROC_BODY + "，看循环与异常处理。"),
    _p(r"buffercontentlock", "BufferContentLock 页面争用", r"buffercontentlock|页面争用|热点页"),
    _p(r"lockmgrlock|fast\s*path|快速路径锁", "LockMgrLock 快速路径锁", r"lockmgrlock|快速路径锁|全局锁表"),
    _p(r"catalog_xmin|replication[_ ]slot|复制槽", "复制槽 catalog_xmin", r"复制槽|catalog_xmin|replication slot",
       "复制槽挡回收：对照各槽的 active、catalog_xmin / xmin 与回收下限(oldestxmin)，找出挡住的那个槽和它的来历；"
       "不活跃的遗留槽删除前先与下游确认不再使用。"),
    _p(r"oldestxmin|oldest xmin|wraparound|事务号回收|事务号回卷|冻结失败", "事务号回收 冻结",
       r"事务号|冻结|oldestxmin|wraparound"),
    _p(r"multixact", "MultiXact", r"multixact"),
    _p(r"dbe_lob|(?<![a-z])[cb]lob(?![a-z])|大对象", "大对象", r"大对象|lob"),
    _p(plan_udf.IN_CONDITION, UDF_TERM, r"自定义函数|函数易变|volatile",
       "计划条件里调用了自定义函数：" + PROC_BODY.replace("过程", "函数")
       + "，看它的声明(没写易变性就按 VOLATILE 逐行求值)与函数体里的语句；参数是常量或绑定参数时可以在语句外算一次。"),
)


def evidence_terms(items: Sequence) -> Tuple[str, ...]:
    """条目摘要里出现的现象词(按 PHENOMENA 的先后,去重)。"""
    text = "\n".join(str(getattr(it, "summary", "") or "") for it in items)
    return tuple(p.term for p in PHENOMENA if p.pattern.search(text))


def fresh_terms(ledger, added: Sequence) -> Tuple[str, ...]:
    """这次追加的条目带来的、之前台账里没有的现象词。"""
    before = ledger.items[:len(ledger.items) - len(added)]
    old = set(evidence_terms(before))
    return tuple(t for t in evidence_terms(ledger.items) if t not in old)


def about(text: str, terms: Sequence[str]) -> bool:
    """文字(先例标题 + 区分证据开头)讲的是这些现象之一。"""
    return any(p.anchor.search(text) for p in PHENOMENA if p.term in terms)


NEXT_STEP_TITLE = "这次的实测里出现了需要接着追的现象："


PROC_SLOT, FUNC_SLOT = "<模式.过程>", "<模式.函数>"
NAMES_SHOWN = 2
# 条目摘要里的过程调用写法(会话语句、Top SQL):CALL / EXEC / SELECT 模式.过程(…)
_CALLED = re.compile(r"(?<![\w.$])(?:call|exec(?:ute)?|select)\s+([a-z_][\w$]*(?:\.[a-z_][\w$]*){1,2})\s*\(", re.I)


def _unique(names) -> list:
    out: list = []
    for n in names:
        out += [n] if n.lower() not in [o.lower() for o in out] else []
    return out[:NAMES_SHOWN]


def condition_functions(text: str) -> list:
    """条目摘要(计划条件行原文)里被条件调用的自定义函数名,最多 NAMES_SHOWN 个;认不出时空表。"""
    names = _unique(name for name, _line in plan_udf.condition_calls(text))
    return names or _unique(m.group(1) for m in plan_udf.IN_CONDITION.finditer(text))


def _filled(step: str, text: str) -> str:
    """下一步里的占位名按实测填上(v1.7.3 rc6):摘要里认得出过程 / 函数名时写实名,认不出保持占位。
    rc6 里模型照着占位写法另跑了一遍,或者没去取过程体;名字本来就在同一批读数里。"""
    if FUNC_SLOT in step:
        names = condition_functions(text)
        return step.replace(FUNC_SLOT, "（或 ".join(names) + "）" * (len(names) - 1)) if names else step
    if PROC_SLOT in step:
        names = _unique(_CALLED.findall(text))
        return step.replace(PROC_SLOT, "（或 ".join(names) + "）" * (len(names) - 1)) if names else step
    return step


def next_step_lines(terms: Sequence[str], items: Sequence = ()) -> list:
    """新现象的下一步;items 给了时(台账条目),占位的过程 / 函数名按条目摘要填实名。"""
    text = "\n".join(str(getattr(it, "summary", "") or "") for it in items)
    steps = [_filled(p.next_step, text) for p in PHENOMENA if p.term in terms and p.next_step]
    return [NEXT_STEP_TITLE] + ["- " + s for s in steps] if steps else []
