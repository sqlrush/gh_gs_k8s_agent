"""压缩结论的取材(v1.7.9):收尾时从判断与台账里取出对外那一行要用的几段,存进 state.json 的 digest。

**为什么放在收尾做。** 对外接口只返回一行结论,由归档服务拼(docker/inspectlib/brief)。它手里只有正文和 state.json,
原先只能从标题猜主题、配一句固定的话:标题长一点或带小数点就换成「需复核 CPU」,读数、对象、处置都丢了,应用侧拿到的
等于没说。读数和处置在台账与判断里都有,收尾时一并取好:
  asked  所问的指标当时是多少(告警核实、原文点名的指标、点名对象的索引合计);
  lead   最要紧的问题:对象与读数,由长到短几种写法;more / others:同级的其他问题;
  action 处置,由长到短;db 没有切到所问的业务库;gap 哪些数据没取到;sure 是不是已确证。
只用过了证据门的判断与台账实测,不取正文,也不调模型。拼装与字数见 digest_text。
"""
from __future__ import annotations

import re
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import alert_metrics as am
from . import asked as asked_metrics
from . import digest_findings as findings
from . import metric_units, readings, severity, worsening
from .digest_findings import Say
from .digest_text import bare, shorten, tidy

STATE_KEY = "digest"
MISSING_KEY = "asked_missing"          # state 里:原文点名、两边都没取到的指标
ACTION_CHARS = (64, 46, 34)
TITLE_CHARS = (80, 56, 40, 30)
_CLOCK = re.compile(r"(?:[T\s]|^)(\d{2}:\d{2})")
# 标题里带数字、但不是读数的:编号、带数字的对象名、时刻
_LABEL = re.compile(r"(?<![\d.])\d{6,}(?![\d.])|[A-Za-z_][\w$]*\d[\w$]*|\d{2}-\d{2}(?: \d{2}:\d{2})?|\d{1,2}:\d{2}|\d{1,2} 点多")
_SQL_ID = re.compile(r"语句 (\d+) ")
_CHINESE = re.compile(r"[\u4e00-\u9fff]")
_BYTES = re.compile(r"([0-9][0-9,]{0,24})\s*(?:字节|bytes?\b)", re.I)
_RISKY = re.compile(r"结束|终止|断开|取消|删|重启|切换|清理|回滚|回退|调整|参数|统计信息|限流|扩容|重建|回收")
_UNREACHED = re.compile(r"没有切到「([^」]{1,64})」")
_UNLISTED = re.compile(r"「([^」]{1,64})」不在实例的库清单里")
_FELL_BACK = re.compile(r"按 (\S{1,64}) 登录")
_ONLY = re.compile(r"按 (\S{1,64}) 登录，只看了这个库")
_PENDING = re.compile(r"白名单申请 (\S{1,40})")
_CHECKING = re.compile(r"^(?:核对|检查|查|补查|比对|复核)")
_VAGUE = re.compile(r"^(?:复查|复核|检查|核查|关注)\s*(?:pid|会话|表空间|库|复制槽|活跃会话数|实例)?[^，；]{0,40}$")
_SESSION = re.compile(r"(?<=[A-Za-z0-9_-]) 会话 \d{10,} (?=空闲事务|持锁|的)")      # 前面写了应用名的会话号
# 问题那一段写到了左边的内容,处置里右边这一步就是重复的
_KNOWN = (("持锁", "先查阻塞链起点，"), (r"语句 \d+ 占用内存", "核对占用最高的会话在跑什么语句，"))
_VERBS = re.compile(r"^(?:TPOPS|GaussDB 管理面)\s*|查询|列表")
UNDECIDED, NO_RESULT = "根因尚未确定", "本次没有形成经核实的结论"      # 触发说了异常 / 例行检查
UNDECIDED_ACTION = "按完整报告的待人工确认项补取证据后再判断"


def _options(*texts: str) -> List[str]:
    return list(dict.fromkeys(t for t in texts if t))


# ---------------------------------------------------------------- 所问指标

def _measured(ledger: Any, role: str) -> List[Mapping[str, Any]]:
    return [it.value for it in getattr(ledger, "items", ()) or ()
            if it.kind == "measured" and it.confirmed and isinstance(it.value, Mapping) and it.value.get("role") == role]


