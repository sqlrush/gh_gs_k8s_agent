"""截止收尾的台账读数与未查项(v1.7.7,evidence/degraded.py 用)。

起因(通用):首诊跑到截止线附近、台账里只有首诊的背景读数时,降级正文只剩「目前取到的读数还指不出明确的方向……
请补充故障时段对应对象的运行记录」,一个读数都没写,下一步也没有入口。现在台账里有已证实的实测时:
  · 逐条写出已取得的读数(时点、对象、数值;技能发现带上它自己的说明,如复制槽的 catalog_xmin 原值);
  · 按问题类型该查、台账里还没有的必查(common/triage/must_check.py)写成「未查项」;
  · 下一步给可直接执行的只读入口(技能名与参数、白名单检索的「要什么」),不写「请补充运行记录」这类通用句。
纯函数;不读台账文件、不连库。
"""
from __future__ import annotations

import re
import shlex
from typing import Any, Callable, Iterable, List, Mapping, Optional, Sequence

from ..skillrecord.base import EXCLUDED_METRIC, HEADLINE_METRIC, NOTE_METRICS
from ..skillrecord.config import SHOWN_CATEGORY
from . import change_lead, must_check, nextrec

MAX_LISTED = 6
PER_OBJECT = 2
LINE_CHARS = 140

READINGS_TITLE = "**已取得的读数**"
# 结论里读数那半段按台账现算(v1.7.8,findings):取到了几条、涉及哪些对象、只差的那一项;原先是三句固定话
# (「单凭这些还对不上所报现象」「读数都不在所问的现象上」「此刻的采样代表不了当时」),哪道题都一样
LISTED = "已取得 %d 条读数，逐条列在下面%s"
LISTED_OBJECTS = "（涉及 %s）"
OFF_TOPIC = "本次取得的 %d 条读数都没有落在%s上"
ASKED_SYMPTOM = "所问的现象"
ASKED_ITEM = "所问的这一项"              # 权限、连接上限、版本这类核对题:不说「现象」
GAP_LIVE = "还缺少能把读数和所报现象落到同一个对象上的实测"
GAP_LIVE_NAMED = "还差 %s 上与所报现象同口径的实测"
GAP_PAST = "还缺少所问时段内的读数（此刻的采样代表不了当时）"
GAP_PAST_WINDOW = "还差 %s 至 %s 这段时间内的读数，此刻的采样代表不了当时"
UNCHECKED = "还差「%s」这一项读数"
UNCHECKED_MANY = "还差「%s」等 %d 项读数"
# 问写入停了、维护或升级之后、没发版却变了时,首诊变更概况涉及的写入路径上的对象照写(change_lead):原先问题没点名
# 这些表,整条按「不在所问的现象上」筛掉了,表名一个都没写
CHANGES_SEEN = "%s，涉及写入路径上的 %s；这些对象各自的创建、修改时刻还没逐个核对"
# 写入停了的问法:写入多半靠触发器,收尾带上触发器的条件处置(与问到触发器时的收尾同一句,catalog_focus.TRIGGER_FIX)
WRITE_PATH_FIX = "写入靠触发器完成时，%s"
_ITEM_KINDS = frozenset({"privilege", "conn_limit"})
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?")
NEXT_CHECKS = "下一步先补查（只读）：%s。"
# 同一缺口本轮已提交白名单申请时不再给补查(v1.7.7:
# 「下一步先补查……search」与「以下数据目前取不到，已按规定提交白名单申请」自相矛盾)
NEXT_PROPOSED = "下一步：%s这项读数现有白名单取不到，已提交白名单申请（见下方申请区块），导入后再问同一问题即可补上。"
_OBJECT_NAME = re.compile(r"[A-Za-z_][\w$]{0,62}\.[A-Za-z_][\w$]{0,62}", re.ASCII)
NEXT_RETAKE = "请在问题再次出现时对%s再取一次同样的读数（%s），并与当时的报错或耗时对照，看两者是否同步变化。"
NEXT_SUGGEST = "下一步可直接执行的只读查证：%s。"
NOW = "本次采样"
UNVERIFIED = "台账里已有的条目都还没有核实，不能当读数用"
FALLBACK_ENTRY = ("gaussdb-health", "此刻的整体体检读数")

