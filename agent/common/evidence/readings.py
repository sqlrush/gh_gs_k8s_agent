"""写作素材里的读数口径(v1.7.2 rc7):把读数该怎么引用写在素材里,而不是只靠写作要求。

rc5 回答里几类有据性错误,根子在素材没把口径摆在读数旁边:
  · 累计计数(自统计重置以来)被写成「几小时内」:起算时刻在台账别处(变更概况的统计重置时刻),还被列进了禁提;
  · 同一项检查在两个时刻各取一次,两次读数被拼成一句,或时刻标错;
  · 白名单结果只记了前几行,写作者把这几行相加当合计;
  · 技能检查的读数被写成「白名单条目 #N 显示」,而本轮并没有执行过那个条目;
  · 同一行的几项分项计数散在几条证据里,悬殊的对比没被当成区分假设的依据。

本模块从台账算出这些口径,由 renderer 写进素材:累计计数的注记跟在那条读数后面(counter_note),
其余集中成「读数口径」一节(section_lines)。只读台账条目,不改台账,纯函数。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import cumulative
from . import per_run

WL_SOURCE = "gaussdb-whitelist run"          # skillrecord/whitelist.py 的来源(record 会加 record: 前缀)
WL_OVERVIEW = "取数概况"                      # 同上,每次 run 的概况条目
RESET_METRIC = "统计重置时刻"                  # skillrecord/changes.py 记的统计重置时刻
SECTION_TITLE = "### 读数与出处的口径（引用时照这里写）"
MAX_GROUPS = 4                                # 每类口径最多列几组,免得素材变长
_SINCE_RESET = "自统计重置以来"
_TS = r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?"
_ROW_TEXT = re.compile(r"（整行：(.*?)）(?:$|（)")
_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")


def is_wl(item: Any) -> bool:
    return str(getattr(item, "source", "")).endswith(WL_SOURCE)


def is_cumulative(item: Any) -> bool:
    """累计计数:白名单直接读累计统计视图的原始行里的计数列,或技能摘要自己注明了「自统计重置以来」的读数。
    技能算出的时段增量、现场采样(topsql / slowsql 的 calls、db_time 这类)不是:列名一样,口径不同,按来源区分。"""
    if _SINCE_RESET in str(getattr(item, "summary", "") or ""):
        return True
    return cumulative.is_counter(str(getattr(item, "metric", "") or "")) and _raw_view_row(item)


# 白名单取数按时段口径记(带 begin_time / end_time 参数,摘要以「时段」开头),或条目名、列名像时段增量 / 快照差值的,不是累计原始行。
# 条目名里的时段词(「近一小时」「最近」「每分钟」这类)也算:这种条目取的是一段时间内的量,不是自重置以来的累计。
_WINDOW_SCOPE = "时段 "
_PERIOD_ENTRY = re.compile(r"增量|差值|时段|区间|期间|最近|近\S{0,3}?(?:秒|分钟|小时|天|日|周|月)|分钟|小时|今天|今日|当天|昨天"
                           r"|本周|每秒|速率|delta|diff|recent|per_?(?:sec|second|min|minute|hour)", re.I)
_PERIOD_COLUMN = re.compile(r"^(?:snap_?id|snapshot_id|snap_time|interval|(?:begin|start|end)_(?:time|ts)|delta_\w+|\w+_(?:delta|diff))$",
                            re.I)


def _raw_view_row(item: Any) -> bool:
    """白名单 run 此刻读出的一行(不带时段参数),条目名和整行的列名都不像时段增量或快照差值。"""
    if not is_wl(item) or str(getattr(item, "summary", "") or "").startswith(_WINDOW_SCOPE):
        return False
    if _PERIOD_ENTRY.search(str(getattr(item, "category", "") or "")):
        return False
    return not any(_PERIOD_COLUMN.match(name) for name, _ in _row_pairs(item))


def _short_ts(text: str) -> str:
    m = re.search(_TS, str(text or ""))
    return m.group(0).replace("T", " ") if m else ""


def stats_reset(items: Iterable[Any]) -> Tuple[str, Tuple[str, ...]]:
    """(实例上最近一次库级统计重置的时刻, 记着它的条目编号);没有为 ("", ())。
    取自变更概况的统计重置时刻,那是各库 stats_reset 里最晚的一个:某个库自己的起算时刻只会不晚于它,
    所以只能当库级计数起算的上界用(见 counter_note)。白名单行里的 stats_reset 只属于那一行,用 row_reset 取。"""
    rows = list(items)
    found = [(_short_ts(it.value), it.id) for it in rows if getattr(it, "metric", "") == RESET_METRIC and _short_ts(it.value)]
    if not found:
        return "", ()
    latest = max(ts for ts, _ in found)                 # 重置过几次以最近一次为准
    return latest, tuple(eid for ts, eid in found if ts == latest)


def row_reset(item: Any) -> str:
    """这条读数自己那一行的 stats_reset(同一个库 / 同一个后台写视图的起算时刻);没有为空串。
    只在这列计数按某个视图的 stats_reset 起算(cumulative.reset_scope),且整行的累计计数都属于同一类视图时才认:
    行里混着别的视图的计数时,分不清这个 stats_reset 是谁的。"""
    scope = cumulative.reset_scope(str(getattr(item, "metric", "") or ""))
    pairs = _row_pairs(item)
    if not scope or any(cumulative.is_counter(name) and cumulative.reset_scope(name) != scope for name, _ in pairs):
        return ""
    return next((_short_ts(value) for name, value in pairs if name.lower() == "stats_reset" and _short_ts(value)), "")


def _instance_days(item: Any, reset: str) -> Optional[float]:
    """库级计数、行里没有自己的 stats_reset、实例上的重置时刻在这次读数至少一天以前:返回至少的天数;否则 None。"""
    if not reset or row_reset(item) or cumulative.reset_scope(str(getattr(item, "metric", "") or "")) != cumulative.SCOPE_DATABASE:
        return None
    hours = _hours(reset, getattr(item, "ts", ""))
    return hours / 24 if hours is not None and hours >= 24 else None


def uses_instance_reset(item: Any, reset: str) -> bool:
    """这条读数的注记用到了实例上的统计重置时刻:素材要带上记着它的那条记录,不能列进禁提。"""
    return is_cumulative(item) and _instance_days(item, reset) is not None


def _parse(ts: str) -> Optional[datetime]:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(ts[:19] if fmt.endswith("%S") else ts[:16], fmt)
        except ValueError:
            continue
    return None


def _hours(reset: str, at: str) -> Optional[float]:
    begin, end = _parse(reset), _parse(_short_ts(at))
    if not begin or not end or end < begin:
        return None
    return (end - begin).total_seconds() / 3600


def counter_note(item: Any, reset: str) -> str:
    """跟在累计计数后面的注记;不是累计计数时为空串。reset 是实例上最近一次库级统计重置(stats_reset 的结果)。

    起算时刻只写这列计数自己那个视图的(cumulative.reset_scope):
      · 行里有自己的 stats_reset:照它写起算时刻和跨度;
      · 库级计数只有实例上的重置时刻:那是各库里最晚的一次,这个库只会更早起算,只能写「不晚于」和「至少」的跨度,
        而且只在至少一天时写(跨度短时说不清,按没取到起算时刻注);
      · 语句统计、表和索引统计这类:起算与库级 stats_reset 无关,不拉重置时刻,注明起算时刻不明。
    摘要已注明「自统计重置以来」、又没有能用的起算时刻的,不重复注记。
    注记只写事实,原样抄进正文也通顺;「要写明起算时刻」的要求在写作要求里。
    """
    if not is_cumulative(item):
        return ""
    own = row_reset(item)
    if own:
        hours = _hours(own, getattr(item, "ts", ""))
        if hours is None:
            return "（自 %s 统计重置以来的累计值）" % own
        if hours < 24:              # 重置得近:跨度本身就是时段,不说「不是近几小时」
            return "（自 %s 统计重置以来的累计值，约 %.1f 小时）" % (own, hours)
        return "（自 %s 统计重置以来的累计值，约 %.1f 天，不是近几小时内的次数）" % (own, hours / 24)
    days = _instance_days(item, reset)
    if days is not None:
        return "（累计值，起算不晚于 %s（实例上最近一次统计重置），至少约 %.1f 天，不是近几小时内的次数）" % (reset, days)
    if _SINCE_RESET in str(getattr(item, "summary", "") or ""):
        return ""
    if cumulative.reset_scope(str(getattr(item, "metric", "") or "")):
        return "（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）"
    return "（累计值，起算时刻不明，不是近几小时内的次数）"


def _value_text(value: Any) -> str:
    text = str(value)
    return text if len(text) <= 24 else ""


def _round_limit(value: Any) -> bool:
    """像上限的整数:不小于 16,且是 50 的倍数或 2 的幂(连接数、线程数、队列长度这类上限的常见取值)。"""
    if isinstance(value, bool) or not _NUM.match(str(value).strip()) or "." in str(value):
        return False
    n = int(str(value).strip())
    return n >= 16 and (n % 50 == 0 or n & (n - 1) == 0)


_ENTRY = re.compile(r"^(白名单条目 #\S+)")


def entry_label(category: Any) -> str:
    """「白名单条目 #编号 名称」→「白名单条目 #编号」;不是这种写法的原样返回。"""
    text = str(category or "")
    m = _ENTRY.match(text)
    return m.group(1) if m else text