def _alert_parts(rows: Sequence[Mapping[str, Any]], metric: Optional[am.AlertMetric]) -> Dict[str, str]:
    """告警核实的读数:now 告警那一侧此刻、db 库内此刻、half 同一现象在库内的那一半、peak 期间峰值(带单位的文字)。"""
    out: Dict[str, str] = {}
    for row in rows:
        probe, value = row.get("probe"), row.get("value")
        if metric is not None and probe and value is not None:
            key = "db" if probe == metric.db_probe else "half" if probe == metric.mismatch_probe else ""
            if key:
                out[key] = asked_metrics.show(value, str(row.get("unit") or ""))
        elif row.get("now") is not None:
            unit = metric_units.unit_of(str(row.get("metric") or ""))
            name = asked_metrics.curve_label(str(row.get("metric") or ""))
            out["now"], out["peak"] = (asked_metrics._join(name, asked_metrics.show(row.get(k), unit)) for k in ("now", "peak"))
    return out


def _alert_texts(state: Mapping[str, Any], ledger: Any, verdict: str) -> List[str]:
    from .alertcheck import FACT_ROLE
    alert = (state.get("trigger") or {}).get("alert") or {}
    if not alert or verdict in ("", "n/a"):
        return []
    metric = am.match(alert)
    clock = _CLOCK.search(str(alert.get("starts_at") or ""))
    name = asked_metrics.label(metric) if metric is not None else tidy(alert.get("name") or alert.get("metric"))[:20]
    head = " ".join(x for x in (clock.group(1) if clock else "", name, "告警") if x)
    head = re.sub(r"(?<=[\u4e00-\u9fff]) 告警$", "告警", head)
    got = _alert_parts(_measured(ledger, FACT_ROLE), metric)
    now = got.get("db") or got.get("now", "")
    limit = tidy(alert.get("threshold"))
    limit = "阈值 " + limit if limit and now and ("%" in limit) == ("%" in now) else ""
    word, bits = "属实", ["现 " + now if now else "", limit]
    if verdict == "recovered":
        low = metric is not None and am.direction_of(alert, metric) == am.LOW
        word, bits = "已恢复", [("最低 " if low else "峰值 ") + got["peak"] if "peak" in got else "", "现 " + now if now else ""]
    elif verdict == "not_reproduced":
        word = "本次未复现"
    elif verdict == "metric_mismatch":
        side = got.get("now") or now
        inner = got.get("half") or (got.get("db", "") if "now" in got else "")
        outer = "主机" if metric is not None and metric.mismatch_probe else "平台"
        word, bits = "指标口径不一致", ["%s %s" % (outer, side) if side else "", "库内仅 " + inner if inner else ""]
    bits = [b for b in bits if b]
    return _options(*("%s（%s）" % (head + word, "，".join(bits[:n])) for n in range(len(bits), 0, -1)), head + word)


def _named_texts(state: Mapping[str, Any], ledger: Any) -> List[str]:
    rows = _measured(ledger, asked_metrics.ROLE)
    said, short = asked_metrics.phrase(rows), asked_metrics.phrase(rows, brief=True)
    raw = state.get(MISSING_KEY)
    missing = "、".join(str(m) for m in raw) if isinstance(raw, (list, tuple)) else ""
    if not said:
        return ["所问的%s没有取到读数" % asked_metrics._join("", missing)] if missing else []
    note = "，%s未取到读数" % missing if missing else ""
    return _options(said + note, short + note, short)


def _unread(state: Mapping[str, Any], target: str) -> Tuple[str, str]:
    """索引合计为什么没取到、接下来谁做什么;原因没有记录时只说补查。"""
    what = "%s 全部索引的合计占用" % target
    rows = [g for g in state.get("call_gaps") or () if isinstance(g, Mapping)]
    names = [str(g.get("name") or "") for g in rows]
    pending = next((m[1] for m in map(_PENDING.search, names) if m), "")
    if pending:
        return "查询申请 %s 待审批" % pending, "先审批这条查询申请，通过后补查全部索引的合计占用"
    if any("本次补查关闭" in n or "本次仅可申请" in n for n in names):
        return "巡检没有补查权限", "由 DBA 查询 %s，再对照阈值判断" % what
    late = any("白名单补查" in n and (g.get("reason") == "timeout" or "超时" in n) for g, n in zip(rows, names))
    return "补查超时" if late else "", "补查 %s，再对照阈值判断" % what