_NOT_READINGS = frozenset({HEADLINE_METRIC, EXCLUDED_METRIC, *NOTE_METRICS})
_SOURCES = ("record:", "triage.", "env.")          # 实测来源;知识库、推断、接口说明都不当读数
# 问的不是此刻时还算数的首诊来源:按所问时段取的历史(语句增量、时段快照、历史锁链等)
_WINDOW_SOURCES = ("window", "history", "historical", "sql_delta")
# 本轮执行白名单条目记下的、问题里点名的对象的读数算对题(v1.7.7):条目是按本题缺口
# 检索、挑中执行的,台账又一题一份;白名单补的系统目录事实(权限、序列、外键、持久性……)不在 nextrec 的现象主题里,
# 按主题筛会全丢。没有给 nextrec._SYMPTOM_RE 加主题:那里还决定 record 的补查命令与潜在根因落点,按现象枚举也补不完。
# 行里的对象(模式、表、库……)问题里没点名的照旧按主题筛:别的库的限额、问内存时的冲突计数不写(v1.7.3 起的约定)。
WHITELIST_RUN = "record:gaussdb-whitelist run"
WL_OVERVIEW = "取数概况"          # 白名单执行的取数概况一条(行数、执行库)不是对象读数,仍按主题筛(skillrecord.whitelist.OVERVIEW)
_ROW_PAIR = re.compile(r"([a-z_]+)=([^，,；;=]+)")
_NAME_KEY = re.compile(r"(?:name|schema|table)$")
_IDENT = re.compile(r"[A-Za-z_][\w$]{0,62}(?:\.[A-Za-z_][\w$]{0,62})?", re.ASCII)
_SCOPE = re.compile(r"^((?:此刻|时段|统计重置那一刻)[^，]{0,60}?)，")
# 首诊 / 环境摘要里会带库里取来的原文(语句、应用名):只写不含语句、不含指令样的英文的那些
_SQL_WORDS = re.compile(r"(?<![A-Za-z_])(?:select|update|insert|delete|merge|with|call|where|set|from|values|"
                        r"drop|alter|truncate|grant|revoke|commit|rollback|begin|kill|cancel)(?![A-Za-z_])", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_\-]*")
_PLAIN_WORDS = frozenset({"acquire", "lwlock", "wait", "wal", "sync", "flush", "data", "lock", "io", "event",
                          "buffer", "latch", "tuple", "relation", "ms", "xid", "xmin"})


def _weak(item: Any) -> bool:
    value = getattr(item, "value", None)
    if isinstance(value, bool):
        return False
    try:
        return float(str(value).strip()) == 0
    except ValueError:
        return False


def usable(items: Iterable[Any]) -> List[Any]:
    """能当读数写的条目:实测来源、已证实、取值不为 0、不是概况 / 说明类。"""
    return [it for it in items or () if getattr(it, "kind", "") == "measured" and getattr(it, "confirmed", False)
            and str(getattr(it, "source", "") or "").startswith(_SOURCES) and not _weak(it)
            and str(getattr(it, "metric", "") or "") not in _NOT_READINGS]