def _label(item: Any) -> str:
    objects = "、".join(getattr(item, "objects", ()) or ()) or "实例"
    head = entry_label(getattr(item, "category", ""))
    return "%s %s 的 %s" % (head, objects, item.metric) if head else "%s 的 %s" % (objects, item.metric)


def _increment(rows: Sequence[Any]) -> str:
    """累计计数在先后两个时刻的读数:还在增加、没有新增,还是中间重置过。不替写作者算差值(差值不是取到的读数)。"""
    first, last = str(rows[0].value).strip(), str(rows[-1].value).strip()
    if not (_NUM.match(first) and _NUM.match(last)):
        return ""
    delta = float(last) - float(first)
    if delta == 0:
        return "；前后读数相同，%s 到 %s 之间没有新增" % (rows[0].ts, rows[-1].ts)
    if delta < 0:
        return "；后一次比前一次小，中间多半重置过统计，不能拿来比"
    return "；%s 到 %s 之间还在增加，引用时把前后两次读数都写出来" % (rows[0].ts, rows[-1].ts)


# (v1.7.3 rc9)单次类指标在两个不重叠时段各取一次:给并列对比句,倍数由代码算(per_run);曾按「各写各的时刻」拆开写,前后对比读不出来
PER_RUN_LINE = "- %s：前一时段 %s（%s） → 后一时段 %s（%s），约 %s 倍；分别止于 %s、%s。"