def _index(state: Mapping[str, Any], ledger: Any) -> Tuple[List[str], str, bool]:
    """原文要核对的索引合计占用:(写法, 做法, 是否超过原文给的阈值)。没量到照实说、先补查;没超过不用做什么。"""
    totals = readings.index_totals(state, ledger)
    if not totals:
        return [], "", False
    target, size = totals[0]
    if size is None:
        gap, (why, step) = "%s 索引合计占用没有取到" % target, _unread(state, target)
        said = "%s（%s）" % (gap, why) if why else gap
        return _options(said + "，不能判断是否超过阈值", said, gap + "，不能判断是否超过阈值", gap), step, False
    limit = _BYTES.search(str((state.get("trigger") or {}).get("text") or ""))
    said = "%s 索引合计 %s 字节" % (target, format(int(size), ","))
    if not limit:
        return [said], "", False
    bound = int(limit.group(1).replace(",", ""))
    if size <= bound:
        return ["%s，没有超过 %s 字节的阈值" % (said, format(bound, ",")), said + "，没有超过阈值"], "", False
    return (["%s，超过 %s 字节的阈值" % (said, format(bound, ",")), said + "，超过阈值"],
            "核对 %s 各索引的使用次数和重复项，列入容量复核" % target, True)


def _index_first(out: Dict[str, Any], state: Mapping[str, Any], ledger: Any, decision: Any, settled: bool) -> None:
    """原文问的就是索引占用:做法先答它;确实超了,它就是最要紧的问题,原来那条排到同级里(settled:已有定级的问题)。
    没取到时它同样是结论,与它无关的发现只记条数,不占这一行。"""
    texts, action, over = _index(state, ledger)
    if action:
        out["action"] = _options(action, *out["action"])
    if action and not over:
        asked = [] if out["asked"] == texts else out["asked"]          # 告警、点名指标的回答照留
        out.update(lead=texts, asked=asked, more=[], others=out["others"] + int(settled), sure=True)
    if not over or not settled:
        return
    sizes = {it.id for it in ledger.items if it.metric in ("index_bytes", "indexes_bytes")}
    listed = any(sizes & set(g.evidence_ids) for g in decision.graded if g.level == decision.top)
    out["more"], out["others"] = _options(out["lead"][-1], *out["more"]), out["others"] + (0 if listed else 1)
    out["lead"], out["asked"] = texts, []


def _asked(state: Mapping[str, Any], ledger: Any, verdict: str) -> List[str]:
    alert, named = _alert_texts(state, ledger, verdict), _named_texts(state, ledger)
    if alert and named:
        return _options("；".join((alert[0], named[0])), "；".join((alert[-1], named[min(1, len(named) - 1)])), *alert)
    return alert or named or _index(state, ledger)[0]


def _slots(state: Mapping[str, Any], ledger: Any) -> str:
    """原文问了复制槽:报点名的那个,没点名的报保留日志最多的。没问、没量到为空。"""
    text = str((state.get("trigger") or {}).get("text") or "")
    rows, total = readings.slots_now(ledger)
    if "复制槽" not in text or not rows:
        return ""
    named = next((r for r in rows if re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(r[0]), text)), None)
    name, active, size = named or rows[0]
    said = "复制槽 %s %s，保留日志 %s" % (name, "活跃" if active else "未活跃", asked_metrics.show(size, "字节"))
    return said + ("（%d 个槽中最多）" % total if named is None and total > 1 else "")


# ---------------------------------------------------------------- 问题与处置

