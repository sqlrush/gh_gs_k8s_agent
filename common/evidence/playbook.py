"""按现象挂的领域写作要点(v1.7.2):渲染写作要求时追加(renderer 调 rules(ledger))。

**为什么要有这一层。** 写作要求里只有通用的「调参数写当前值、方向和代价」。碰到处置有固定套路的现象,
模型常见三种偏差:漏写参数现值(值不在台账里,只好写「本次未核对」)、方向写反(把缩短等待上限当处置)、
几类原因之间停在「分不开」不给倾向,或者把只在特定时刻才会发生的那一类排在第一。这里按现象给几行
领域要点:各类原因各自成立的条件、调整方向和各自代价、由谁评估执行,以及「哪些读数能分开几类、哪些不能」。

**只给机制与做法,不点具体对象。** 对象、时刻、数字一律来自台账;参数现值只引台账里有编号的读数,
没有就写「当前值本次未核对」。现象认不出时返回空列表,写作要求不变。

现有一类:备库查询被恢复冲突取消(认法与首诊同一套,common/triage/standby_cancel)。

(v1.7.2 rc9)另按根因与处置本身给几类固定套路的要点(disposal_rules):结束或取消会话的代价写全、
长事务 / 事务内空闲与同步备拖慢提交的根治成套写、排队 DDL 重做带较短的锁等待超时、旧快照挡住清理时
不用 VACUUM FULL 且要等下一轮清理、库级或账号级连接上限不动实例级上限、实测里有账号就点名账号。
只看根因标题、机制、所引读数和处置原文,会话构成里顺带出现的等待不算。参数读数在要点里带上读到的值,
所引条目由 renderer 并进引用集合(cited),不再落进「正文禁提」。
"""
from __future__ import annotations

import re
from typing import Dict, List, Sequence

from .. import cumulative
from ..kb import version_facts
from ..triage import standby_cancel
from . import action_defaults, readings, row_guidance
from .ledger import EvidenceItem, EvidenceLedger

MAIN_PARAMS = (standby_cancel.FEEDBACK, standby_cancel.STREAMING_DELAY)
UNCHECKED = "当前值本次未核对"      # 与写作要求里处置那条(DISPOSAL_RULE)同一说法

# 下面这些句子原样进写作要求;不用内部词(首诊、素材、证据门、检查码、「列名=值」),也不写具体视图名、列名
STANDBY_PARAMS = "- 参数现值：处置里提到 %s 时写本次读到的当前值；本次没读到的写「" + UNCHECKED + "」，不按经验写默认值。"
STANDBY_READ = "本次读到的：%s。"
READ_VALUE = "%s 为 %s（见 %s）"      # 读得出值的参数(v1.7.2 rc9):值写进要点,免得只给编号、正文只好写「本次未核对」
READ_IDS = "%s 见 %s"
STANDBY_KINDS = ("- 两类恢复冲突各自成立的条件：锁冲突要有持排他锁的回放操作（TRUNCATE、DROP、ALTER、VACUUM 截断表尾等）"
                 "落在被取消的查询正在读的表上，而且回放的时刻要和查询被取消的时刻对得上，只在这些操作发生的那一刻才会出现；"
                 "快照冲突是主库清理掉了备库查询还要看的旧版本，在 hot_standby_feedback 关、等待上限短、备库上又有长查询时是常态，"
                 "没有特别的操作也会反复出现。")
SPLIT_LEAD = "- 参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突；要分清得看按冲突类型拆开的库级冲突计数。"
COUNTS_SEPARATE = "本次这份计数已经分出哪一类为主（见 %s），结论按它写。明确说出同库同统计起点下各类累计次数，哪一类可确认为频繁冲突的主因、哪一类排除为累计主因，解释机制。对某一次报表取消及指定时段的分布另查增量、清理和回放日志。"
COUNTS_SEEN = "本次有这份计数（见 %s），按各类的多少写哪一类为主，差得不多时照实写两类都有。"
COUNTS_MISSING = ("本次没有拿到这份计数：按上面两类各自的条件哪一类满足来排可能性，开头写更可能的那一类和依据（条件、时长、"
                  "时刻对不对得上），只在特定操作那一刻才会发生的那一类不排在前面，除非时刻对得上；"
                  "「还差」里写明缺的就是这份按冲突类型拆开的库级冲突计数。")
