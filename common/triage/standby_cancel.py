"""首诊里的「备库查询被恢复冲突取消」一路(v1.7.2):认出现象时顺带读一次相关参数,记成带编号的实测。

**为什么要有这一项。** 备库上的查询报 canceling statement due to conflict with recovery,是回放要动的数据或锁
与查询冲突、等过了上限,备库把查询取消了。处置绕不开四个参数:hot_standby_feedback(开了主库会推迟清理备库
还要看的旧版本)、max_standby_streaming_delay / max_standby_archive_delay(回放最多为查询等多久,-1 为一直等)、
vacuum_defer_cleanup_age(主库推迟清理的事务数)。原先首诊不认这个现象、不取参数,模型只好另行查询,
值常常没进台账,回答里只能写「当前值本次未核对」。

**这一路只做一件事。** 原话里认出这个现象时,首轮并发里多跑一次已登记的 config.settings(不另加白名单脚本、
不改时限),本地挑出这四个参数,合成一条实测证据。它不出候选、不改停止码:参数只说明冲突发生的条件
(会不会等、等多久、主库是否推迟清理),分不出是哪一类冲突,哪一类为主还要看冲突分项计数。

反方向(回放被备库上的长查询挡住、回放落后)由 replication.py / replay_conflict.py 处理,这里不管。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.safe_call import SafeResult, safe_run

SCRIPT = "config.settings"
SOURCE = "triage.standby_conflict_params"
SOURCES = (SOURCE,)
METRIC = "standby_conflict_params"
CATEGORY = "config"

FEEDBACK = "hot_standby_feedback"
STREAMING_DELAY = "max_standby_streaming_delay"
ARCHIVE_DELAY = "max_standby_archive_delay"
DEFER_AGE = "vacuum_defer_cleanup_age"
PARAMS = (FEEDBACK, STREAMING_DELAY, ARCHIVE_DELAY, DEFER_AGE)
DELAYS = (STREAMING_DELAY, ARCHIVE_DELAY)

LEAD = "备库查询被恢复冲突取消相关的参数（本机此刻的取值）："
PRIMARY_NOTE = "本机是主库：hot_standby_feedback 与 max_standby_* 在备库上生效，以备库上的取值为准"
MISSING_NOTE = "本机没有 %s"
MISSING_COUNTS = "按冲突类型拆开的库级冲突计数"   # 「还差」里点名这份数据的通用说法(不写视图名、列名)
NEXT_STEP = ("这几项参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得有" + MISSING_COUNTS
             + "：先检索有没有现成条目能读，读不到就申请取数；提交判断时还没拿到，就在 missing 里写明还差"
             + MISSING_COUNTS + "。")
WAIT_FOREVER = "一直等，不因冲突取消查询"
NO_WAIT = "不等，冲突时立刻取消查询"

# 报错原文(含 DETAIL 的几种说法)与中文说法:直接说出冲突的
_CONFLICT = re.compile(
    r"conflict\s+with\s+recovery|recovery\s+conflict|"
    r"relation\s+lock\s+for\s+too\s+long|row\s+versions\s+that\s+must\s+be\s+removed|"
    r"shared\s+buffer\s+pin\s+for\s+too\s+long|"
    r"恢复冲突|与恢复(?:操作|进程)?(?:发生|产生|有)?冲突|与回放(?:操作|进程)?(?:发生|产生|有)?冲突|回放冲突",
    re.I)
# 没贴报错时:备库上的查询被取消 / 中断(三样都要有)
_STANDBY = re.compile(r"备库|备机|从库|只读库|只读实例|standby|replica", re.I)
_CANCELED = re.compile(r"被(?:取消|中断|终止|杀掉?|kill)|(?:取消|中断|终止)掉?了|(?:get(?:s|ting)?|got|be(?:en|ing)?|is|are|was|were)\s+cancel|"
                       r"cancel(?:l?ed|ing)\s+(?:by|due|because)", re.I)
_QUERY = re.compile(r"查询|报表|语句|统计|(?<![a-z])sql(?![a-z])|quer(?:y|ies)|statement", re.I)


def relevant(question: str) -> bool:
    """原话里认出「备库查询被恢复冲突取消」:说出冲突的,或说备库上的查询被取消 / 中断的。"""
    q = question or ""
    if _CONFLICT.search(q):
        return True
    return bool(_STANDBY.search(q) and _CANCELED.search(q) and _QUERY.search(q))


def tasks(runner: Any, question: str) -> Dict[str, Callable[[], SafeResult]]:
    """首轮并发里要加的查询:认出现象时读一次全量参数(本地筛),其余情况不加。"""
    if not relevant(question):
        return {}
    return {SCRIPT: lambda: safe_run(runner, SCRIPT)}


def _int(value: Any) -> Optional[int]:
    text = str(value if value is not None else "").strip()
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def value_text(name: str, row: Mapping[str, Any]) -> str:
    """参数值照原样带单位;等待上限另注秒数与含义(-1 一直等、0 不等)。"""
    setting = str(row.get("setting") if row.get("setting") is not None else "").strip()
    unit = str(row.get("unit") or "").strip()
    text = setting + unit
    if name not in DELAYS:
        return text
    num = _int(setting)
    if num is None:
        return text
    if num < 0:
        return "%s（%s）" % (text, WAIT_FOREVER)
    if num == 0:
        return "%s（%s）" % (text, NO_WAIT)
    if unit == "ms" and num >= 1000:
        return "%s（%g 秒）" % (text, num / 1000)
    return text


def _found(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    by_name = {str(r.get("name") or "").strip(): r for r in rows or ()}
    return {name: by_name[name] for name in PARAMS if name in by_name}


def evidence(rows: Sequence[Mapping[str, Any]], role: str = "") -> Tuple[Dict[str, Any], ...]:
    """四个参数合成一条实测证据;一个都没取到时不出证据。"""
    found = _found(rows)
    if not found:
        return ()
    shown = {name: value_text(name, row) for name, row in found.items()}
    parts = ["%s=%s" % (name, text) for name, text in shown.items()]
    missing = [name for name in PARAMS if name not in found]
    notes = ([MISSING_NOTE % "、".join(missing)] if missing else []) + ([PRIMARY_NOTE] if role == "primary" else [])
    summary = LEAD + "；".join(parts) + ("。" + "；".join(notes) if notes else "")
    return ({
        "source": SOURCE, "category": CATEGORY, "summary": summary, "metric": METRIC,
        "value": {name: str(found[name].get("setting") or "") for name in found},
        "objects": tuple(found),
    },)


def observe(raw: Mapping[str, Any], role: str = "") -> Tuple[Dict[str, Any], ...]:
    """从首轮结果里取这一路;没跑或没取到时为空(取数失败已由首轮记进未取到的项)。"""
    result = raw.get(SCRIPT)
    if not isinstance(result, SafeResult) or not result.ok:
        return ()
    return evidence(result.rows, role)


def summary_lines(evidence: Sequence[Any], shown: Sequence[str]) -> List[str]:
    """首诊摘要里这一路的行:参数那条(已列过的不重复)和一句下一步;没有这一路的证据时为空。"""
    mine = [ev for ev in evidence if getattr(ev, "source", "") == SOURCE]
    if not mine:
        return []
    return ["- [%s] %s" % (ev.id, ev.summary) for ev in mine if ev.id not in shown] + [NEXT_STEP]
