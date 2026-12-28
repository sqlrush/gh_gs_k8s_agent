"""处置在写作素材里的「正文照写」提示(v1.7.3):维护操作的具体语句、先后顺序、先例一句带过。

写作模型推理浅、素材又长,规则只放在写作要求里时常被漏掉:
- 人工执行写成能照抄的整句(v1.7.3 rc8):「实施方式=由 DBA 经审批后人工执行」,执行方并进这句、不再单列「执行人=」,
  审批要求按本条的审批字段(待审批 / 已取得时带「经审批后」);写作要求里 relayed_facts.MANUAL_RULE 要求原样写出这句。
  (rc6 曾逐条给括注,素材字节预算紧,rc7 撤掉;这里只换字段的值,不另加行。)
- 处置是对具体对象的维护操作(推进序列、重建索引、停用作业、清理或收集统计这类)时,正文常只写动作名称
  (「推到最大值之后」「重建该索引」),不写实际要执行的语句。这里点明正文要用代码块写出这一步的语句:
  处置原文里已经写了语句的,原样给出;没写的,只要求按目标对象写,数值照实测,不由工具替模型拼语句。
  只能用系统函数完成的(删除、推进复制槽这类,v1.7.3 rc10)不要语句,写「动作 + 对象名」:写作要求禁写系统函数,
  原来同时要求「写语句」和「系统函数不写」,两头打架。
- 未采用的先例对照只留首句,免得几条旧案的区分说明把本次实测淹没。

只看本条处置自己的字段,不读台账、不改判断。纯函数。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Sequence

# 维护语句(处置原文里已写出时原样给出):DDL / 维护命令 / 序列取值函数,不含 pg_* / gs_* 系统函数(写作要求禁写)
_STATEMENT = re.compile(
    r"(?<![A-Za-z_])(?:"
    r"(?:ALTER|CREATE|DROP|REINDEX|VACUUM|ANALYZE|TRUNCATE|CLUSTER)\s+[^。；;\n`，（）\u4e00-\u9fff]{3,160}"
    r"|SELECT\s+(?:setval|nextval)\s*\([^)\n]{1,120}\)"
    r")", re.I)
_SYSTEM_FUNC = re.compile(r"(?<![A-Za-z_])(?:pg|gs)_[a-z_]+\s*\(", re.I)
# 对具体对象做维护的处置:动作词 + 对象类别(中英文)。只决定要不要提示写出语句,不决定语句内容
_MAINT_VERB = re.compile(r"推进|推到|重置|校正|同步|重建|删除|删掉|清理|停用|暂停|禁用|停掉|收集|回收|"
                         r"setval|reindex|rebuild|vacuum|analyze|drop|alter|disable|broken", re.I)
_MAINT_OBJECT = re.compile(r"序列|sequence|索引|index|复制槽|slot|作业|定时任务|job|统计信息|死元组"
                           r"|(?<![A-Za-z0-9_.])[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*(?![A-Za-z0-9_(])", re.I)   # 或点了 模式.对象
_MAINT_KINDS = ("收集统计信息", "建索引", "清理死元组")
# 流程规范类的处置(v1.7.7,例如「规范分区维护操作流程：后续……删除分区时同步维护全局索引」):开头一句是规范 / 完善某个流程、制度,或「后续 / 今后做某类操作时，……」讲以后怎么做,或把一步固化进流程。
# 它讲的是以后的做法,不是现在要对对象动手的维护操作:不算生产变更、不补五要素、不要求写语句
_PROCESS_LEAD = re.compile(r"^[^。；;，,：:]{0,30}?(?:规范化?|完善|固化|优化|建立|制定|修订|梳理)[^。；;，,：:]{0,12}"
                           r"(?:流程|规范|制度|机制|检查项|清单)")
_FUTURE_LEAD = re.compile(r"^(?:后续|今后|以后|此后|下次)[^。；;，,：:]{0,40}?时[，,]")      # 「以后做某类操作时，……」
_PROCESS_STEP = re.compile(r"(?:流程|规范|制度)[^。；;，,]{0,4}(?:中|里)(?:增加|加入|固化|补充)")
_SENTENCE_END = re.compile(r"[。；;]")

# 只能用系统函数完成的维护(删除、推进复制槽这类,v1.7.3 rc10):系统函数不进正文,写「动作 + 对象名」,不要求语句。
# 与 playbook._SLOT 同一组词,不收裸的 slot
_FUNCTION_ONLY = re.compile(r"复制槽|replication[ _]?slots?", re.I)
STATEMENT_GIVEN = "具体语句=正文用代码块原样写出这条语句并写明需人工执行：%s"
STATEMENT_BY_NAME = "具体语句=这一步只能用系统函数完成，正文写「动作 + 对象名」，不写语句"
STATEMENT_ASKED = ("具体语句=正文用代码块写出这一步实际要执行的语句（对象名照目标对象原样写，取值照上面的实测读数；"
                   "本次没读到的取值写成执行前先查的占位，不编数），不能只写动作名称；系统函数（pg_* / gs_*）不写，"
                   "改写成「动作 + 对象名」")
ORDER_RULE = "- 同一根因的几步处置按列出的先后写「先……，再……」，每步都做，不写成可选。"
MANUAL_FIELD = "实施方式=%s"
# 执行方的归属标签去掉「侧」:「由应用侧人工执行」「由 DBA 侧……」读着别扭
_ACTOR = {"应用侧": "应用方", "运维侧": "运维", "DBA 侧": "DBA", "DBA侧": "DBA"}
NEEDS_APPROVAL = ("需要且待审批", "需要且已取得")      # 这两种审批状态的处置写「经审批后」
_ASCII_EDGE = re.compile(r"[A-Za-z0-9]")


def given_statements(text: str) -> List[str]:
    """处置原文里已经写出的维护语句(去掉反引号与句末标点,系统函数不收)。"""
    found = []
    for hit in _STATEMENT.finditer(text or ""):
        stmt = hit.group().strip().rstrip(",.;").strip()
        if stmt and not _SYSTEM_FUNC.search(stmt):
            found.append(stmt)
    return list(dict.fromkeys(found))


def is_maintenance(act) -> bool:
    """对具体对象的维护操作:类别是维护类,或原文同时有维护动作词与对象类别,且有目标对象或原文点了对象。"""
    text = " ".join(filter(None, (getattr(act, "text", ""), getattr(act, "target", ""))))
    kind = getattr(act, "kind", "")
    if kind in ("调参数", "加监控", "复查观察", "应用侧处理", "改语句", "合并小事务"):
        return False
    if kind == "结束会话" or is_process_rule(getattr(act, "text", "")):
        return False
    return kind in _MAINT_KINDS or bool(_MAINT_VERB.search(text) and _MAINT_OBJECT.search(text))


def is_process_rule(text: str) -> bool:
    """处置讲的是流程规范(规范某个流程、以后怎么做、把一步固化进流程),不是现在对对象动手。"""
    body = (text or "").strip()
    return bool(_PROCESS_LEAD.search(body) or _FUTURE_LEAD.search(body) or _PROCESS_STEP.search(body))


def statement_hint(act) -> str:
    """维护操作那一条处置的「具体语句」行;不是维护操作时为空串。"""
    if not is_maintenance(act):
        return ""
    given = given_statements(getattr(act, "text", ""))
    if given:
        return STATEMENT_GIVEN % "；".join("`%s`" % s for s in given[:3])
    text = " ".join(filter(None, (getattr(act, "text", ""), getattr(act, "target", ""))))
    return STATEMENT_BY_NAME if _FUNCTION_ONLY.search(text) else STATEMENT_ASKED


def manual_line(who: str, approval_first: bool) -> str:
    """人工执行那条处置的「实施方式=」整句:有执行方时「由 X(经审批后)人工执行」,没有时「需(经审批后)人工执行」。
    X 两端是字母数字时前后各空一格(由 DBA 经审批后人工执行),中文执行方不空格。"""
    actor = _ACTOR.get((who or "").strip(), (who or "").strip())
    tail = ("经审批后" if approval_first else "") + "人工执行"
    if not actor:
        return MANUAL_FIELD % ("需" + tail)
    left = " " if _ASCII_EDGE.match(actor[0]) else ""
    right = " " if _ASCII_EDGE.match(actor[-1]) else ""
    return MANUAL_FIELD % ("由" + left + actor + right + tail)


def needs_order_rule(actions: Sequence, root_of) -> bool:
    """同一根因挂了两条及以上处置,且其中有对具体对象的维护操作(停作业、推序列、重建索引这类,先后错了白做)。
    按 root_of(act) 归并,认不出根因的不算。只有会话、应用侧这类处置的不给(素材字节预算,止血/根治已有写法)。"""
    groups: dict = {}
    for act in actions:
        root = root_of(act)
        if root is not None:
            groups[root] = groups.get(root, ()) + (act,)
    return any(len(acts) >= 2 and any(is_maintenance(a) for a in acts) for acts in groups.values())


def first_sentence(text: str, limit: int = 120) -> str:
    """多段文字只留首个非空行;仍超过 limit 时截到 limit 以内最后一个句末标点,没有就硬截加「…」。"""
    line = next((part.strip() for part in str(text or "").splitlines() if part.strip()), "")
    if len(line) <= limit:
        return line
    head = line[:limit]
    ends = [m.end() for m in _SENTENCE_END.finditer(head)]
    return head[:ends[-1]] if ends and ends[-1] >= limit // 3 else head.rstrip() + "…"


def join_unique(parts: Iterable[str]) -> List[str]:
    return list(dict.fromkeys(p for p in parts if p))