# 这几个参数不在参数建议的允许清单里(common/guc_policy.py,红线「视角」条):只写成请 DBA 评估取舍、说明作用和代价,
# 与 triage/replay_conflict.REVIEW_TEXT 同一种写法;参数名与调整动词不放进同一个分句
STANDBY_ACTIONS = ("- 处置先应用侧：长报表拆小、分批跑，或挪到专门跑报表的备库，不和要求低延迟的备库混用；锁冲突为主时，"
                   "把持排他锁的维护操作挪开报表时段。参数放最后，只写成请 DBA 评估取舍后人工执行，说明作用和代价，"
                   "不写成改参数的建议：hot_standby_feedback 为 on 时主库会为备库查询留着旧版本，快照冲突会少，"
                   "代价是主库清理被推迟、表可能膨胀；max_standby_streaming_delay / max_standby_archive_delay 越长，"
                   "回放为查询等得越久，取消会少，代价是备库数据滞后变大（-1 是一直等，滞后没有上限）；"
                   "等待上限越短、feedback 为 off，取消只会更频繁。")


def standby_cancel_asked(ledger: EvidenceLedger) -> bool:
    """原话里认出「备库查询被恢复冲突取消」,或台账里有首诊为这个现象读到的参数。"""
    return standby_cancel.relevant(ledger.query_text) or any(
        it.source in standby_cancel.SOURCES for it in ledger.items)


def _mentions(item: EvidenceItem, name: str) -> bool:
    if name in item.objects or item.metric == name:
        return True
    return bool(re.search(r"(?<![\w])%s(?![\w])" % re.escape(name), item.summary or ""))


def param_reads(items: Sequence[EvidenceItem], names: Sequence[str]) -> Dict[str, List[str]]:
    """每个参数在台账里有读数的条目编号(实测,按台账顺序);没有读数的参数不出现。"""
    out: Dict[str, List[str]] = {}
    for name in names:
        ids = [it.id for it in items if it.kind == "measured" and _mentions(it, name)]
        if ids:
            out[name] = ids
    return out


def _value_in(item: EvidenceItem, name: str) -> str:
    """条目里这个参数读到的值:metric 就是它时取 value,否则从摘要里认「名=值」「名 的 现值 = 值」;认不出为空。"""
    if item.metric == name and item.value not in (None, ""):
        return str(item.value)
    found = re.search(r"(?<![\w])%s\s*(?:的\s*现值\s*)?=\s*([^\s；;，,。（(）)]+)" % re.escape(name), item.summary or "")
    return found.group(1) if found else ""