def relevant(items: Iterable[Any], query: str, live: bool, whitelist_rows: bool = False) -> List[Any]:
    """对题的读数:维度与指标对得上所问现象(nextrec.on_topic);whitelist_rows 时本轮白名单条目里问题点名的对象的
    读数、本轮点名查的参数现值也算(_whitelist_reading、_shown_setting,只给逐条列读数用,下一步的复测建议照旧);
    问的不是此刻时只留所问时段的读数(点名查的参数现值不受这一条限制:参数此刻的取值就是要的读数)。"""
    out = []
    for it in usable(items):
        summary = str(getattr(it, "summary", "") or "")
        if whitelist_rows and _shown_setting(it):
            out.append(it)
            continue
        if not live and not (summary.startswith("时段") or any(k in str(it.source) for k in _WINDOW_SOURCES)):
            continue
        skill = nextrec.record_source(it)[len("record:"):] if str(it.source).startswith("record:") else ""
        if (whitelist_rows and _whitelist_reading(it, query)) or nextrec.on_topic(
                query, skill, "%s %s" % (getattr(it, "category", ""), getattr(it, "metric", ""))):
            out.append(it)
    return out


def _shown_setting(item: Any) -> bool:
    """本轮点名查的参数现值(gaussdb-config --show 记下的):模型为这道题特意取的,收尾照列(v1.7.8)。"""
    return str(getattr(item, "category", "") or "") == SHOWN_CATEGORY


def _whitelist_reading(item: Any, query: str) -> bool:
    """本轮白名单条目的对象读数,且行里的对象(具名对象,或首个对象里模式 / 表 / 库这类名字列的取值)问题里点名了。"""
    if str(item.source) != WHITELIST_RUN or str(getattr(item, "metric", "")) == WL_OVERVIEW:
        return False
    objects = [str(o) for o in getattr(item, "objects", ()) or ()]
    names = [o for o in objects if "=" not in o]
    names += [v.strip() for k, v in _ROW_PAIR.findall(objects[0] if objects else "") if _NAME_KEY.search(k)]
    return any(_IDENT.fullmatch(n) and re.search(r"(?<![\w$])" + re.escape(n) + r"(?![\w$])", query or "", re.ASCII)
               for n in names)


def shorten(text: str, limit: int = LINE_CHARS) -> str:
    """超长的截到限长内最后一个「；」或「，」(不在括号里),不留半截数字和省略号。"""
    text = " ".join(str(text or "").split()).rstrip("…").rstrip()
    if len(text) <= limit:
        return text
    depth, cut = 0, 0
    for i, ch in enumerate(text[:limit]):
        depth += 1 if ch in "（(" else (-1 if ch in "）)" else 0)
        if ch in "；，" and depth == 0:
            cut = i
    return text[:cut] if cut else ""


def safe_text(text: str) -> bool:
    """能原样写给用户的摘要:没有语句、没有截断、英文只有标识符样的词(带下划线、数字、连字符,或常见的等待名)。"""
    if not text or "…" in text or "$" in text or ";" in text or _SQL_WORDS.search(text):
        return False
    return all("_" in w or "-" in w or any(c.isdigit() for c in w) or w.isupper() or w.lower() in _PLAIN_WORDS
               for w in _WORD.findall(text))


def _summary_line(item: Any) -> str:
    summary = " ".join(str(getattr(item, "summary", "") or "").split())
    ts = str(getattr(item, "ts", "") or "").strip()
    line = shorten(("%s，" % ts if ts and ts not in summary else "") + summary)
    return line if safe_text(line) and re.search(r"\d", line) else ""


def reading_line(item: Any, fmt: Callable[[Any], str]) -> str:
    """一条读数:技能实测按 fmt(degraded.reading_text,由字段拼「时刻，维度里 对象的指标为 值」,不照抄摘要);
    首诊与环境的条目照摘要原句(截短,过 safe_text)。"""
    if str(getattr(item, "source", "")).startswith("record:"):
        line = fmt(item, "", True) if _shown_setting(item) else fmt(item)     # 参数现值多是文字(on、origin)
        scope = _SCOPE.match(str(getattr(item, "summary", "") or ""))
        if line and not str(getattr(item, "ts", "") or "").strip() and scope:
            line = scope.group(1) + "，" + line
        return line
    return _summary_line(item)