def _per_run_line(rows: Sequence[Any]) -> str:
    """同一语句的单次类指标在两个不重叠时段各一条:并列对比句;不是这种情形(含累计计数)时为空串。"""
    found = None if is_cumulative(rows[0]) else per_run.pair(rows)
    if not found:
        return ""
    early, late = found
    return PER_RUN_LINE % (_label(early), per_run.shown(early), early.id, per_run.shown(late), late.id,
                           per_run.ratio(early, late), early.ts, late.ts)


def moment_lines(items: Sequence[Any]) -> List[str]:
    """同一读数(同一检查、同一对象、同一指标)在不同时刻各取过一次:逐个列出时刻;几次都停在同一个像上限的整数时点出来。
    单次类指标在两个不重叠时段各取一次的,改给前后并列对比(_per_run_line)。"""
    groups: Dict[Tuple[str, str, Tuple[str, ...]], List[Any]] = {}
    for it in items:
        if getattr(it, "ts", "") and getattr(it, "metric", "") not in ("", WL_OVERVIEW):
            groups.setdefault((it.category, it.metric, tuple(it.objects)), []).append(it)
    out: List[str] = []
    for rows in groups.values():
        stamps = dict.fromkeys(it.ts for it in rows)
        if len(stamps) < 2:
            continue
        rows = sorted(rows, key=lambda it: it.ts)
        compared = _per_run_line(rows)
        if compared:
            out.append(compared)
            if len(out) >= MAX_GROUPS:
                break
            continue
        shown = [_value_text(it.value) for it in rows]
        if all(shown):
            parts = "；".join("%s 为 %s（%s）" % (it.ts, v, it.id) for it, v in zip(rows, shown))
        else:
            parts = "、".join("%s（%s）" % (it.ts, it.id) for it in rows) + " 各取一次"
        line = "- %s：%s。各写各的时刻，不拼成一句，也不写成时段" % (_label(rows[0]), parts)
        values = {str(it.value) for it in rows}
        if is_cumulative(rows[0]):
            line += _increment(rows)
        elif len(values) == 1 and _round_limit(rows[0].value):
            line += ("；几次都停在 %s 不动，像是触到了某个上限：有对应上限读数的对照着写，"
                     "没有的写成「%s触到了上限」，并说明还差哪项上限读数" % (rows[0].value, "很可能" if len(stamps) >= 3 else "可能"))
        out.append(line + "。")
        if len(out) >= MAX_GROUPS:
            break
    return out