def param_values(items: Sequence[EvidenceItem], reads: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """param_reads 的每个参数读到的值(去重,按台账顺序);一个都认不出的参数不出现。"""
    by_id = {it.id: it for it in items}
    out: Dict[str, List[str]] = {}
    for name, ids in reads.items():
        values = list(dict.fromkeys(v for v in (_value_in(by_id[i], name) for i in ids) if v))
        if values:
            out[name] = values
    return out


def _read_line(name: str, ids: Sequence[str], values: Dict[str, List[str]]) -> str:
    if name in values:
        return READ_VALUE % (name, "、".join(values[name]), _ids(ids))
    return READ_IDS % (name, _ids(ids))


def cited_ids(ledger: EvidenceLedger) -> List[str]:
    """要点里点了编号的参数读数(renderer 并进 cited,这几条不落进「正文禁提」);认不出现象时为空。"""
    if not standby_cancel_asked(ledger):
        return []
    reads = param_reads(ledger.items, standby_cancel.PARAMS)
    return list(dict.fromkeys(i for ids in reads.values() for i in ids))


def counter_ids(items: Sequence[EvidenceItem]) -> List[str]:
    """按原因拆开的计数(cumulative.CAUSE_SPLITS 登记的族,冲突按类型拆开即在其中)的实测条目编号。"""
    return [it.id for it in items if it.kind == "measured"
            and cumulative.family(str(it.metric or "")) in cumulative.CAUSE_SPLITS]


def _ids(ids: Sequence[str]) -> str:
    return "、".join("[%s]" % i for i in ids)


def split_line(items: Sequence[EvidenceItem]) -> str:
    """分项计数那一行:已分出主次(readings.separates,与已确证的写法一致)、有计数但没分出、没有计数三种说法。"""
    separating = [it.id for it in items if readings.separates(it)]
    if separating:
        return SPLIT_LEAD + COUNTS_SEPARATE % _ids(separating)
    counters = counter_ids(items)
    return SPLIT_LEAD + (COUNTS_SEEN % _ids(counters) if counters else COUNTS_MISSING)


def standby_cancel_rules(ledger: EvidenceLedger) -> List[str]:
    reads = param_reads(ledger.items, standby_cancel.PARAMS)
    params = STANDBY_PARAMS % "、".join(MAIN_PARAMS)
    if reads:
        values = param_values(ledger.items, reads)
        params += STANDBY_READ % "；".join(_read_line(n, ids, values) for n, ids in reads.items())
    return [params, STANDBY_KINDS, split_line(ledger.items), STANDBY_ACTIONS]


# 表持久性一类的问题(非日志表、重启后中间表空了);版本要点(version_rules)也按它认
PERSISTENCE_QUESTION = r"非日志表|中间表.{0,22}空|重启.{0,30}(?:空|丢|不见)"
VERSION_LEAD = "- 版本要点："       # 不超过 6 个汉字的标签,出口清理不用登记

# 问题只决定需要解释什么，不充当实测。正文里的状态、数量、时间仍取自所引证据。
_QUESTIONS = (
    (r"外键|(?:主表|父表).{0,30}(?:清理|删除|慢)|清理.{0,20}主表",
     "删除父行时要查哪些子表，逐个对照约束名、列和索引前导顺序。单有索引不能证明可用。"
     "若确实缺前导覆盖，说明重复查找的代价，建议按外键顺序补建索引，由 DBA 经审批后人工执行，并复测同批量。"),
    (r"分区.{0,18}(?:删除|维护|清理|删掉)|全局索引",
     "分别交代全局与局部索引的有效、可用状态。逐列核对范围和唯一性，补查同一对象的索引定义，结合 CREATE UNIQUE INDEX、GLOBAL 或 LOCAL 等明确标志，缺证据才写未知，不能从名称猜测。核实分区维护的原始 DDL 有无同步维护全局索引"
     "（UPDATE GLOBAL INDEX）及查询前后计划，区分实测不可用与推测扫描变慢。若证实需修复，"
     "交代审批、DBA 人工处理的影响和复验，不能由索引存在或扫描次数为零断定状态。"),
    (r"触发器|流水.{0,18}(?:不再|没|不涨|停|新增)",
     "先核对写入路径上的表、触发事件、函数和升级时点。升级时停用后未恢复是待查方向。"
     "分别解释普通、禁用和仅复制场景触发，核实当前会话角色。恢复前排查重复写入，"
     "若确认禁用且需要恢复，经审批由 DBA 在维护窗口人工执行 ENABLE TRIGGER，复验新流水后按业务键去重核账补历史缺口。"),
    (PERSISTENCE_QUESTION,
     "先对齐启动、表创建、报表最后正常时间，统计重置不证明重启。按现场版本核对异常恢复日志、表的 relpersistence 与普通表对照。若为 UNLOGGED，解释数据不受常规 WAL 回放保护，"
     "区分异常恢复和正常重启。若建表晚于启动，先核实是否重建。列举同类表时核对现场版本的关系类型和分区属性，勿把其他版本的 relkind 取值直接当作分区筛选条件。核实当时的作业、清表与重建记录，不能靠当前作业清单排除历史操作。"
     "说明从业务源核对并重建数据的前提和审批边界。"),
    (r"主键冲突|重复键|唯一键冲突|duplicate key",
     "区分重复键报错值、序列记录值和表内最大键值。若迁移显式导入键值，核实关联序列是否同步，"
     "说明失败重试、并发取号与回滚的影响。校正需先确认归属和写入边界，复验新写入及其他迁入对象。"),
    (r"空闲事务|事务中空闲|idle in transaction",
     "分组写出应用、账号、可辨认语句特征、数量和起始时间，先说哪组占主导。"
     "起点分布能说明近期新开，净增长需两次同口径独立采样，复用只算一次。最老若干个不能代表总体。分别交代已采到的库级超时和未核实的会话覆盖。核实连接池占用、旧版本清理和异常路径回滚，"
     "未取得发布记录时保留应用变更原因。"),
    (r"连接数超限|too many connections|数据库连接限额",
     "分别核对普通账号可用连接数、实例上限、目标库占用和库级限额，区分已有连接与扩容后的新连接。"
     "已获授权条目有目标库字段时复用，缺少应用连接池实测不能断言池已用尽。"),
    (r"取号|自治事务|autonomous.transaction|取不到连接|连接池.{0,10}(?:等待|耗尽|满)",
     "区分业务连接池、实例和自治事务三种范围，核对持锁者是否轮换、表行数和页数、锁等待与页面争用。"
     "将批次并发、主调与自治会话、取号对象对齐，活动数不能和总数相加。没有应用池可借数与排队读数时注明待核。当前采样有余量只能说明采样时未满，先保持连接上限不变，核对整个故障时段的峰值和拒连日志。"
     "若确认热点，说明先控制哪路并发，如何复核等待和吞吐。"),
    (r"事务号.{0,20}(?:失败|容纳|跨度)|catalog_xmin|oldestxmin|fit xid",
     "核对报错对象、回收下限、各槽的 catalog_xmin 和事务号跨度，区分被挡的清理与损坏。"
     "确认下游不再使用的遗留槽才考虑由 DBA 经审批后人工删除，复查边界推进及下一轮清理效果。"),
    (r"作业.{0,30}内存|内存.{0,30}作业|批处理.{0,20}内存",
     "保留运行作业名、过程和会话号，核对开始时间与内存上下文。一次峰值不能证明泄漏。"
     "缺调用参数不要猜值，下一次同批次复采执行中、结束后和连接归还时的内存，分离其他作业。"),
    (r"通用计划|批量汇总|作业汇总|批量.{0,10}超时",
     "对照历史与现场计划的连接节点、估算及实际行数，解释内层访问被放大的条件。"
     "查绑定方式、缓存与数据倾斜。通用计划可能忽略参数差异，只看到历史切换不足以证明。先控制并发，按同组参数对比耗时，延长超时会让资源占用更久。"),
)


def question_rules(text: str) -> List[str]:
    return ["- 核对后按实测回答，缺证据时只写待验证条件。" + hint for pattern, hint in _QUESTIONS
            if re.search(pattern, text or "", re.I)][:2]


def version_rules(ledger: EvidenceLedger, text: str = "") -> List[str]:
    """本环境内核的版本要点(v1.7.7 P5,common/kb/version_facts):问的是表持久性时两条都给(分区看 parttype、
    改持久表的四步);否则只在 text(根因与处置原文)写到 relkind 取 'p' 或要改成持久表时给对应那条。"""
    persistence = bool(re.search(PERSISTENCE_QUESTION, ledger.query_text or "", re.I))
    found = version_facts.notes(text, ledger.env_summary, persistence=persistence)
    return [VERSION_LEAD + note for note in found]


def rules(ledger: EvidenceLedger) -> List[str]:
    """认出的现象各给几行写作要点;一个都认不出时为空。"""
    out = standby_cancel_rules(ledger) if standby_cancel_asked(ledger) else []
    out.extend(row_guidance.guidance(ledger.items))
    if not ledger.is_inspect:
        out.extend(question_rules(ledger.query_text))
        out.extend(version_rules(ledger))
    return out


# ---------------------------------------------------------------- 处置有固定套路的几类根因(v1.7.2 rc9)
# 每条以写给写作者的引子开头(answer-notes.js 只收这一段,照抄进正文时去掉),冒号后面是给用户也通顺的做法与代价,照抄留着。
# (v1.7.2 rc9 二轮)会话代价曾被读成「别断」(回答写「不建议批量断开……会回滚」、不给止血):长事务那条先写止血是经确认后结束会话,
# 代价写成执行前要确认的事;根因是长事务时即使还没有处置也给代价那条
# 不写具体对象、数值;参数名不和调整动词放进同一个分句,被排除的参数只报余量。
SESSION_END = ("- 结束或取消会话的，代价写成执行前要确认的事、不当作不做的理由：未提交的改动会回滚；对应作业要重跑；"
               "重跑前核对有没有重复处理或重复入账。")
IDLE_TXN_FIX = ("- 长事务或事务内空闲的，止血写成经确认后由 DBA 结束这些会话；根治成套写：应用及时提交或开自动提交，"
                "DBA 评估设空闲事务超时，巡检加最老事务时长告警。")
SYNC_COMMIT_FIX = "- 提交在等同步备确认引起的，根治写成一套：备机磁盘使用率和写盘耗时告警；由 DBA 评估同步备冗余（多一台候选同步备）。"
QUEUED_DDL_FIX = "- 排队等锁的 DDL，写明改到低峰重做、带较短的锁等待超时。"
# (v1.7.3 rc9)否定开头、理由另起一句并用「它」指代:回答曾先讲理由、句尾才否定,或在「不要」和动作之间插条件
CLEANUP_BLOCKED = ("- 旧事务或旧快照挡住清理的，写明两点：不要对这张表做 VACUUM FULL。旧快照还在时它一样清不掉，还要锁表。"
                   "挡住的事务结束后，正在跑的这一轮也清不掉，要等下一轮清理才见效。")
# (v1.7.3 rc10)根因文字写的是复制槽时换槽版主语,逐段对应上句:「旧快照还在时」「挡住的事务结束后」对不上槽
CLEANUP_BLOCKED_SLOT = ("- 复制槽挡住清理的，写明两点：不要对这张表做 VACUUM FULL。槽还挡着时它一样清不掉，还要锁表。"
                        "槽推进或删除后，正在跑的这一轮也清不掉，要等下一轮清理才见效。")
# (v1.7.2 rc9 二轮)原来写「不建议调实例级上限、不写带条件的说法」,回答反倒大谈调不调它(否定在后、夹在中间),
# 读的人看成要调:改成被排除的那一级只报实测余量,处置里不提它
SCOPED_CONN_LIMIT = ("- 连接被库级或账号级上限挡住的，处置写调这一级的上限或收紧连接池；"
                     "实例级上限只报实测余量（「实例级连接 N/M，没到上限」），不写调不调它。")
# (v1.7.3)会话由定时作业 / 调度任务发起时,回答常只写停作业、或把结束会话写成可选:两步都要、先后固定
JOB_SOURCE_FIX = ("- 占着资源或挡住别人的会话是定时作业、调度任务发起的，止血两步都写、顺序固定：先停用或暂停这个作业，"
                  "再由 DBA 结束它已经在跑的会话；只停作业不结束会话，已经在跑的那个还在；只结束会话不停作业，下一轮调度"
                  "又会起来。两步都不是可选项。")
# (v1.7.3)维护类处置正文常只写动作名称(「推到……之后」「重建该索引」),不写语句;有处置时逐条在建议要素里提示
# (action_writing.statement_hint),这里只管还没有能确定的处置、只写处置方向的时候;(v1.7.3 rc9)列举补上授权,与 common.md 一致;
# (rc10)复制槽移出列举:删槽只能用系统函数,写「动作 + 对象名」,不再同时要语句又禁系统函数
MAINT_STATEMENT = ("- 处置方向里有对具体对象的维护操作（授权、序列、索引、作业这类）的，写出这一步要执行的具体语句，放进代码块，"
                   "对象名照原样写、取值照实测（本次没读到的写成执行前先查的占位，不编数），并写明需人工执行；"
                   "只能用系统函数完成的（删除复制槽这类）写「动作 + 对象名」，不写语句。")
# (v1.7.3)只写处置方向时(还没有能确定的处置),人工执行的说法常被写成「由 DBA 经审批执行」,「人工」两字丢了
MANUAL_DIRECTION = ("- 处置方向里由 DBA 或运维动手的那一步，写成「由……经审批后人工执行」，「人工执行」四个字照写，"
                    "不写成「经审批执行」「按流程执行」。")
ACCOUNT_NAMED = "- 实测里有数据库账号的，处置和结论直接点名这个账号；应用名不是账号名，没取到账号的写「账号本次没取到」。"

_ENDS_SESSION = re.compile(r"(?:结束|终止|取消|断开|杀掉|撤回)[^。；;\n]{0,16}?(?:会话|连接|查询|语句|DDL|事务)"
                           r"|terminate_backend|cancel_backend|(?<![A-Za-z])kill(?![A-Za-z])", re.I)
_LONG_TXN = re.compile(r"空闲事务|事务内空闲|事务中空闲|idle in transaction|长事务|最老事务|事务已持续|未提交的事务", re.I)
_SYNC_COMMIT = re.compile(r"同步备|同步复制|wait wal sync|等待日志同步|日志同步到备|备机确认", re.I)
_QUEUED_DDL = re.compile(r"(?<![A-Za-z])(?:DDL|(?:ALTER|TRUNCATE|DROP|REINDEX|LOCK)\s+TABLE|VACUUM\s+FULL)(?![A-Za-z])", re.I)
_WAITS_LOCK = re.compile(r"等锁|锁等待|排队|排在|阻塞|拿到锁|acquire lock", re.I)
_CLEANUP = re.compile(r"清理|vacuum|死元组|dead tuple|膨胀", re.I)          # 「回收连接」这类不算
_SLOT = r"复制槽|replication[ _]?slots?|catalog_xmin"          # 不收裸的 slot(时间段也叫 slot)与列名 slot_name
_OLD_SNAPSHOT = re.compile(r"旧快照|xmin|长事务|最老事务|事务内空闲|idle in transaction|挡住清理|挡着回收|挡住回收|" + _SLOT, re.I)
# 只靠复制槽词认出「挡住清理」时,根因自己还要讲到表的清理:复制槽只挡 WAL 回收的不算
_TABLE_CLEANUP = re.compile(r"死元组|dead[ _]?tuples?|n_dead_tup|膨胀|bloat|(?<![A-Za-z])(?:auto)?vacuum|冻结|freeze|表清理", re.I)
_SCOPED_LIMIT = re.compile(r"datconnlimit|rolconnlimit|(?:库|数据库|账号|用户|角色)级(?:的)?连接(?:数)?上限"
                           r"|too many connections for (?:database|role|user)", re.I)
_ACCOUNT = re.compile(r"usename|rolname|账号|用户名", re.I)
_JOB = re.compile(r"作业|定时任务|调度任务|(?<![A-Za-z_])(?:job|jobs|dbms_job|dbe_task)(?![A-Za-z_])", re.I)
_SESSION = re.compile(r"会话|事务|持锁|阻塞|挡住|pid|sessionid|正在执行|仍在运行|backend", re.I)
_MAINT_TARGET = re.compile(r"序列|sequence|索引|index|复制槽|replication slot|slot_name|作业|job", re.I)


def _root_text(ledger: EvidenceLedger, judgment) -> str:
    """根因标题、对象、机制、还差什么,加上根因所引读数的摘要;没有根因时为空。"""
    roots = judgment.confirmed_root_causes() if judgment is not None else ()
    by_id = ledger.by_id()
    parts = [p for rc in roots for p in (rc.title, rc.primary_object, rc.db_mechanism, rc.mechanism, rc.missing)]
    parts += [by_id[i].summary for rc in roots for i in rc.evidence_ids if i in by_id]
    return "\n".join(p for p in parts if p)


def _root_words(judgment) -> str:
    """根因自己的文字(标题、对象、机制),不含所引读数的摘要:选 CLEANUP_BLOCKED 哪一版只看根因怎么写。"""
    roots = judgment.confirmed_root_causes() if judgment is not None else ()
    return "\n".join(p for rc in roots for p in (rc.title, rc.primary_object, rc.db_mechanism, rc.mechanism) if p)


def _blocks_cleanup(roots: str, words: str) -> bool:
    """旧快照、旧事务挡住表清理;只靠复制槽词命中的,根因自己(words)还要有表清理类词。"""
    if _OLD_SNAPSHOT.search(re.sub(_SLOT, " ", roots, flags=re.I)):
        return True
    return bool(re.search(_SLOT, roots, re.I)) and bool(_TABLE_CLEANUP.search(words))


def _action_text(judgment) -> str:
    acts = judgment.actions if judgment is not None else ()
    return "\n".join(p for a in acts for p in (a.text, a.target, a.kind, a.why, a.risk_reason, a.rollback) if p)


def direction_only(ledger: EvidenceLedger, judgment=None) -> bool:
    """有根因、还没有能确定的处置:回答只写处置方向(MAINT_STATEMENT、MANUAL_DIRECTION、回退那一句按它出)。"""
    return bool(_root_text(ledger, judgment)) and not (judgment is not None and judgment.actions)


# 主因的对象本身是会话(括注里顺带的会话号不算:「stm.p_build_estmt（会话 …，pid …）」的对象是过程)
_SESSION_OBJECT = re.compile(r"会话|(?<![A-Za-z_])pid(?![A-Za-z_])|sessionid|backend", re.I)
_ASIDE = re.compile(r"[（(][^）)]*[）)]")


def session_target(ledger: EvidenceLedger, judgment=None) -> bool:
    """止血对象就是主因会话(v1.7.7):第一个根因(潜在根因按可能性排序,它是主因)点名的对象本身是会话,
    或主因是长事务 / 事务内空闲(止血就是经确认后结束这些会话)。主因是作业过程、语句、表这类时为 False。"""
    roots = judgment.confirmed_root_causes() if judgment is not None else ()
    if not roots:
        return False
    main, by_id = roots[0], ledger.by_id()
    if _SESSION_OBJECT.search(_ASIDE.sub("", main.primary_object or "")):
        return True
    text = [main.title, main.primary_object, main.db_mechanism, main.mechanism, main.missing,
            *(by_id[i].summary for i in main.evidence_ids if i in by_id)]
    return bool(_LONG_TXN.search("\n".join(t for t in text if t)))


def direction_line(ledger: EvidenceLedger, judgment=None) -> str:
    """只写处置方向时的回退要求(action_defaults.direction_rule):主因就是要结束的会话时才带结束会话那半句。"""
    return action_defaults.direction_rule(session_target(ledger, judgment))


def disposal_rules(ledger: EvidenceLedger, judgment=None, submitted: str = "") -> List[str]:
    """根因与处置认出的几类固定套路,各给一行要点(按上面的顺序);一个都认不出时为空。
    submitted:证据门改写前的根因原文(标题、机制);维护对象只在原文里点到时也出 MAINT_STATEMENT(v1.7.3)。"""
    roots, acts = _root_text(ledger, judgment), _action_text(judgment)
    both = roots + "\n" + acts
    long_txn = bool(_LONG_TXN.search(roots))
    picks = (
        (IDLE_TXN_FIX, long_txn),                   # 先写止血是经确认后结束会话,再写代价怎么确认
        (SESSION_END, bool(_ENDS_SESSION.search(acts)) or long_txn),
        (SYNC_COMMIT_FIX, bool(_SYNC_COMMIT.search(roots))),
        (QUEUED_DDL_FIX, bool(_QUEUED_DDL.search(both)) and bool(_WAITS_LOCK.search(both))),
        (CLEANUP_BLOCKED_SLOT if re.search(_SLOT, _root_words(judgment), re.I) else CLEANUP_BLOCKED,
         bool(_CLEANUP.search(roots)) and _blocks_cleanup(roots, _root_words(judgment))
         and not standby_cancel_asked(ledger)),          # 备库恢复冲突里的「主库清理」另有上面那一套
        (SCOPED_CONN_LIMIT, bool(_SCOPED_LIMIT.search(roots))),
        (ACCOUNT_NAMED, bool(_SCOPED_LIMIT.search(roots)) or any(_ACCOUNT.search(it.summary or "") for it in ledger.items)),
        (JOB_SOURCE_FIX, bool(_JOB.search(roots)) and bool(_SESSION.search(roots))),
        (MAINT_STATEMENT, direction_only(ledger, judgment) and bool(_MAINT_TARGET.search(roots + "\n" + submitted))),
        (MANUAL_DIRECTION, direction_only(ledger, judgment)),
        # 方向里的每一步也写回退(v1.7.7 P5:生产变更缺回退是处置维度头号失败);有处置时回退逐条在建议要素里补
        (direction_line(ledger, judgment), direction_only(ledger, judgment)),
    )
    picked = [line for line, hit in picks if hit]
    if not re.search(PERSISTENCE_QUESTION, ledger.query_text or "", re.I):      # 问持久性时 rules 已给过
        picked += version_rules(ledger, both + "\n" + submitted)
    return picked
