"""首诊里「此刻安静」能不能当「数据库侧正常」的依据(v1.7.2):看原话点名的是哪一类现象。

**为什么要有这一项。** 问「此刻」的首诊不算速率(没有观测窗口),判正常全靠「此刻安静」:活跃会话 0、没有等锁、
没有锁边。这只说明此刻没有在跑的压力。原话问的是慢、卡、超时、等待这类负载 / 时延现象时,它正是「数据库侧此刻
没有瓶颈」的依据;原话点名的是对象状态、数据丢失或不一致、权限、执行计划、报错这类现象时,安静说明不了它们正常,
照抄 db_normal 模板就把对象、数据层面的问题判成了数据库正常(复制一路在 replication.py 修过同一类问题)。

**规则。** 原话点名后一类现象、此刻又安静时,首诊不给 db_normal 模板:停止评估写明此刻安静说明不了什么,模板给
inconclusive,摘要里引导按现象继续取证。两类说法同时出现时按后一类;认不出现象的泛问照旧。连接数超限、拿不到连接、
超时这类报错算负载 / 连接类,不算报错类。给了时段、有速率或基线判正常(db_normal_signal)时不看这里。
"""
from __future__ import annotations

import re
from typing import Pattern, Sequence, Tuple

KIND_OBJECT = "对象状态"
KIND_DATA = "数据丢失或不一致"
KIND_PERMISSION = "权限"
KIND_PLAN = "执行计划"
KIND_ERROR = "报错"

_SPAN = r"[^，。；,;\n]{0,12}?"          # 同一分句内、隔开不超过十来个字
_OBJECT_NOUN = r"(?:表|索引|视图|函数|存储过程|触发器|序列|分区|约束|字段|对象|模式|schema)"
_DATA_NOUN = r"(?:数据(?!库|文件|目录|节点)|记录|行数|条数|结果)"

OBJECT_WORDS = re.compile(
    _OBJECT_NOUN + _SPAN + r"(?:不存在|没了|丢了|不见了|被删|失效|无效|损坏|坏了|不可用|状态不对|状态异常)|"
    r"找不到" + _OBJECT_NOUN + r"|不存在的" + _OBJECT_NOUN + r"|does\s+not\s+exist|"
    r"(?<![a-z])(?:invalid|unusable|corrupt(?:ed|ion)?)(?![a-z])|坏块", re.I)
DATA_WORDS = re.compile(
    _DATA_NOUN + _SPAN + r"(?:丢|少了|多了|变少|变多|不对|错了|有错|不一致|对不上|重复|缺失|没了|不见)|"
    r"丢(?:了|失)?(?:数据|记录)|(?:主备|两边|前后)" + _SPAN + r"不一致|查不(?:到|出)(?:数据|记录)|"
    r"duplicate\s+key|unique\s+constraint|violates|唯一约束|违反" + _SPAN + r"约束", re.I)
PERMISSION_WORDS = re.compile(
    r"权限|无权|没有?授权|未授权|拒绝访问|permission\s+denied|access\s+denied|must\s+be\s+owner|"
    r"insufficient\s+privilege", re.I)
PLAN_WORDS = re.compile(
    r"执行计划|走错" + _SPAN + r"索引|(?:没|不)(?:有)?走索引|全表扫描|seq\s*scan|"
    r"统计信息" + _SPAN + r"(?:过期|失真|不准|旧了|没更新)|plan\s+(?:change|regression)", re.I)
# 说出是哪种报错的(跑到一半被取消、恢复冲突、死锁、宕机……):一出现就算报错类
ERROR_WORDS = re.compile(
    r"被(?:取消|中断|终止|杀掉?|kill)|(?:取消|中断|终止)掉?了|cancel(?:l?ing|l?ed)\s+statement|"
    r"conflict\s+with\s+recovery|恢复冲突|回放冲突|宕机|崩溃|(?<![a-z])crash|core\s*dump|死锁|deadlock|"
    r"SQLSTATE|错误码", re.I)
# 只说「报错 / 失败」没说是什么错的:原话里另有连接、超时这类报错时归给它们,不单算报错类
GENERIC_ERROR_WORDS = re.compile(
    r"报错|报了?" + _SPAN + r"(?:错|异常)|错误|出错|失败|(?<![a-z])(?:error|failed|exception|fatal|panic)(?![a-z])", re.I)
# 负载 / 连接类的报错:连接数超限、拿不到连接、超时(含超时被取消),先从原话里去掉再认别的类
LOAD_ERROR_WORDS = re.compile(
    r"cancel(?:l?ing|l?ed)\s+statement\s+due\s+to\s+(?:statement|lock)\s+timeout|超时(?:后)?被(?:取消|中断|终止|杀掉?)|"
    r"(?:连接|会话)" + _SPAN + r"(?:超限|超出|耗尽|用尽|打满|满了|不够|上限|失败)|"
    r"(?:拿|获取|申请|建)不(?:到|了)" + _SPAN + r"(?:连接|会话)|连不上|无法连接|"
    r"too\s+many\s+(?:connections|clients)|connection\s+(?:slots|limit|refused|timed?\s*out)|超时|time[d\s]*out", re.I)

GROUPS: Tuple[Tuple[str, Pattern[str]], ...] = (
    (KIND_OBJECT, OBJECT_WORDS), (KIND_DATA, DATA_WORDS), (KIND_PERMISSION, PERMISSION_WORDS),
    (KIND_PLAN, PLAN_WORDS), (KIND_ERROR, ERROR_WORDS),
)

RULE = "quiet_not_normal"           # 停止评估 triggered_rules 里的标记:摘要据此给引导取证的那句和标题
GAP = "此刻没有在跑的压力，不能说明对象、数据或计划层面的现象正常；还差所问%s本身的取证"
NEXT_STEP = ("下一步：此刻安静说明不了所问的%s，按这个现象去查对应的对象、数据、权限或执行计划；"
             "查到之前不要交「数据库侧正常」，实在取不到再交下方模板。")
TITLE = "判断模板（此刻安静说明不了所问现象：先按上方下一步取证再交；时限不够时才用本模板）"


def named(question: str) -> Tuple[str, ...]:
    """原话点名的、此刻安静说明不了的现象类(按 GROUPS 的顺序);没有时为空元组。"""
    text = question or ""
    rest = LOAD_ERROR_WORDS.sub(" ", text)
    kinds = list(dict.fromkeys(kind for kind, words in GROUPS if words.search(rest)))
    if KIND_ERROR not in kinds and GENERIC_ERROR_WORDS.search(rest) and not LOAD_ERROR_WORDS.search(text):
        kinds.append(KIND_ERROR)
    return tuple(kinds)


def gap_text(kinds: Sequence[str]) -> str:
    """原话点名了这几类现象、此刻又安静时的停止评估原因(同时是 inconclusive 模板里的 missing_evidence)。"""
    return GAP % "、".join(kinds) if kinds else ""


def summary_lines(stop, question: str) -> list:
    """首诊摘要里停止评估之后的那句下一步:只在停止评估带着本规则的标记时给。"""
    kinds = named(question)
    if RULE not in tuple(getattr(stop, "triggered_rules", ()) or ()) or not kinds:
        return []
    return [NEXT_STEP % "、".join(kinds)]


def title(stop) -> str:
    """判断模板的标题:带本规则标记时换成「先取证再交」,否则为空串(用原标题)。"""
    return TITLE if RULE in tuple(getattr(stop, "triggered_rules", ()) or ()) else ""