def _run_key(item: Any) -> Tuple[str, str]:
    return str(item.category), str(item.ts)


def partial_rows_lines(cited: Sequence[Any], items: Sequence[Any]) -> List[str]:
    """白名单结果只记了前几行:所引的行少于结果总行数时,提醒不要把列出的几行相加当合计。"""
    totals = {_run_key(it): it.value for it in items if is_wl(it) and it.metric == WL_OVERVIEW}
    shown: Dict[Tuple[str, str], set] = {}
    for it in cited:
        if is_wl(it) and it.metric != WL_OVERVIEW:
            shown.setdefault(_run_key(it), set()).add(tuple(it.objects))
    out: List[str] = []
    for key, objects in shown.items():
        total = totals.get(key)
        if not _NUM.match(str(total).strip()) or int(float(str(total))) <= len(objects):
            continue
        out.append("- %s（%s）：结果共 %s 行，素材只列出其中 %d 行；不要把列出的几行相加当合计，"
                   "要总数就用结果里的合计或其他检查给出的总数。" % (entry_label(key[0]), key[1], total, len(objects)))
        if len(out) >= MAX_GROUPS:
            break
    return out


def executed_entries(items: Iterable[Any]) -> List[str]:
    """本轮实际执行过的白名单条目(概况条目的类目,即「白名单条目 #编号 名称」),按先后去重。"""
    return list(dict.fromkeys(str(it.category) for it in items if is_wl(it) and it.metric == WL_OVERVIEW and it.category))


UNLISTED_SOURCE = "- 本轮执行过 %s，但所引读数都不出自白名单条目：正文不要把任何读数写成出自某个白名单条目。"
_ENTRY_NO = re.compile(r"#(\d+)")


def listed_entries(done: Sequence[str], listed: Iterable[Any], facts: Iterable[str] = ()) -> List[str]:
    """执行过的条目里,素材列出了它的读数(listed 里有同一类目的白名单读数),或判断的 facts 点到了它编号的那几个。"""
    shown = {str(it.category) for it in listed if is_wl(it)}
    said = " ".join(str(fact) for fact in facts)
    numbered = [(entry, _ENTRY_NO.search(entry)) for entry in done]
    return [entry for entry, number in numbered
            if entry in shown or (number and re.search(r"#%s(?!\d)" % number.group(1), said))]


def source_line(items: Sequence[Any], wl_involved: bool, listed: Optional[Iterable[Any]] = None,
                facts: Iterable[str] = ()) -> List[str]:
    """数据出处:只有执行过的条目能写成「白名单条目 #N 取到」。没执行过、本轮也没碰白名单时不出这一行。
    listed(v1.7.8):素材里实际列出的读数。给了时只点列出了读数(或 facts 点到编号)的条目;执行过、却一条读数也没进素材的,
    改说所引读数都不出自白名单条目(原先照样写「只有 #N」,写作者把体检等别的检查取到的读数安到了这个条目头上)。"""
    done = executed_entries(items)
    if done and listed is not None:
        shown = listed_entries(done, listed, facts)
        if not shown:
            return [UNLISTED_SOURCE % "；".join(done)]
        done = shown
    if done:
        return ["- 本轮执行过的白名单条目只有：%s。正文写「白名单条目 #编号 取到」只能用这几个编号，"
                "其余读数按出自哪项检查（体检、锁等待、参数核对等）写。" % "；".join(done)]
    if wl_involved:
        return ["- 本轮没有执行过白名单条目：正文不要把任何读数写成出自某个白名单条目。"]
    return []


def _row_pairs(item: Any) -> List[Tuple[str, str]]:
    m = _ROW_TEXT.search(str(getattr(item, "summary", "") or ""))
    if not m:
        return []
    pairs = []
    for part in m.group(1).split("，"):
        name, sep, value = part.partition("=")
        if sep and name.strip() and not value.endswith("…"):
            pairs.append((name.strip(), value.strip()))
    return pairs


DOMINANCE = 10          # 最大一项不少于 10、且不少于其余各项合计的 10 倍,才算「远多于其余」


