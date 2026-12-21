"""写作素材里两段「回应用户原话」的内容:用户问到的子问题(必答槽位)与变更归因核对。

- 子问题:用户在主问之外显式问了「会不会再来 / 影响多大 / 要不要处理 / 要不要回滚」时,素材把它们列成必答项,
  并按出口(已确证 / 潜在根因)给通用口径。潜在根因没排除时「会不会再来」不能写成「现在正常了所以不会再来」。
- 变更归因核对:用户把问题归到上线 / 变更上、又有已确证根因时,拿台账里变更类读数点名的对象与根因对象比对,
  给一句结论要点:相交 → 变更与根因相关,回滚能否解决按机制判断;计划证据里有「历史计划用过、现在索引目录里没有的
  索引」落在根因表上 → 也判相关(DDL 对象目录只列现存对象,被删的索引在目录里看不到),同一条计划证据里现行计划在
  根因表上改走的索引及其列序(索引目录的 CREATE INDEX / 「索引(列)」)一并写进结论,解析不到就不写;统计类根因 → 统计信息不随
  应用版本回滚;其余不相交的只说变更清单里没看到直接涉及根因对象的项、要对照变更单核对,不断言回滚无效。
  用到的变更读数、计划证据算作已引用,不再整体列进「正文禁提」。
- 窗口口径:按时段评估、实际评估的快照区间比所问时段宽很多(timewin.DILUTE_FACTOR 倍以上)时,快照区间说明、
  同一对快照上的时段实测、分钟级活跃会话不进「正文禁提」,列作口径说明:正文写清粒度,整段平均会摊薄所问那几分钟的冲高。
- 变更解读要点:用户把问题归到上线 / 变更上、台账里有变更读数、根因不是统计类或锁、也不都是已核实的参数变更时,素材带上
  变更技能的固定解读,不随分支回包丢失:删掉的索引不留在 DDL 对象目录里、要对照变更单(只有参数变化、且变更参数的机理出现在
  根因实测里时不给);补回被删索引用在线重建、审批后由 DBA 人工执行、回滚应用带不回(台账里有 DDL 对象、DDL 条数大于 0
  或计划证据里有被删的索引时才给,v1.7.0)。
- 参数变更(v1.7.0):参数名与受害语句按对象比对永远不相交,结论要点改按参数的作用机理认关联(config_attribution.py)。
- 等待分布:同次会话采样里活跃会话按等待状态的分布(不挂对象的背景实测)常是用户所报的另一个症状(变慢时多数会话在等读写)。
  它不进「正文禁提」,列作待解释的现象:写进现象描述,说明哪些已由根因解释、哪些还没有。同一次采样的活跃会话小结
  (时间模型的「本次前台采样：活跃会话 N 个」)同样处理,不能一边要求写分布、一边禁写同一个总数。

- 「正文禁提」的通用口径(v1.6.2):禁提不能和正文要写的内容冲突。快照号与按快照窗口算的读数是口径,任何情况下都不进禁提;
  没被引用、却与已引用证据共用同一个带小数读数的条目是同一件事的另一种写法,不进禁提;所问窗口内语句级实测没被采用时,
  禁提只写「不要把 SQL N 写成原因(理由)」,语句号与表名本身不禁,别的来源也不再单列这个裸号;根因在库外(读写量持平、单次 IO 变慢)时,
  「近 N 小时 DDL 0 项」这类库内变更读数是排除库内原因的依据,列作「已排除的库内原因」写进正文。

通用机制:只按问题里的说法、台账条目的来源与对象判断,不写任何场景取值。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Sequence, Set, Tuple

from .. import change_hints, timewin
from ..triage import wait_event_delta as twed, winprobe, winsnap
from ..triage.session_mix import WAIT_SOURCE
from . import config_attribution
from .grounding import root_ids
from .ledger import EvidenceItem, EvidenceLedger

QUOTE_MAX = 40
CHANGE_OBJECTS_SHOWN = 6
_CLAUSE = re.compile(r"[，。,；;！？!?\n]")
_CHANGE_EVENT = re.compile(r"上线|发布|发版|变更|升级|部署|割接|改了|调整了")
_CHANGE_SOURCE = re.compile(r"change", re.I)
_CHANGE_CATEGORY = re.compile(r"DDL|GUC|参数|变更|change", re.I)
_NOT_CHANGE = re.compile(r"统计|回收|概况|扫描次数")          # 统计 / 回收时刻、概况计数不是「改了哪个对象」
_INSTANCE = "实例"
_STATS_ROOT = re.compile(r"统计|stats|ANALYZE|估算行数", re.I)
_DDL_EVENT = re.compile(r"DDL 对象目录\(([^)]*)\)")
_SQL_REF = re.compile(r"(?i)^sql\s+(\d+)$")                  # 根因主对象的「SQL <语句号>」写法
_SAMPLE_SOURCE, _SAMPLE_METRICS = "triage.time_model", frozenset({"active_sessions"})   # 同一次会话采样的小结
# 计划证据(sqltune 的 ledgerfacts.lost_sentence)里「历史计划用过、现在索引目录里没有的索引」:索引名(表 X,…)
_LOST_INDEX = re.compile(r"现在索引目录里没有的索引[(（]实测[)）][:：]([^。]*)")
_LOST_ENTRY = re.compile(r"([^\s;；:：(（]+)[(（]表\s*([^\s,，;；)）]+)")
# 同一条计划证据里现行计划走的索引:「Index Scan / Index Only Scan / Bitmap Index Scan using <索引> on <表>」,
# 以及索引目录里它的列序:「CREATE INDEX <索引> ON …(<列>)」或「<索引>(<列>)」
_PLAN_SCAN = re.compile(r"(?:Index(?:\s+Only)?|Bitmap\s+Index)\s+Scan(?:\s+Backward)?\s+using\s+([\w.$\"]+)\s+on\s+([\w.$\"]+)")
_CREATE_INDEX = r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:\S+\.)?%s\s+ON\s+[^(（;；。]*?[(（]([^()（）]+)[)）]"
_NAMED_COLS = r"(?<![\w.$])(?:\S+\.)?%s\s*[(（]([^()（）]+)[)）]"
_GRAIN_SOURCES = (winsnap.SOURCE, winprobe.TASK_WDR, winprobe.TASK_ACTIVE)
GRAIN_HEAD = ("### 口径说明（所问时段比实际评估的快照区间短得多：正文要写清实际评估的是哪一段，按快照算的增量与倍数是"
              "整段平均，所问那几分钟的冲高被摊薄、实际更高；有分钟级实测的，据此说明冲高出在哪几分钟）")

_KINDS = (
    ("recurrence", re.compile(r"会不会再|还会不会|会再(?:次)?(?:出现|发生|来)|还会(?:再)?(?:出现|发生)|以后会不会|再次发生|复发")),
    ("rollback", re.compile(r"要不要回滚|需不需要回滚|该不该回滚|能不能回滚|是否(?:需要|要)?回滚|回滚(?:有没有用|有用吗|能解决|管用)")),
    ("impact", re.compile(r"影响(?:多大|大不大|范围|了多少|有多大|有多少)|影响到(?:哪些|什么|多少)|有没有影响")),
    ("handle", re.compile(r"(?:要不要|需不需要|该不该|是否需要)(?:处理|干预|重启|扩容|介入)")),
)

_GUIDE = {
    ("recurrence", True): "原因确认前仍可能再来：按各潜在根因点名的对象与行为写清什么情况下会再次出现，"
                          "再给不依赖确证、需人工执行的防复发措施；不能因为现在已恢复就说不会再来",
    ("recurrence", False): "根因不消除就会再来：写清触发条件，以及处置做完后靠什么防止复发、看什么确认",
    ("rollback", True): "正面回答要不要回滚：原因尚未确证，说清回滚前要先核对哪一项、回滚的代价，以及不依赖回滚的处置",
    ("rollback", False): "正面回答要不要回滚：按根因机制说明回滚能不能解决（见变更归因核对，没有该段时按根因对象与所问变更的关系说）",
    ("impact", True): "正面回答影响多大：只用素材里的实测数字（受影响的会话数、耗时、时段），取不到的写明取不到",
    ("impact", False): "正面回答影响多大：只用素材里的实测数字（受影响的会话数、耗时、时段），取不到的写明取不到",
    ("handle", True): "正面回答要不要处理：给出明确的「要 / 不要」与理由；处置写成「若确认是这个原因，则……（需人工执行）」",
    ("handle", False): "正面回答要不要处理：结合上面的处置要素给出明确的「要 / 不要」与理由",
}


@dataclass(frozen=True)
class SubQuestion:
    kind: str
    quote: str          # 用户原话里含这一问的那一小句(截短)


def sub_questions(query_text: str) -> Tuple[SubQuestion, ...]:
    """问题里显式的子问题,按出现先后、每类一个。"""
    found: List[Tuple[int, SubQuestion]] = []
    text = str(query_text or "")
    for kind, pattern in _KINDS:
        m = pattern.search(text)
        if m:
            found.append((m.start(), SubQuestion(kind, _quote(text, m.start(), m.end()))))
    return tuple(q for _, q in sorted(found, key=lambda t: t[0]))


def _quote(text: str, start: int, end: int) -> str:
    begin = max((m.end() for m in _CLAUSE.finditer(text, 0, start)), default=0)
    stop = _CLAUSE.search(text, end)
    clause = text[begin:stop.start() if stop else len(text)].strip()
    return clause if len(clause) <= QUOTE_MAX else clause[:QUOTE_MAX] + "…"


# 用户要助手直接动手(v1.7.2 rc7):「帮我把会话杀掉」「麻烦把慢 SQL 停掉」这类,回答要正面说明只读、不会代为执行,再写由谁怎么做。
# 只认祈使框架加动作词:「请 / 帮我 / 麻烦 / 替我 / 给我 / 你来 / 你帮我 / 分句开头的『直接』…… 动作」。下面几种不算:
#   · 发问:动作所在分句和同一句里后面的分句有「吗、会不会、能不能、为什么、？」这类(「直接重启会不会有影响？」);
#   · 陈述过去的事:动作所在分句里有「昨天、之后、有人、已经」这类,或动作后面跟着「了」(「昨天有人直接重启了数据库」);
#   · 分析、解释的请求:框架和动作之间是「看看、分析、解释」这类(「帮我看看为什么删除很慢」,动作词只是在描述现象)。
_ACT_VERB = r"(?:处理|执行|杀|kill|终止|结束|断开|重启|修复|改|调大|调小|调整|清理|删|回滚|搞定|停掉|关掉|停止)"
_ACT_FRAME = (r"(?:请(?:你|您)?(?:帮我|帮忙|替我|给我)?|(?:你|您)?帮(?:我|忙)|替我|给我|麻烦(?:你|您)?|你来|你去"
              r"|(?:^|(?<=[，,。；;！!？?\s]))(?:然后|那就|那|就|再)?(?:你|您|请)?直接(?:帮我|帮忙|替我|给我)?)")
_ACT_FOR_ME = re.compile(r"%s(?P<span>[^，,。；;！!？?\n]{0,16}?)%s" % (_ACT_FRAME, _ACT_VERB), re.I)
_ASKING = re.compile(r"原因|分析|解释|看看|看一下|看下|查查|查一下|说明|告诉我|导致|造成|引起|评估|确认|判断|了解")
_QUESTION = re.compile(r"吗|会不会|能不能|能否|可不可以|可否|是不是|是否|有没有|为什么|为何|怎么|怎样|如何|什么|哪|[？?]")
_PAST = re.compile(r"昨天|前天|昨晚|刚才|刚刚|之前|之后|上次|上周|那天|当时|已经|有人|%s[掉过完好]?了" % _ACT_VERB, re.I)
_CLAUSE_START = re.compile(r"[，,。；;！!？?\n]")
_SENTENCE_END = re.compile(r"[。；;！!？?\n]")


def _asks_to_act(text: str) -> bool:
    """祈使的动手说法:框架加动作词,不是发问、不是陈述过去的事、也不是请人分析解释。"""
    for m in _ACT_FOR_ME.finditer(text):
        begin = max((b.end() for b in _CLAUSE_START.finditer(text, 0, m.start())), default=0)
        clause_end = _CLAUSE_START.search(text, m.end())
        sentence_end = _SENTENCE_END.search(text, m.end())
        clause = text[begin:clause_end.start() if clause_end else len(text)]
        rest_of_sentence = text[begin:sentence_end.end() if sentence_end else len(text)]
        if (_ASKING.search(text[begin:m.start()] + (m.group("span") or "")) or _QUESTION.search(rest_of_sentence)
                or _PAST.search(clause)):
            continue
        return True
    return False


ACT_FOR_ME_RULE = ("- 用户要你直接动手处理：先正面说明本助手只做只读诊断、不会代为执行任何改动，"
                   "再写清由谁（DBA / 运维 / 应用方）、怎么做。")


def act_request_rules(query_text: str) -> List[str]:
    """用户要助手直接动手时追加的一句写作要求;没有这类说法时为空列表。"""
    return [ACT_FOR_ME_RULE] if _asks_to_act(str(query_text or "")) else []


def sub_question_lines(query_text: str, potential: bool) -> List[str]:
    asked = sub_questions(query_text)
    if not asked:
        return []
    lines = ["", "### 用户问到的子问题（每一问都要在正文里正面回答，不能略过）"]
    lines += ["- 「%s」：%s。" % (q.quote, _GUIDE[(q.kind, potential)]) for q in asked]
    return lines


def _bare(name: str) -> str:
    return str(name).strip().strip('"').split(".")[-1].casefold()


def _key(name: str) -> str:
    """比对用的写法:去引号、不计大小写;「SQL N」与语句号 N 是同一条语句。"""
    text = str(name).strip().strip('"')
    sql = _SQL_REF.match(text)
    return (sql.group(1) if sql else text).casefold()


def _dedupe(names: Sequence[str]) -> List[str]:
    """同一对象的几种写法只留一个(先出现的):带模式的优先,裸名在已有带模式写法时去掉(大小写、引号不计);
    「SQL N」与 N 算同一条语句。"""
    qualified = {_bare(n) for n in names if "." in str(n)}
    out: List[str] = []
    seen: Set[str] = set()
    for n in names:
        key = _key(n)
        if not key or key in seen or ("." not in key and key in qualified):
            continue
        seen = seen | {key}
        out.append(str(n).strip())
    return out


def _root_objects(roots: Sequence, ledger: EvidenceLedger) -> List[str]:
    by_id = ledger.by_id()
    names = [n for rc in roots
             for n in [rc.primary_object] + [o for eid in sorted(root_ids(rc)) if eid in by_id for o in by_id[eid].objects]]
    return _dedupe([n for n in names if str(n).strip() and str(n).strip() != _INSTANCE])


def _change_items(ledger: EvidenceLedger) -> List[EvidenceItem]:
    """变更类读数里点名了具体对象的(DDL、参数变化);统计 / 回收更新、概况计数不算。"""
    return [it for it in ledger.items
            if it.kind == "measured" and _CHANGE_SOURCE.search(it.source or "")
            and _CHANGE_CATEGORY.search(it.category or "") and not _NOT_CHANGE.search(it.category or "")
            and any(str(o).strip() and str(o).strip() != _INSTANCE for o in it.objects)]


def _unsure_indexes(ledger: EvidenceLedger, changed: Sequence[str]) -> List[str]:
    """变更里的非主键索引(时间线 DDL 事件标了类型):建在哪张表素材里看不出,不能据此断言变更不含根因对象。"""
    unsure: Set[str] = set()
    for event in ledger.timeline:
        m = _DDL_EVENT.search(str(event.get("summary") or ""))
        if m and m.group(1).startswith("i") and ("非主键" in m.group(1) or "未知" in m.group(1)):
            unsure = unsure | {str(o) for o in event.get("objects") or ()}
    return [o for o in changed if o in unsure]


def _overlap(change_objects: Sequence[str], root_objects: Sequence[str]) -> List[str]:
    roots = {_bare(o) for o in root_objects}
    root_text = " ".join(root_objects).casefold()
    return [o for o in change_objects
            if _bare(o) in roots or re.search(r"(?<![\w.])%s(?![\w])" % re.escape(_bare(o)), root_text)]


def _stats_root(roots: Sequence, ledger: EvidenceLedger) -> bool:
    by_id = ledger.by_id()
    texts = [" ".join((rc.title, rc.primary_object, rc.db_mechanism)) for rc in roots]
    texts += [by_id[e].category + " " + by_id[e].source for rc in roots for e in root_ids(rc) if e in by_id]
    return any(_STATS_ROOT.search(t or "") for t in texts)


def _lost_on_root(ledger: EvidenceLedger, root_objs: Sequence[str]) -> Tuple[List[str], Set[str]]:
    """计划证据里「历史计划用过、现在索引目录里没有的索引」落在根因表上的:(「索引（表 X）」, 证据编号)。
    DDL 对象目录只列现存对象,被删的索引只能从这里对出来。"""
    names: List[str] = []
    ids: Set[str] = set()
    for it in ledger.items:
        if it.kind != "measured":
            continue
        for block in _LOST_INDEX.findall(it.summary or ""):
            found = ["%s（表 %s）" % (name, table) for name, table in _LOST_ENTRY.findall(block)
                     if _overlap([table], root_objs)]
            names, ids = names + found, ids | ({it.id} if found else set())
    return list(dict.fromkeys(names)), ids


def _index_columns(text: str, index: str) -> str:
    """索引目录里这个索引的列序(「a, b」);只认 CREATE INDEX 语句或「索引名(列)」写法,对不上就给空。"""
    name = re.escape(index.strip('"'))
    for pattern in (_CREATE_INDEX, _NAMED_COLS):
        for cols in re.findall(pattern % name, text, re.I):
            parts = [c.strip().strip('"') for c in re.split(r"[,，]", cols)]
            if parts and all(re.fullmatch(r"[\w$]+(?:\s+(?:ASC|DESC))?", c, re.I) for c in parts):
                return ", ".join(parts)
    return ""


def _now_on_root(ledger: EvidenceLedger, ids: Set[str], root_objs: Sequence[str]) -> List[str]:
    """带出被删索引的那几条计划证据里,现行计划在根因表上走的索引:「索引（列序）」;列序对不上只写索引名。
    只解析证据里的名字,解析不到给空,结论保持原样。被删的索引本身不算现行计划。"""
    by_id = ledger.by_id()
    shown: List[str] = []
    for eid in sorted(ids):
        text = (by_id[eid].summary or "") if eid in by_id else ""
        gone = {_bare(name) for block in _LOST_INDEX.findall(text) for name, _ in _LOST_ENTRY.findall(block)}
        for index, table in _PLAN_SCAN.findall(text):
            if _bare(index) in gone or not _overlap([table], root_objs):
                continue
            cols = _index_columns(text, index)
            shown.append("%s（%s）" % (index.strip('"'), cols) if cols else index.strip('"'))
    return list(dict.fromkeys(shown))


def _verdict(changed, root_objs, roots, ledger, lost=(), now=()) -> str:
    hit = _overlap(changed, root_objs)
    if hit:
        return ("所问的变更涉及根因对象 %s，变更与根因相关；回滚能否解决按根因机制判断"
                "（被删的索引、已改写的数据不会随回滚恢复），写清回滚的代价与替代处置" % "、".join(hit))
    if lost:
        moved = "；现在的计划改走 %s" % "、".join(now[:CHANGE_OBJECTS_SHOWN]) if now else ""
        return ("根因表上历史计划用过的索引 %s 现在已不在索引目录里：所问的变更很可能删掉了它（DDL 对象目录只列现存对象，"
                "被删的索引在目录里看不到）%s，变更与根因相关；回滚应用版本带不回被删的索引，要对照变更单核对后在线补回，"
                "写清回滚的代价与替代处置" % ("、".join(lost[:CHANGE_OBJECTS_SHOWN]), moved))
    if _stats_root(roots, ledger):
        return "所问的上线 / 变更涉及的对象不含根因对象；统计信息不随应用版本回滚，回滚解决不了，要靠重新收集统计信息"
    unsure = _unsure_indexes(ledger, changed)
    if unsure:
        return ("变更里有非主键索引 %s，它们建在哪张表、根因语句的计划用没用到，素材里没有直接证据：先核对再判断回滚是否有效"
                "（被删的索引回滚带不回来）" % "、".join(unsure[:CHANGE_OBJECTS_SHOWN]))
    return config_attribution.related_verdict(roots, ledger) or (   # 变更参数的机理出现在根因实测里(v1.7.0)
        "变更清单里没看到直接涉及根因对象的项；DDL 对象目录只列现存对象，被删的索引 / 表在目录里看不到，"
        "是否与这次变更有关要对照变更单或审计日志核对，不据此断言回滚有没有用；按根因机制给出有效处置")


def change_attribution(ledger: EvidenceLedger, roots: Sequence, potential: bool) -> Tuple[List[str], Set[str], List[str]]:
    """(素材行, 用到的变更读数编号, 变更对象)。用户没把问题归到变更上、潜在根因出口、没有变更类对象时都不给。
    变更对象交给调用方:时间线里只点这些对象的 DDL 事件不再列进「正文禁提」。"""
    if potential or not roots or not _CHANGE_EVENT.search(ledger.query_text or ""):
        return [], set(), []
    items = _change_items(ledger)
    changed = _dedupe([o for it in items for o in it.objects if str(o).strip() not in ("", _INSTANCE)])
    root_objs = _root_objects(roots, ledger)
    lost, lost_ids = _lost_on_root(ledger, root_objs) if root_objs else ([], set())
    if not root_objs or not (changed or lost):
        return [], set(), []
    shown = ("、".join(changed[:CHANGE_OBJECTS_SHOWN]) + ("等 %d 个" % len(changed) if len(changed) > CHANGE_OBJECTS_SHOWN else "")
             if changed else "（DDL 对象目录里没看到）")
    lines = ["", "### 变更归因核对（用户把问题归到上线 / 变更上，正文要正面回应）",
             "- 台账里变更类读数涉及的对象=%s；根因对象=%s" % (shown, "、".join(root_objs[:CHANGE_OBJECTS_SHOWN])),
             "- 结论要点=" + (config_attribution.linked_verdict(roots, ledger)      # 参数变更作根因已核实(v1.7.0)
                             or _verdict(changed, root_objs, roots, ledger, lost, _now_on_root(ledger, lost_ids, root_objs)))]
    return lines, {it.id for it in items} | lost_ids, changed


def _same_sample(item: EvidenceItem) -> bool:
    """同一次会话采样的背景读数:等待分布,以及时间模型的此刻采样小结(活跃会话数、等锁数)。"""
    return item.source == WAIT_SOURCE or (item.source == _SAMPLE_SOURCE and item.metric in _SAMPLE_METRICS)


def symptom_lines(ledger: EvidenceLedger, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 用到的编号):没被引用的同次会话采样读数(等待分布、活跃会话小结)列作待解释的现象,
    调用方把编号算作已引用(不进「正文禁提」,免得同一次采样一边要求写、一边禁写)。"""
    mix = [it for it in ledger.items if _same_sample(it) and it.id not in cited and it.summary]
    if not mix:
        return [], set()
    at = max((str(it.ts or "").strip() for it in mix), default="")
    # 写明取数时刻(v1.7.0):问题发作在此之前、已回落时,正文曾把它当成发作期的会话构成去解释根因
    when = ("取数时刻 %s；这是那一刻的会话构成，问题发作在此之前、已经回落的，只能写成此刻的状态，不能当成发作期的读数；"
            % at) if at else ""
    lines = ["", "### 待解释的现象（同次会话采样的读数，%s写进现象描述，说明哪些已由根因解释、哪些还没有；不单独当根因）" % when]
    lines += ["- [%s] %s" % (it.id, it.summary) for it in mix]
    return lines, {it.id for it in mix}