def _top(decision: Any, ledger: Any) -> List[Tuple[int, severity.Graded]]:
    """(在 graded 里的位置, 问题项):最高级别的那几项,正在发生 / 恶化的在前,长期不变的容量配置类在后;
    其余的里面,查到了变更或具体语句、会话的排在只有总数的前面。"""
    rows = [(i, g) for i, g in enumerate(decision.graded) if g.level == decision.top and g.level != severity.NONE]
    items = tuple(getattr(ledger, "items", ()) or ())
    return sorted(rows, key=lambda r: (not r[1].basis.startswith("正在恶化") and "正在发生" not in r[1].basis,
                                       r[1].code in findings.BACKGROUND,
                                       not findings.specific(r[1].code, _cited(ledger, r[1].evidence_ids), items)))


def _root_of(judgment: Any, index: int, count: int) -> Any:
    """第 index 个问题项对应的根因;体检问题(issues_found)没有根因。"""
    if getattr(judgment, "status", "") not in ("confirmed", "potential"):
        return None
    roots = tuple(judgment.confirmed_root_causes())
    return roots[index] if len(roots) == count and index < count else None


def _title(root: Any, graded: severity.Graded) -> str:
    """根因标题;没有中文(只有一串编号)或被摘掉时用机制、影响的说法。"""
    for text in (getattr(root, "title", ""), graded.title, getattr(root, "db_mechanism", ""), getattr(root, "impact", "")):
        said = tidy(text)
        if _CHINESE.search(said):
            return said
    return ""


def _cited(ledger: Any, ids: Sequence[str]) -> List[Any]:
    by_id = {it.id: it for it in getattr(ledger, "items", ()) or ()}
    return [by_id[e] for e in ids if e in by_id and by_id[e].kind == "measured" and by_id[e].confirmed]


def _root_say(root: Any, graded: severity.Graded, ledger: Any) -> Tuple[List[str], List[str]]:
    """(根因几种写法, 台账给的做法)。没有读数的写法补上所引实测的对象与读数(标题里写过的语句号不重复)。"""
    cited = _cited(ledger, graded.evidence_ids)
    title = findings.hourly(_title(root, graded), cited)
    says = findings.root_readings(cited)
    facts, actions = [s.fact for s in says], _options(*(s.action for s in says), findings.step_for(title, cited))
    shorts = _options(*(shorten(t, n) for n in TITLE_CHARS for t in (title, bare(title))))
    joined = ["，".join(facts[:n]) for n in range(len(facts), 0, -1)]
    if joined and findings.covers(title, cited):
        return _options(*joined, *(_SESSION.sub(" ", j) for j in joined)), actions
    read = [t for t in shorts if re.search(r"\d", _LABEL.sub("", t))]
    rest = [t for t in shorts if t not in read]
    said = [_SQL_ID.sub(lambda m: "" if m.group(1) in title else m.group(0), f) for f in joined]
    said = _options(*said, *(findings.briefer(f) for f in said))
    return _options(*read, *("%s（%s）" % (t, f) for t in rest for f in said), *rest), actions


def _issue_say(graded: severity.Graded, ledger: Any) -> Say:
    items = tuple(getattr(ledger, "items", ()) or ())
    cited = _cited(ledger, graded.evidence_ids)
    exact = findings.sharper(graded.code, cited)
    if exact.fact:
        return exact
    ordered = [it for it in cited if graded.code and worsening.code_of(it) == graded.code] + cited
    said = next((s for s in (findings.finding(it, items) for it in ordered) if s.fact), Say(""))
    return said if said.fact else Say(shorten(tidy(graded.title), TITLE_CHARS[0]))


def _action_options(texts: Sequence[Tuple[str, str]], spare: Sequence[str], said: str = "") -> List[str]:
    """处置几种写法:判断里的整句,其次台账给的做法(也是整句),最后才是整句截短的。只说「复查某某」的不用。
    said:问题那一段;里面写过的会话号、语句号这里不再重复(一个就占十几个字),已经写明的事
    不再叫人去查(谁持锁、哪条语句占着内存)。"""
    def unsaid(text: str) -> str:
        for number in re.findall(r"\d{10,}", said):
            text = re.sub(r"(?<=会话|语句) ?%s ?" % number, "", text)
        for pattern, step in _KNOWN:
            if re.search(pattern, said):
                text = text.replace(step, "")
        return text

    def marked(said_text: str, text: str, approval: str) -> str:
        """有风险的动作不论哪种写法都带着审批;只是核对的不用。"""
        asks = "审批" in text or approval.startswith("需要")
        risky = asks and "审批" not in said_text and _RISKY.search(said_text) and not _CHECKING.match(said_text)
        return said_text + "（需审批）" if risky else said_text

    whole: List[str] = []
    cut: List[str] = []
    for raw, approval in texts:
        text = unsaid(tidy(raw))
        if not text or _VAGUE.match(text):
            continue
        whole += [marked(t, text, approval) for t in (text, bare(text)) if len(t) <= ACTION_CHARS[0]]
        cut += [marked(c, text, approval) for c in (shorten(text, n, action=True) for n in ACTION_CHARS) if c]
    general = [unsaid(tidy(s)) for s in spare]
    shorter = [marked(c, g, "") for g in general for c in [shorten(g, ACTION_CHARS[1], action=True)] if c]
    return _options(*whole, *general, *cut, *shorter)