def family_parts(item: Any) -> List[Tuple[str, float, str]]:
    """这条读数所在行里与它同一族的累计计数 [(列名, 数值, 原文)],按数值从大到小;不是累计计数、或同族不到两项时为空。"""
    family = cumulative.family(str(getattr(item, "metric", "") or ""))
    if not family or not is_cumulative(item):
        return []
    parts = [(name, float(value), value) for name, value in _row_pairs(item)
             if cumulative.family(name) == family and _NUM.match(value)]
    return sorted(parts, key=lambda p: -p[1]) if len(parts) >= 2 else []


def _dominant(parts: Sequence[Tuple[str, float, str]]) -> bool:
    top, rest = parts[0][1], sum(p[1] for p in parts[1:])
    return top >= DOMINANCE and top >= DOMINANCE * rest


# 证据门认分项悬殊作因果闭环的口径(v1.7.2 rc7 收紧),和上面写作提示用的 DOMINANCE 分开。
# 通用机制:同一行里「同一事件按原因拆开」的计数(cumulative.CAUSE_SPLITS 登记的族);族清单是数据,代码不认具体场景。
# temp_(单位混杂)、blks_、xact_、tup_、n_blocks_、buffers_(天然悬殊或互相包含)、checkpoints_(只有两列)不是这一类。
CHAIN_FAMILIES = cumulative.CAUSE_SPLITS
CHAIN_MIN_TOP = 100      # 最大一项的绝对下限
CHAIN_MIN_PARTS = 3      # 同一行同族至少几项分项(含读数为 0 的项)
CHAIN_DOMINANCE = 10     # 最大一项不少于其余各项之和的几倍(前后两次读数的增量同样按这个倍数比)
CHAIN_RESET_SLACK_HOURS = 1     # 统计重置在故障时段开始前多久以内,累计值才约等于时段内的次数
CHAIN_READ_GRACE_MINUTES = 30   # 走重置那条路时,读数最晚可以在故障时段结束后多久取(诊断常在故障刚过去时才开始)


def separates(item: Any) -> bool:
    """证据门用:这条白名单读数是同一行按原因分项的计数里远多于其余各项的那一项(累计值的对比)。
    累计值可能是很久以前攒下的:证据门另要 covers_fault_period(统计区间覆盖故障时期、其余各项少到解释不了现象),
    或 grew_in_window(时段内确实主要是它在增长)和一条时间吻合的其他实测。"""
    if not is_wl(item) or cumulative.family(str(getattr(item, "metric", "") or "")) not in CHAIN_FAMILIES:
        return False
    parts = family_parts(item)
    if len(parts) < CHAIN_MIN_PARTS or parts[0][0] != str(item.metric):
        return False
    top, rest = parts[0][1], sum(p[1] for p in parts[1:])
    return top >= CHAIN_MIN_TOP and top >= CHAIN_DOMINANCE * rest


def _family_values(item: Any) -> Dict[str, float]:
    return {name: value for name, value, _raw in family_parts(item)}


def _same_row_later(item: Any, other: Any) -> bool:
    """同一条目、同一对象、同一列在另一个时刻的读数。"""
    return (other is not item and is_wl(other) and other.category == item.category and other.metric == item.metric
            and tuple(other.objects) == tuple(item.objects) and str(other.ts) != str(item.ts))


def _increments_favour(item: Any, other: Any) -> bool:
    """两次读数之间这一项的增量 ≥1,且不少于同族其余各项增量之和的 CHAIN_DOMINANCE 倍;中间重置过的不算:
    两行各自带的 stats_reset 不同,或有项变小。
    局限:行里没带 stats_reset 时,中间重置过、但重置后又攒得比前一次还多的,从读数上看不出来。"""
    early, late = sorted((item, other), key=lambda it: str(it.ts))
    resets = (row_reset(early), row_reset(late))
    if all(resets) and resets[0] != resets[1]:
        return False
    before, after = _family_values(early), _family_values(late)
    deltas = {name: after[name] - before[name] for name in after if name in before}
    if len(deltas) < CHAIN_MIN_PARTS or any(d < 0 for d in deltas.values()):
        return False
    top = deltas.get(str(item.metric), 0)
    return top >= 1 and top >= CHAIN_DOMINANCE * sum(d for name, d in deltas.items() if name != str(item.metric))