def listed(items: Iterable[Any], query: str, live: bool, fmt: Callable[[Any], str],
           limit: int = MAX_LISTED) -> List[str]:
    """要逐条写出的读数:技能实测在前、首诊与环境的背景读数在后;同一行字不重复,同一对象最多 PER_OBJECT 条。"""
    rows = relevant(items, query, live, whitelist_rows=True)
    ordered = ([it for it in rows if str(it.source).startswith("record:")] +
               [it for it in rows if not str(it.source).startswith("record:")])
    out, per = [], {}
    for it in ordered:
        line = reading_line(it, fmt)
        key = str((getattr(it, "objects", ()) or ("",))[0])
        if not line or line in out or (key and per.get(key, 0) >= PER_OBJECT):
            continue
        per[key] = per.get(key, 0) + 1
        out.append(line)
        if len(out) >= limit:
            break
    return out


def readings_block(lines: Sequence[str]) -> List[str]:
    """「已取得的读数」一节(小标题 + 逐条);没有可写的读数时为空。"""
    return ["", READINGS_TITLE, "", *("- " + line for line in lines)] if lines else []


def _code(text: str) -> str:
    return "`%s`" % text


def unchecked_sentence(query: str, items: Iterable[Any]) -> str:
    """只差的那一项:按问题类型该查、台账里还没有的必查(不止一项时写第一项和项数);都查过了为空。"""
    gaps = must_check.unchecked(query, items)
    if not gaps:
        return ""
    return UNCHECKED % gaps[0].label if len(gaps) == 1 else UNCHECKED_MANY % (gaps[0].label, len(gaps))


def findings(items: Sequence[Any], query: str, listed_lines: Sequence[str], *, live: bool, gaps: str = "",
             window: Optional[Mapping[str, Any]] = None, label: Callable[[Any], str] = str) -> str:
    """结论里读数那半段(以句号结尾,v1.7.8):逐条列了读数时写条数和涉及的对象,一条都对不上时写取到几条、没落在
    什么上;问写入停了 / 维护或升级之后 / 没发版却变了时接上近期变更涉及的写入路径上的对象(changes_sentence);
    最后写只差的那一项:gaps(未查的必查)优先,其次是问题点名对象上的同口径实测、所问时段的读数。"""
    if listed_lines:
        objects = _objects(relevant(items, query, live, whitelist_rows=True), label)
        head = LISTED % (len(listed_lines), LISTED_OBJECTS % "、".join(objects) if objects else "")
    else:
        head = OFF_TOPIC % (len(usable(items)), ASKED_ITEM if _asks_item(query) else ASKED_SYMPTOM)
    changes = changes_sentence(items, query)
    return head + ("；" + changes if changes else "") + ("；" if changes else "，") + (gaps or _gap(query, live, window)) + "。"


def _asks_item(query: str) -> bool:
    """权限、连接上限、版本这类核对题(不是故障现象)。"""
    from .candidates import fact_question
    return fact_question(query or "") or any(c.kind in _ITEM_KINDS for c in must_check.question_checks(query))


def _gap(query: str, live: bool, window: Optional[Mapping[str, Any]]) -> str:
    if live:
        name = must_check.qualified_name(query)
        return GAP_LIVE_NAMED % name if name else GAP_LIVE
    begin, end = (str((window or {}).get(k) or "") for k in ("begin", "end"))
    return GAP_PAST_WINDOW % (begin, end) if _TIMESTAMP.match(begin) and _TIMESTAMP.match(end) else GAP_PAST


def changes_sentence(items: Iterable[Any], query: str) -> str:
    """问写入停了 / 维护或升级之后 / 没发版却变了时,首诊变更概况的条数与写入路径上的对象;别的问法、没有对象时为空。"""
    item = change_lead.changes_item(items) if change_lead.asks(query) else None
    names = change_lead.write_path(item) if item is not None else ()
    if not names:
        return ""
    counts = str(getattr(item, "summary", "") or "").replace("：", "有 ", 1).replace(" ｜ ", "、").replace("未取数", "没有取数")
    return CHANGES_SEEN % (counts, change_lead.object_text(names))