_RANK = {"P0": 0, "P1": 1, "P2": 2}


def _root_actions(judgment: Any, root: Any) -> List[Tuple[str, str]]:
    acts = [a for a in getattr(judgment, "actions", ()) or () if a.root_cause_id in ("", getattr(root, "id", ""))]
    return [(a.text, a.approval) for a in sorted(acts, key=lambda a: _RANK.get(a.priority, 3))][:1]


def _problem(judgment: Any, decision: Any, ledger: Any) -> Tuple[List[str], List[str], List[str], int]:
    """(最要紧的问题, 处置, 同级的其他问题, 其他问题的条数)。"""
    rows = _top(decision, ledger)
    says: List[Tuple[List[str], List[str]]] = []
    for index, graded in rows:
        root = _root_of(judgment, index, len(decision.graded))
        if root is not None:
            lead, spare = _root_say(root, graded, ledger)
            says.append((lead, _action_options(_root_actions(judgment, root), spare, lead[0] if lead else "")))
            continue
        said = _issue_say(graded, ledger)
        issues = tuple(getattr(judgment, "health_issues", ()) or ())
        text = issues[index].action if index < len(issues) else ""
        whole = tidy(text)
        own = [(text, "")] if whole and len(whole) <= ACTION_CHARS[0] else []
        if "同步备" in graded.title and not said.action:
            said = Say(said.fact, findings.SYNC_ACTION)
        cited, items = _cited(ledger, graded.evidence_ids), tuple(getattr(ledger, "items", ()) or ())
        changed, step = findings.param_change(graded.code, cited, items) if said.fact else ([], "")
        facts = ["%s，%s" % (text, said.fact) for text in changed] or ([said.fact] if said.fact else [])
        says.append((facts, _action_options(own, _options(step, said.action))))
    if not says:
        return [], [], [], 0
    first = next((i for i, (lead, _a) in enumerate(says) if lead), 0)
    others = [lead[-1] for i, (lead, _a) in enumerate(says) if i != first and lead]
    return says[first][0], says[first][1], _options(*others), len(says) - 1