def grew_in_window(item: Any, items: Iterable[Any], in_window: Callable[[str], bool],
                   window_begin: str = "", window_end: str = "") -> bool:
    """主导分项在故障时段内确实在增长(只有一次累计读数时不知道是不是旧账):
    ① 同一行在时段内另有一次读数,两次之间主要是这一项在增加;或
    ② 这一行自己的统计重置(_reset_is_recent)就在故障时段前后,累计值约等于时段内的次数。"""
    rows = list(items)
    if any(_same_row_later(item, other) and in_window(str(item.ts)) and in_window(str(other.ts))
           and _increments_favour(item, other) for other in rows):
        return True
    return _reset_is_recent(item, window_begin, window_end)


def _reset_is_recent(item: Any, window_begin: str, window_end: str) -> bool:
    """重置时刻只认这一行自己的 stats_reset(同一个库):变更概况里的是各库里最晚的一次,别的库重置不说明这个库。
    重置要早于读数,落在「时段开始前 CHAIN_RESET_SLACK_HOURS 小时」到时段结束(没给结束就到读数)之间;
    读数要在时段内取,最晚到时段结束后 CHAIN_READ_GRACE_MINUTES 分钟。拿不到同一行的重置时刻、没给时段开始时不走这条路。"""
    reset, at = _parse(row_reset(item)), _parse(_short_ts(getattr(item, "ts", "")))
    begin, end = _parse(_short_ts(window_begin)), _parse(_short_ts(window_end))
    if not (reset and at and begin) or reset >= at or at < begin:
        return False
    if end and at > end + timedelta(minutes=CHAIN_READ_GRACE_MINUTES):
        return False
    return begin - timedelta(hours=CHAIN_RESET_SLACK_HOURS) <= reset <= (end or at)


# 统计区间覆盖故障时期(v1.7.2 rc7 复盘):按原因拆开的互斥计数,统计区间(这个库自上次统计重置起)覆盖了故障时期时,
# 其余各项在整个区间里的次数就是它们在故障时期里次数的上界 —— 这一点不需要增长证据也成立。其余各项平均每天不到
# CHAIN_REST_PER_DAY 次、用户说的又是反复出现的问题(或其余各项全为 0)时,能确证「主要是最大那一项、其余各项可以排除」;
# 确证不了逐次对应(哪一次现象对应哪一次计数),那一环留在下一步。下面几种不确证:
#   · 其余各项也不少(平均每天一次以上):近期可能正是少数那一类在发生,大头是旧账;
#   · 统计重置晚于故障开始,或没给故障开始、统计区间又不到 CHAIN_COVERAGE_MIN_HOURS 小时:覆盖不住;
#   · 用户说的是单次,而其余各项不为 0:那一次可能就是其余各项里的某一次。
CHAIN_COVERAGE_MIN_HOURS = 24
CHAIN_REST_PER_DAY = 1
RECURRING = re.compile(r"老是|老被|老出|总是|经常|常常|反复|频繁|屡次|多次|一直|不断|时不时|动不动|每天|每晚|每次|天天"
                       r"|这几天|最近几天|近几天|这些天|连续几天|几天来")


def is_reset_record(item: Any) -> bool:
    """变更概况里记统计重置时刻的那条记录(实例上的,说明库级计数的统计区间从哪天起)。"""
    return getattr(item, "metric", "") == RESET_METRIC


def coverage_start(item: Any, items: Iterable[Any]) -> str:
    """统计区间的起点:这一行自己的 stats_reset;没有时用实例上最近一次统计重置 —— 那是各库里最晚的一次,这个库只会更早
    起算,拿它当起点只会把区间算短、把其余各项的日均算高,偏保守。只对按库级 stats_reset 起算的计数有意义;都没有为空串。"""
    own = row_reset(item)
    if own:
        return own
    if cumulative.reset_scope(str(getattr(item, "metric", "") or "")) != cumulative.SCOPE_DATABASE:
        return ""
    return stats_reset(items)[0]


def covers_fault_period(item: Any, items: Iterable[Any], window_begin: str = "", query_text: str = "",
                        overall: bool = False) -> bool:
    """分项悬殊的读数(separates),统计区间覆盖了故障时期,其余各项又少到解释不了用户说的现象。
    overall:问的是总体主因(cumulative_scope,v1.7.7 P3),与「反复出现」的问法同样按其余各项的日均次数判。"""
    if not separates(item):
        return False
    rows = list(items)
    start, at = _parse(coverage_start(item, rows)), _parse(_short_ts(getattr(item, "ts", "")))
    begin = _parse(_short_ts(window_begin))
    if not (start and at) or start >= at or (begin and (start > begin or at < begin)):
        return False
    if not begin and at - start < timedelta(hours=CHAIN_COVERAGE_MIN_HOURS):
        return False
    rest = sum(value for _name, value, _raw in family_parts(item)[1:])
    if rest == 0:
        return True
    days = (at - start).total_seconds() / 86400
    return (overall or bool(RECURRING.search(str(query_text or "")))) and rest / days < CHAIN_REST_PER_DAY