def write_path_fix(query: str, items: Iterable[Any]) -> str:
    """写入停了的问法、首诊变更概况里有写入路径上的对象时,触发器的条件处置;其余为空。"""
    from ..evidence import catalog_focus
    item = change_lead.changes_item(items) if change_lead.write_stop(query) else None
    return WRITE_PATH_FIX % catalog_focus.TRIGGER_FIX if item is not None and change_lead.write_path(item) else ""


def _skills_used(rows: Iterable[Any]) -> List[str]:
    found = [nextrec.record_source(it)[len("record:"):] for it in rows if nextrec.record_source(it).startswith("record:")]
    return list(dict.fromkeys(found))


def _objects(rows: Iterable[Any], label: Callable[[Any], str]) -> List[str]:
    found = [label(it.objects[0]) for it in rows if str(it.source).startswith("record:") and it.objects]
    return [o for o in dict.fromkeys(found) if o][:2]


_NEED_WORD = re.compile(r"[a-z][a-z0-9]*_[a-z0-9_]+|(?:pg|gs)_[a-z_]+|tg[a-z]+|ind[a-z]+|rel[a-z]+", re.ASCII)


def _proposed(check: Any, proposed: Sequence[str], only: bool) -> bool:
    """这个检索缺口本轮已经提交了白名单申请:缺口点名的对象或检索词里的列名、系统表名出现在申请的用途、缺口或 SQL 里;
    都认不出时,本轮只有这一项检索缺口(only)就算(申请正是因为这次检索没有可执行条目才提交的)。"""
    if not proposed or not check.need:
        return False
    words = _OBJECT_NAME.findall(check.label) + _NEED_WORD.findall(check.need)
    hit = any(re.search(r"(?<![\w$.])" + re.escape(w) + r"(?![\w$])", text, re.ASCII) for w in words for text in proposed)
    return hit or (only and not _OBJECT_NAME.findall(check.label))


def next_step(query: str, items: Iterable[Any], *, live: bool, label: Callable[[Any], str],
              available: Sequence[str] = (), window: Optional[Mapping[str, Any]] = None,
              proposed: Sequence[str] = ()) -> str:
    """下一步:先补未查项;都查过了按已用的技能复测同一对象;台账里只有首诊读数时按现象给 record 能用的技能。
    label:对象的中文说法(degraded.object_label),截短或认不出的对象不写。
    window:台账的评估时段(eval_window);问的是一段时间时按所问时段给命令(带 --from / --to,与首诊回包同一套)。"""
    items = tuple(items or ())
    gaps = must_check.unchecked(query, items)
    lookups = [c for c in gaps if c.need]
    covered = [c for c in lookups if _proposed(c, proposed, len(lookups) == 1)]
    gaps = [c for c in gaps if c not in covered]
    if gaps:
        return NEXT_CHECKS % "；".join("%s——%s" % (c.label, _code(must_check.entry(c))) for c in gaps)
    if covered:
        names = "、".join(c.label for c in covered)
        return NEXT_PROPOSED % (names if names.endswith("）") else names + " ")
    rows = relevant(items, query, live)
    skills, objects = _skills_used(rows), _objects(rows, label)
    if skills and objects:
        return NEXT_RETAKE % (" " + "、".join(objects) + " ", "、".join(_code(s) for s in skills[:2]))
    picked = ([(shlex.join(s.skill_argv), s.why) for s in nextrec.suggestions(query, window or {}, available)]
              or [FALLBACK_ENTRY])
    return NEXT_SUGGEST % "；".join("%s（%s）" % (_code(argv), why) for argv, why in picked)