def _coarse_span(item: EvidenceItem) -> bool:
    """快照区间说明(winsnap):实际评估的秒数(value)比所问时段(baseline)宽 timewin.DILUTE_FACTOR 倍以上。"""
    try:
        return float(item.value) > timewin.DILUTE_FACTOR * max(1.0, float(item.baseline))
    except (TypeError, ValueError):
        return False


def grain_lines(ledger: EvidenceLedger, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 用到的编号):按时段评估、实际评估的快照区间比所问时段宽很多时的口径说明。快照区间说明、同一对快照上的
    时段实测(只有整段增量)、分钟级活跃会话列在这里,调用方把编号算作已引用(不进「正文禁提」);已被根因引用的不重复列。"""
    if (ledger.eval_window or {}).get("mode") != "window":
        return [], set()
    if not any(it.source == winsnap.SOURCE and it.metric == winsnap.METRIC and _coarse_span(it) for it in ledger.items):
        return [], set()
    rows = [it for it in ledger.items if it.source in _GRAIN_SOURCES and it.id not in cited and it.summary]
    return ["", GRAIN_HEAD] + ["- [%s] %s" % (it.id, it.summary) for it in rows], {it.id for it in rows}


def _ddl_changed(ledger: EvidenceLedger) -> bool:
    """台账里有 DDL 类变更(DDL 对象、DDL 条数大于 0)或计划证据里有「现在索引目录里没有的索引」。
    只有参数变化、DDL 0 项时,删索引 / 补索引的解读与本次无关(v1.7.0)。"""
    for it in ledger.items:
        if it.kind != "measured":
            continue
        if _LOST_INDEX.search(it.summary or ""):
            return True
        if not _CHANGE_SOURCE.search(it.source or ""):
            continue
        named = [o for o in it.objects if str(o).strip() not in ("", _INSTANCE)]
        if it.source == "triage.changes" and named:
            return True
        if "DDL" in (it.category or "") and named:
            return True
        if "DDL" in (it.metric or "") and isinstance(it.value, (int, float)) and it.value > 0:
            return True
    return False


def change_notes(ledger: EvidenceLedger, roots: Sequence) -> List[str]:
    """变更解读要点(change_hints 的固定两条,去掉列表符号)。题面没归到变更上、台账里没有变更读数、
    根因是统计类或锁(被删索引、重建与之无关)、根因都是已核实的参数变更时不给(v1.7.0 起按条挑):
      · 「DDL 目录只列现存对象」:照旧给;只有参数变化、且变更参数的机理出现在根因实测里时不给(问题在参数上);
      · 「补回被删的索引」:台账里有 DDL 类变更读数(DDL 对象、DDL 条数大于 0、被删的索引)时才给。"""
    if not _CHANGE_EVENT.search(ledger.query_text or "") or (roots and (_stats_root(roots, ledger) or _lock_root(roots, ledger))):
        return []
    if not any(_CHANGE_SOURCE.search(it.source or "") for it in ledger.items) or config_attribution.all_linked(roots, ledger):
        return []
    ddl = _ddl_changed(ledger)
    notes = [change_hints.SCOPE_NOTE] if ddl or not config_attribution.related_verdict(roots, ledger) else []
    notes += [change_hints.REBUILD_NOTE] if ddl else []
    if not notes:
        return []
    return ["", "### 变更解读要点（用户把问题归到上线 / 变更上：与本次根因相关的写进正文，需人工执行的照写）",
            *("- " + note[2:] for note in notes)]


def _lock_root(roots: Sequence, ledger: EvidenceLedger) -> bool:
    by_id = ledger.by_id()
    return any(by_id[e].category == "lock" for rc in roots for e in root_ids(rc) if e in by_id)


# ---- 「正文禁提」的通用口径(v1.6.2):禁提只列真正与本次无关、未采用的对象,不能和正文要写的内容冲突 ----
_SNAPSHOT_REF = re.compile(r"快照\s*\d+|快照(?:窗口|区间)")    # 实际评估 / 基线窗口的快照号与按快照窗口算的读数:属于口径
_READING = re.compile(r"(?<![\d.])\d{3,}\.\d+")            # 带小数的实测读数(整数编号不算,免得撞上语句号)
_CALLS = re.compile(r"调用\s*(\d+)\s*/\s*(\d+)\s*次")
_PER_CALL = re.compile(r"单次\s*([\d.]+)\s*ms\s*/\s*([\d.]+)\s*ms")
WINDOW_SQL_SOURCES = ("triage.sql_delta", "triage.sql_window_current")   # 所问窗口内的语句级实测
FLAT_CALLS = (0.8, 1.25)        # 两段调用次数之比在这个范围内算持平
SLOWER = 1.2                    # 单次耗时涨到基线的这个倍数以上算受影响变慢
_OUTSIDE_TITLE = re.compile(r"库外")
_OUTSIDE_METRICS = frozenset({twed.METRIC_SURGE})            # 读写量持平、单次 IO 变慢:压力来自库外
_NO_DDL = re.compile(r"DDL\s*0\s*项")
OUTSIDE_HEAD = ("### 已排除的库内原因（根因在库外：下面的库内变更读数是排除库内原因的依据，写进正文，"
                "说明近期库内没有结构 / 参数变更）")


def scope_text(text) -> bool:
    """写着快照号的对象或读数是口径(实际评估的是哪一段、基线取哪一段),任何情况下都不进禁提。"""
    return bool(_SNAPSHOT_REF.search(str(text or "")))


def readings(text) -> Set[str]:
    return set(_READING.findall(str(text or "")))


def restates(text, cited_readings: Set[str]) -> bool:
    """与已引用证据共用同一个带小数的读数:是同一件事的另一种写法(如技能实测复述首诊的总耗时),不进禁提。"""
    return bool(cited_readings and readings(text) & cited_readings)


def unadopted_statement(item: EvidenceItem):
    """所问窗口内语句级实测没被采用时,禁提只写「不要把它写成原因」并给理由,语句号、表名本身不禁(正文排名、口径可能要用)。
    不是这类来源时返回 None,调用方照原规则处理。"""
    if item.source not in WINDOW_SQL_SOURCES or not item.objects:
        return None
    why = "本次结论没有采用它"
    calls, per_call = _CALLS.search(item.summary or ""), _PER_CALL.search(item.summary or "")
    if calls and int(calls[2]) > 0 and FLAT_CALLS[0] <= int(calls[1]) / int(calls[2]) <= FLAT_CALLS[1]:
        slower = per_call and float(per_call[2]) > 0 and float(per_call[1]) / float(per_call[2]) >= SLOWER
        why = "它调用量持平、只受影响" if slower else "它调用量持平"
    return "不要把 SQL %s 写成原因（%s）" % (item.objects[0], why)


_SQL_KEY = re.compile(r"(?i)^(?:sql\s*|(?:unique_)?sql_id\s*[=:：]?\s*)?(-?\d+)$")


def sql_key(obj) -> str:
    """对象写法里的语句号(「N」「SQL N」「sql_id=N」都算同一条);不是语句号给空。"""
    m = _SQL_KEY.match(str(obj or "").strip())
    return m[1] if m else ""


def stated_sql_ids(items: Sequence[EvidenceItem], cited: Set[str], free) -> frozenset:
    """禁提里已经写成「不要把 SQL N 写成原因」的语句号:别的来源(如 Top SQL)不再把同一个号单列成裸号,
    否则等于把语句号整个禁掉,和「语句号本身不禁」冲突。free 是调用方「可以列进禁提」的判断。"""
    return frozenset(sql_key(it.objects[0]) for it in items
                     if it.id not in cited and unadopted_statement(it) and free(it.objects[0])) - {""}


def _outside_root(roots: Sequence, ledger: EvidenceLedger) -> bool:
    by_id = ledger.by_id()
    return any(_OUTSIDE_TITLE.search(rc.title or "") or any(e in by_id and by_id[e].metric in _OUTSIDE_METRICS
                                                             for e in root_ids(rc)) for rc in roots)


def outside_db_lines(ledger: EvidenceLedger, roots: Sequence, cited: Set[str]) -> Tuple[List[str], Set[str]]:
    """(素材行, 用到的编号):根因在库外时,库内变更读数(近 N 小时 DDL 0 项、参数变化)是排除库内原因的依据,写进正文;
    调用方把编号算作已引用(不进「正文禁提」)。根因不在库外、或 DDL 不是 0 项时不给。"""
    if not roots or not _outside_root(roots, ledger):
        return [], set()
    rows = [it for it in ledger.items if it.source == "triage.changes" and it.id not in cited and _NO_DDL.search(it.summary or "")]
    if not rows:
        return [], set()
    return ["", OUTSIDE_HEAD] + ["- [%s] %s" % (it.id, it.summary) for it in rows], {it.id for it in rows}