def same_run(a: Any, b: Any) -> bool:
    """两条读数是同一条,或出自同一次白名单取数(同一条目、同一时刻):不能互相印证。"""
    return a.id == b.id or (is_wl(a) and is_wl(b) and _run_key(a) == _run_key(b))


# 分项对比的写法跟着结论状态走(v1.7.2 rc7 复盘):这组对比就是已确证根因的因果闭环时写「确认是」,否则写「主要来源」。
# (v1.7.3 rc8)已确证时给两句能照抄的原话,运行时填列名与原值:模型曾在「确认」和「是」之间插词、把列名和原值拆远
DOMINANT_NOTE = "；%s 远多于其余各项，据此写主要来源，并用这组对比排除其余方向"
CONFIRMED_NOTE = "；%s 远多于其余各项，这组对比是已确证根因的依据：开头照写「确认是 %s」，排除时照写「%s 可以排除」"


def _confirmed_note(parts: Sequence[Tuple[str, float, str]]) -> str:
    """已确证时的照抄句:主导分项的列名;其余各项按「列名=原值」紧挨着、照这组的先后列出(读数为 0 的也列)。"""
    top = parts[0][0]
    return CONFIRMED_NOTE % (top, top, "、".join("%s=%s" % (name, raw) for name, _num, raw in parts[1:]))


def breakdown_lines(cited: Sequence[Any], confirmed_ids: Iterable[str] = ()) -> List[str]:
    """同一行里同一族的几项累计计数(列名前缀相同):并排列出,最大一项远多于其余合计时点出来,供判断主要来源。
    confirmed_ids:已确证根因因果闭环引用的条目编号;这组对比里有它们时按已确证的口吻写。"""
    ids = set(confirmed_ids)
    confirmed = {(it.category, it.ts, tuple(it.objects), cumulative.family(str(it.metric)))
                 for it in cited if it.id in ids and is_wl(it)}
    out: List[str] = []
    seen = set()
    for it in cited:
        if not is_wl(it) or not is_cumulative(it):
            continue
        family = cumulative.family(str(it.metric))
        if not family:
            continue
        key = (it.category, it.ts, tuple(it.objects), family)
        if key in seen:
            continue
        seen.add(key)
        parts = family_parts(it)
        if not parts:
            continue
        listed = "、".join("%s=%s" % (name, raw) for name, _num, raw in parts)
        line = "- %s（%s，%s）同一行的分项（都是累计值）：%s" % (entry_label(it.category), "、".join(it.objects) or "实例", it.ts, listed)
        if _dominant(parts):        # 不写其余各项的合计:那是算出来的数,不是取到的读数
            line += _confirmed_note(parts) if key in confirmed else DOMINANT_NOTE % parts[0][0]
        out.append(line + "。")
        if len(out) >= MAX_GROUPS:
            break
    return out


# 按语句归并的事务中空闲会话(v1.7.2 rc7):同一次取数里有的类近 10 分钟还在新开、有的早已不再新开时,分开下结论。
# 新开个数是同一次取数里按各会话的事务开始时刻数的,不是两次计数之差:只写「还新开 N 个」「没有新开」,不写成在增长。
RECENT_OPEN_METRIC = "近10分钟新开"          # skillrecord/health.py 记的读数列名(体检按语句归并那一节)
MAX_SHAPES = 2                               # 每一边最多点名几类,其余写「等 N 类」
_LATEST_OPEN = re.compile(r"最近一条事务开始于=(?P<at>[^，,）)]+)")
OPENING_SOME = "%s 近 10 分钟还新开 %s 个"
OPENING_NONE = "%s 近 10 分钟没有新开"
OPENING_LATEST = "（最近一条也是 %s开始）"
OPENING_MORE = "等 %d 类"
OPENING_HEAD = "- 按语句归并的事务中空闲会话（%s 那一刻）：%s；%s。"
OPENING_RULE = ("分开下结论：还在新开的那类是眼下还在产生这类会话的来源，没有新开的是遗留的老会话，最老的那几条不一定是主要来源；"
                "新开个数是同一次取数里按事务开始时刻数的，只写「近 10 分钟还新开 N 个」或「没有新开」，不写成在增长。")