def _undecided(judgment: Any, ledger: Any, state: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """还不能确定根因:写已经查实的读数,做法是补哪项证据。"""
    items = [it for it in getattr(ledger, "items", ()) or () if it.kind == "measured" and it.confirmed]
    says = findings.root_readings(items) or [
        s for s in (findings.finding(it, items) for it in items
                    if worsening.code_of(it) in findings.CODES and worsening.code_of(it) not in findings.BACKGROUND) if s.fact]
    info = getattr(judgment, "inconclusive", None)
    need = shorten(tidy(getattr(info, "missing_evidence", "")), 40)
    trigger = state.get("trigger") or {}
    said = UNDECIDED if (trigger.get("alert") or trigger.get("text")) and not readings.index_totals(state, ledger) else NO_RESULT
    lead = said + ("，" + asked_metrics._join("已查实", says[0].fact) if says else "")
    return [lead], _options(asked_metrics._join("补取", need) + "后再判断" if need else "",
                            tidy(says[0].action) if says else "", UNDECIDED_ACTION)


def _unfinished(ledger: Any, state: Mapping[str, Any], asked: Sequence[str]) -> Tuple[List[str], List[str]]:
    """超时、没有形成结论:有查实的读数就写读数;只有所问指标的读数时说明还没有结论;都没有就留空。"""
    lead, action = _undecided(None, ledger, state)
    if "已查实" in lead[0]:
        return lead, action
    return ([NO_RESULT], [UNDECIDED_ACTION]) if asked else ([], [])


# ---------------------------------------------------------------- 没取到的

def _gaps(state: Mapping[str, Any], ledger: Any) -> List[str]:
    rows = [g for g in state.get("call_gaps") or () if isinstance(g, Mapping)]
    named = [str(g.get("name") or "") for g in rows]
    outside = [g for g, n in zip(rows, named) if n.startswith("api.")]
    whole = [n for n in named if n in ("mgmt", "platform_probe")]
    # 点名指标、点名对象的索引占用没取到,所问那一段已经写了,补查它的白名单记录也不重复算
    index = bool(readings.index_totals(state, ledger))
    inside = [n for n in named if not n.startswith("api.") and n not in whole and n != "asked_metrics"
              and "索引合计" not in n and not (index and re.search("whitelist|白名单", n))]
    parts = []
    if whole:
        parts.append("管控平台数据未取到")
    elif len(outside) == 1:
        name = _VERBS.sub("", tidy(outside[0].get("label"))).strip()
        parts.append("平台%s未取到" % (name if _CHINESE.search(name) else "数据"))
    elif outside:
        parts.append("平台侧 %d 项数据未取到" % len(outside))
    if inside:
        parts.append("库内 %d 项取数没有做成" % len(inside))
    return _options("，".join(parts), *parts[:1])


def _database(state: Mapping[str, Any]) -> List[str]:
    """登录的不是所问的业务库:写明读数取自哪个库。触发本来就没写库名的不提。"""
    note = str(state.get("db_note") or "")
    hit = _UNREACHED.search(note)
    if hit:
        said = "没有切到业务库 %s" % tidy(hit.group(1))
        return [said + "，库内对象未核实", said]
    used = _FELL_BACK.search(note)
    source = "读数取自" + (" " + tidy(used.group(1)) if used else "默认库")
    missing = _UNLISTED.search(note)
    if missing:
        return ["实例上没有 %s 库，%s" % (tidy(missing.group(1)), source)]
    only = _ONLY.search(note)
    if only:
        return ["本次只看了 %s 库" % tidy(only.group(1))]
    return ["原话写了几个库，" + source] if "写了几个库" in note else []


# ---------------------------------------------------------------- 汇总

def build(state: Mapping[str, Any], ledger: Any, judgment: Any, decision: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"asked": _asked(state, ledger, decision.verdict), "lead": [], "more": [], "others": 0,
                           "action": [], "db": _database(state), "gap": _gaps(state, ledger), "sure": True}
    if decision.status == "healthy":                    # 问到的那一项正常,也要让人看出查过了
        slot = _slots(state, ledger)
        out["asked"] = _options("；".join((*out["asked"][:1], slot)), *out["asked"]) if slot else out["asked"]
    if decision.status == "failed":
        out["lead"], out["action"] = _unfinished(ledger, state, out["asked"])
    if decision.status != "issues":
        return out
    observed = judgment is None and any(g.title for g in decision.graded)
    decided = getattr(judgment, "status", "") in ("confirmed", "potential", "issues_found")
    if decided or observed:
        out["lead"], out["action"], out["more"], out["others"] = _problem(judgment, decision, ledger)
        out["sure"] = getattr(judgment, "status", "") != "potential"
    else:
        out["lead"], out["action"] = _undecided(judgment, ledger, state)
    if out["lead"]:
        _index_first(out, state, ledger, decision, decided or observed)
    return out


def safe(state: Mapping[str, Any], ledger: Any, judgment: Any, decision: Any) -> Dict[str, Any]:
    """收尾用:取材出错不影响收尾,对外那一行退回按标题和主题写。"""
    try:
        return build(state, ledger, judgment, decision)
    except Exception as exc:          # noqa: BLE001 —— 一行摘要的取材不能让整次收尾失败;原因写标准错误
        print("warn: 压缩结论取材失败（%s：%s），按标题和主题写" % (type(exc).__name__, str(exc)[:120]), file=sys.stderr)
        return {}