def _opening_side(rows: Sequence[Any], some: bool) -> str:
    parts = []
    for it in rows[:MAX_SHAPES]:
        if some:
            parts.append(OPENING_SOME % (it.objects[0], _value_text(it.value)))
            continue
        latest = _LATEST_OPEN.search(str(it.summary or ""))
        parts.append(OPENING_NONE % it.objects[0] + (OPENING_LATEST % latest.group("at").strip() if latest else ""))
    if len(rows) > MAX_SHAPES:
        parts[-1] += OPENING_MORE % len(rows)
    return "、".join(parts)


def opening_lines(items: Iterable[Any]) -> List[str]:
    """同一次取数(同一节、同一时刻)按语句归并的几类里,有的近 10 分钟还新开、有的没有新开时,点名两边并交代怎么下结论。"""
    groups: Dict[Tuple[str, str], List[Any]] = {}
    for it in items:
        if (getattr(it, "metric", "") == RECENT_OPEN_METRIC and getattr(it, "objects", ())
                and getattr(it, "kind", "measured") == "measured" and getattr(it, "confirmed", True)
                and _NUM.match(str(getattr(it, "value", "")).strip())):
            groups.setdefault((str(it.category), str(it.ts)), []).append(it)
    out: List[str] = []
    for (_category, ts), rows in groups.items():
        some = sorted((it for it in rows if float(str(it.value).strip()) > 0), key=lambda it: -float(str(it.value).strip()))
        none = [it for it in rows if float(str(it.value).strip()) == 0]
        if some and none:
            out.append(OPENING_HEAD % (ts, _opening_side(some, True), _opening_side(none, False)) + OPENING_RULE)
        if len(out) >= MAX_GROUPS:
            break
    return out


_JOB = re.compile(r"([^\s，,、；;：:（(]+)（作业 \d+")
_JOB_CONTENT = re.compile(r"(?<![a-z_])what\s*=|执行内容|作业内容|调用的(?:过程|语句)")


def job_lines(texts: Iterable[str]) -> List[str]:
    """素材里提到的定时作业只有名字和运行时间、没有取到它执行什么时,点明不能凭名字推断它做什么、也不能认定是用户说的那个。"""
    text = "\n".join(str(t or "") for t in texts)
    names = list(dict.fromkeys(_JOB.findall(text)))
    if not names or _JOB_CONTENT.search(text):
        return []
    return ["- 定时作业 %s：只取到名字和运行时间，没有取到它执行的内容；正文不凭名字推断它做什么，也不认定它就是用户说的"
            "某个作业，要对上还差它的执行内容。" % "、".join(names[:3])]


KB_LINE = "- 知识库出处：正文只写本素材里列出的知识库条目；素材没有列出的规范、手册、案例，不写编号或出处。"


def kb_line(kb_hits: Any, cited: bool = False) -> List[str]:
    """首诊没取到知识库条目、本轮判断也没引用任何知识库条目时点明:出处只写素材里列出的。
    这句只说「只写列出的」,不断言本轮没查过知识库(模型可能另用 kb.py 查到并在判断里采纳,素材会照常列出)。"""
    if cited or (isinstance(kb_hits, Mapping) and any(kb_hits.values())):
        return []
    return [KB_LINE]


def section_lines(cited: Sequence[Any], items: Sequence[Any], wl_involved: bool, *,
                  texts: Iterable[str] = (), kb_hits: Any = None, kb_cited: bool = False,
                  confirmed_ids: Iterable[str] = (), listed: Optional[Iterable[Any]] = None,
                  facts: Iterable[str] = ()) -> List[str]:
    """「读数与出处的口径」一节;没有要交代的口径时为空列表。kb_hits 为 None 表示不核对知识库出处;
    kb_cited 为真表示判断里引用了知识库条目(采纳的规范、先例,处置挂的知识库条目);
    confirmed_ids 是已确证根因因果闭环引用的条目编号(见 breakdown_lines);listed、facts 见 source_line。"""
    body = (breakdown_lines(cited, confirmed_ids) + moment_lines(cited) + opening_lines(items) + partial_rows_lines(cited, items)
            + job_lines(texts)
            + source_line(items, wl_involved, listed, facts) + ([] if kb_hits is None else kb_line(kb_hits, kb_cited)))
    return ["", SECTION_TITLE, *body] if body else []
