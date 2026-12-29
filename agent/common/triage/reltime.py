"""题述里相对此刻的说法 → 所问时段(数据库所在时区)。

「大约 N 小时 M 分钟前」「N 分钟前」「半小时前」「一个多小时前」:以那一刻为中心前后各取 10 分钟
(只说到「多少个多小时」的前后各 30 分钟),终点不晚于此刻。说的是还在持续的现象(「现在还慢」「N 分钟前开始变慢」
且没说已恢复)时不取时段 —— 那是问此刻,时段模式会跳过此刻的会话采样。同一句里有两处相对说法时不猜。
命令行的 --begin-time/--end-time 也可写 <N>m-ago 这类相对写法,单位可从大到小组合(1h30m-ago;和 health --from 同一套,
common.timewin.parse_time);写错时报错列出可用写法,并提示这两个参数可以不填、由问题原文换算(OMIT_HINT)。

v1.6.2:「N 个半小时前」按 N 小时 30 分钟算(原先只认出后半截的「半小时」);「大约 A 前到 B 前」这种两头都是相对说法的
时段直接取 [此刻 − 较远的一头, 此刻 − 较近的一头],不再因为一句里有两处相对说法而放弃。相对说法落在「上线 / 发布 /
变更」这类变更事件的同一分句里、又没说已恢复时,它说的是变更时刻而不是故障时段(故障在此刻),不取时段。

「昨天 / 今天 / 前天 HH:MM 到 HH:MM」(day_ranges / day_window):日期词和钟点之间可以夹「上午 / 下午 / 晚上 / 凌晨」这类
时段词,「下午 3:08」这类 12 小时制按时段词换到 24 小时制(止点没写时段词时沿用起点的);一句里有几个日期词时,
取紧挨着钟点区间的那个(「昨晚上线……今天 08:00 到 09:20 变慢」取「今天」),别的日期词不参与判断。

「此刻」取库的钟点(local_now):容器本机钟按 common/dbclock 登录建档时测得的库钟偏移校正。容器钟与库钟对不齐时
(容器时区不同、两边的钟有偏差或整体错开),「N 小时前」「<N>m-ago」才落在库的时间线上;
两边一致时校正量为 0,结果与只用本机钟完全相同;档案里没有偏移时退回本机钟。
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Optional, Tuple

from .. import dbclock
from .. import timeline as tl
from .. import timewin

HALF = dt.timedelta(minutes=10)
WIDE_HALF = dt.timedelta(minutes=30)
FMT = "%Y-%m-%d %H:%M:%S"
# --begin-time/--end-time 写错时接在报错后面:两个参数都不填时,首诊自己从问题原文换算所问时段(relative_window)
OMIT_HINT = ("首诊的 --begin-time / --end-time 也可以都不填：问题原文里有「N 小时 M 分钟前」「昨天 HH:MM 到 HH:MM」"
             "这类说法时，首诊自己换算成所问时段")
_CN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_DUR = (r"(?:(\d+|[一二两三四五六七八九十])\s*个?\s*(多|半)?\s*小时\s*(?:(\d+)\s*分(?:钟)?)?"
        r"|(半)\s*个?\s*小时|(\d+)\s*分钟)")
_AGO = re.compile(_DUR + r"\s*(?:之|以)?前")
_DUR_ONLY = re.compile(_DUR)
_RANGE = re.compile(re.sub(r"\((?!\?)", "(?:", _DUR) + r"(?:\s*(?:之|以)?前)?\s*(?:到|至|[-~～—]+)\s*"
                    + re.sub(r"\((?!\?)", "(?:", _DUR) + r"\s*(?:之|以)?前")
_CHANGE_EVENT = re.compile(r"上线|发布|发版|变更|升级|部署|割接|回滚|改了|调整了")
_CLAUSE_END = re.compile(r"[，。,；;！？!?\n]")
_ONGOING = re.compile(r"一直到现在|至今仍|目前仍|现在(?:仍|还|依然)|直到现在|此刻仍|仍在")
_STARTED = re.compile(r"^\s*(?:就)?开始")
_RECOVERED = re.compile(r"好了|恢复|消失|结束|过去了|停了")
DAY_WORDS = r"(昨晚|昨夜|昨天|昨日|前天|今天|今日)"
_PERIOD = r"(凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间|夜里|夜间|半夜)?"
_CLOCK = r"([01]?\d|2[0-3])[:：]([0-5]\d)(?:[:：]([0-5]\d))?"
_DAY_RANGE = re.compile(DAY_WORDS + r"\s*" + _PERIOD + r"\s*" + _CLOCK + r"\s*(?:到|至|[-~～—])\s*" + _PERIOD
                        + r"\s*" + _CLOCK + r"(?![\d:：])")
_AFTERNOON = ("下午", "傍晚", "晚上", "晚间")      # 12 小时制写法在这些时段词后面要加 12
_NOON_PM_MAX = 5                                   # 「中午 1:30」= 13:30;中午 6 点以后不这么写
_DAYS_BACK = {"前天": 2}


def _minutes(m: "re.Match[str]") -> Tuple[int, bool]:
    hours, extra, mins, half, only_mins = m.groups()[:5]
    if half:
        return 30, False
    if only_mins:
        return int(only_mins), False
    h = int(hours) if hours.isdigit() else _CN[hours]
    if extra == "半":
        return h * 60 + 30, False
    return h * 60 + int(mins or 0), bool(extra == "多" and not mins)


def _span_minutes(text: str) -> int:
    m = _DUR_ONLY.search(text)
    return _minutes(m)[0] if m else 0


def range_window(query: str, now: dt.datetime) -> Tuple[str, str]:
    """「大约 A 前到 B 前」(两头都是相对此刻的说法)→ [此刻 − 较远的一头, 此刻 − 较近的一头];恰好一处才取。"""
    found = list(_RANGE.finditer(query or ""))
    if len(found) != 1:
        return "", ""
    head, _, tail = re.split(r"(到|至|[-~～—]+)", found[0].group(0), maxsplit=1)
    far, near = sorted((_span_minutes(head), _span_minutes(tail)), reverse=True)
    if near <= 0 and far <= 0:
        return "", ""
    begin, end = now - dt.timedelta(minutes=far), min(now - dt.timedelta(minutes=near), now)
    return (begin.strftime(FMT), end.strftime(FMT)) if begin < end else ("", "")


def _clause(text: str, start: int, end: int) -> str:
    left = max((m.end() for m in _CLAUSE_END.finditer(text, 0, start)), default=0)
    right = _CLAUSE_END.search(text, end)
    return text[left:right.start() if right else len(text)]


def _change_moment(text: str, m: "re.Match[str]") -> bool:
    """相对说法说的是变更时刻(同一分句里有上线 / 发布 / 变更),且没说故障已恢复:故障在此刻,不取过去的时段。"""
    return bool(_CHANGE_EVENT.search(_clause(text, m.start(), m.end()))) and not _RECOVERED.search(text)


def ago_window(query: str, now: dt.datetime) -> Tuple[str, str]:
    """now 是数据库所在时区的此刻(不带时区)。认不出、说不准就返回 ("", "")。"""
    text = query or ""
    ranged = range_window(text, now)
    if ranged[0]:
        return ranged
    found = list(_AGO.finditer(text))
    if len(found) != 1 or _ONGOING.search(text):
        return "", ""
    m = found[0]
    if (_STARTED.match(text[m.end():]) and not _RECOVERED.search(text)) or _change_moment(text, m):
        return "", ""
    minutes, wide = _minutes(m)
    if minutes <= 0:
        return "", ""
    center = now - dt.timedelta(minutes=minutes)
    half = WIDE_HALF if wide else HALF
    begin, end = center - half, min(center + half, now)
    return (begin.strftime(FMT), end.strftime(FMT)) if begin < end else ("", "")


# 「从今天早上上班起」「从昨晚起」「今天上午开始」这类相对起点(v1.7.3 rc6):起点按日期词 + 时段词 / 上班 / 钟点换算,
# 终点取此刻。只用于实例级资源曲线的问题(CPU、负载、IO、内存、连接数、QPS/TPS):这类问题要拿整段与前一天同时段对比,
# 只看此刻的采样说不清「从什么时候起涨的、比平时高多少」;单条语句变慢、报错这类问题照旧问此刻(不改原有判断)。
# 时段词取该时段开头的钟点,宁早勿晚(起点早一点只多带进一段平稳期,晚了会漏掉起涨的那一刻)。
_SINCE_DAYS = {"今天": 0, "今日": 0, "昨天": 1, "昨日": 1, "昨晚": 1, "昨夜": 1, "前天": 2}
_SINCE_HOURS = {"凌晨": 0, "清晨": 5, "一早": 6, "早上": 6, "早晨": 6, "上午": 8, "中午": 11, "下午": 13,
                "傍晚": 17, "晚上": 18, "晚间": 18, "夜里": 20, "夜间": 20, "半夜": 23}
_NIGHT_DAYS = ("昨晚", "昨夜")
_WORK_START_HOUR = 8                               # 「上班 / 开工 / 业务上来」按 8 点
_SINCE = re.compile(r"(今天|今日|昨天|昨日|昨晚|昨夜|前天)?\s*(凌晨|清晨|一早|早上|早晨|上午|中午|下午|傍晚|晚上|晚间|夜里|夜间|半夜)?"
                    r"\s*(上班|开工|业务上来)?\s*(?:([01]?\d|2[0-3])\s*(?:[:：]\s*([0-5]\d)|点(半)?))?\s*(?:就|一直)?\s*"
                    r"(?:起|开始|以来)")
_RESOURCE = re.compile(r"cpu|负载|load|(?<![a-z])io(?![a-z])|内存|连接数|qps|tps", re.I)


def _since_start(m: "re.Match[str]", now: dt.datetime) -> Optional[dt.datetime]:
    day, period, work, hour, minute, half = m.groups()
    if not (day or period or work or hour):
        return None
    if hour:
        clock = dt.time(_hour24(period, int(hour)), int(minute or (30 if half else 0)))
    elif work:
        clock = dt.time(_WORK_START_HOUR, 0)
    elif period or day in _NIGHT_DAYS:
        clock = dt.time(_SINCE_HOURS.get(period or "晚上", 0), 0)
    else:
        clock = dt.time(0, 0)
    start = dt.datetime.combine(now.date() - dt.timedelta(days=_SINCE_DAYS.get(day or "", 0)), clock)
    return start - dt.timedelta(days=1) if not day and start > now else start


def since_window(query: str, now: dt.datetime) -> Tuple[str, str]:
    """「从 <日期词><时段词 / 上班 / 钟点> 起」→ [起点, 此刻];恰好一处、问的是实例级资源曲线、没说已恢复、
    不是变更时刻(「昨晚上线后开始」)才取。now 是库此刻(不带时区)。认不出返回 ("", "")。"""
    text = query or ""
    found = [(m, at) for m in _SINCE.finditer(text) for at in [_since_start(m, now)] if at is not None]
    if len(found) != 1 or not _RESOURCE.search(text) or _RECOVERED.search(text) or _change_moment(text, found[0][0]):
        return "", ""
    start = found[0][1]
    return (start.strftime(FMT), now.strftime(FMT)) if start < now else ("", "")


def squeezed(text: str) -> str:
    """连续的空白并成一个(含换行的并成换行)。几个时段写法里相邻的可选空白会反复试配,成片空白能拖到几十秒。"""
    return re.sub(r"\s{2,}", lambda m: "\n" if "\n" in m.group(0) else " ", text or "")


def yesterday_window(query: str, now: dt.datetime) -> Tuple[str, str]:
    """仅给出“昨天”时取库时区的完整自然日。细分时段、事件起点和比较留给各自的解析。"""
    if not re.search(r"昨天|昨日", query) or re.search(
            r"今天|今日|前天|前日|昨晚|昨夜|明天|[上中下]午|早[晨上]|晚上|夜间|凌晨|傍晚|"
            r"[:：]|[0-9一二三四五六七八九十]点|同时[间段]|相比|对比|比较|同比|环比|"
            r"(?:跟|和|比|较|相对|对照)\s*昨|昨[天日].{0,6}比(?!例)|"
            r"至今|到现在|以来|之后|发布后|上线后|从昨|\d+月\d+", query):
        return "", ""
    end = dt.datetime.combine(now.date(), dt.time())
    return str(end - dt.timedelta(days=1)), str(end)


def day_ranges(query: str) -> list:
    """题述里「日期词 [时段词] 钟点 到 [时段词] 钟点」的全部匹配(re.Match)。"""
    return list(_DAY_RANGE.finditer(query or ""))


def _hour24(period: Optional[str], hour: int) -> int:
    if period in _AFTERNOON and hour < 12:
        return hour + 12
    if period == "中午" and 1 <= hour <= _NOON_PM_MAX:
        return hour + 12
    return hour


def day_window(match: "re.Match[str]", now: dt.datetime) -> Tuple[str, str]:
    """一处「日期词 钟点 到 钟点」→ 库所在日期上的 [起, 止];now 是库此刻(不带时区)。起不早于止时给 ("", "")。"""
    label, p1, h1, m1, s1, p2, h2, m2, s2 = match.groups()
    begin = dt.time(_hour24(p1, int(h1)), int(m1), int(s1 or 0))
    end = dt.time(_hour24(p2 or p1, int(h2)), int(m2), int(s2 or 0))
    if begin >= end:
        return "", ""
    date = now.date() - dt.timedelta(days=_DAYS_BACK.get(label, int(label.startswith("昨"))))
    return str(dt.datetime.combine(date, begin)), str(dt.datetime.combine(date, end))


def _container_now(zone: dt.tzinfo) -> dt.datetime:
    return dt.datetime.now(zone)


def _db_skew(here: dt.datetime) -> dt.timedelta:
    """库钟比本机钟快多少:本次会话那台档案里的库钟偏移(库钟点 − 本机 UTC,含时区)减去库时区此刻的 UTC 偏移。
    没有偏移时为 0(退回本机钟);库钟与本机钟一致时偏移正好等于时区偏移,同样为 0。"""
    offset = dbclock.offset_for()
    if offset is None:
        return dt.timedelta(0)
    return offset - (here.utcoffset() or dt.timedelta(0))


def local_now(db_timezone: str, now: Optional[dt.datetime] = None) -> dt.datetime:
    """数据库所在时区的此刻(不带时区)。给了 now 就按它算(调用方自带时钟,不再校正):带时区的换到库时区;
    不带时区的就是库所在时区的钟点,原样用 —— 不按本机时区解释(v1.7.7:原先用 astimezone,本机是太平洋时间时
    「昨天」错了一天)。不给时取本机钟,再加上库钟与本机钟的差(_db_skew),即库此刻的钟点。"""
    zone = tl.resolve_tz(db_timezone)
    if now is not None:
        local = now.astimezone(zone) if now.tzinfo is not None else now
        return local.replace(tzinfo=None, microsecond=0)
    here = _container_now(zone)
    return (here + _db_skew(here)).astimezone(zone).replace(tzinfo=None, microsecond=0)


# 所问时段的起点晚于库当前时刻时首诊直接拒绝(1.7.2 rc7):多半是拿容器的 date 当了库时刻(容器时区常与库差几个小时),
# 按它取数取的是不存在的时段,写作素材的「评估时段」也一路错下去。库钟点由登录时测得的偏移推算,偏移按 15 分钟取整,
# 两边的钟有漂移时推算值最多差 7.5 分钟:容许 FUTURE_SLACK 的误差,免得把刚说的「现在」误判成未来
FUTURE_SLACK = dt.timedelta(minutes=10)
CLOCK_FIX = "请改用 <N>m-ago 这种写法（如 70m-ago）或不填，不要用容器的 date 换算。"
FUTURE_BEGIN = ("--begin-time %s：所给时段晚于数据库此刻 %s，可能用了本机时钟。" + CLOCK_FIX + OMIT_HINT)
# 问题原文里有能换算的说法(relative_window 认得出)、而所给时段与换算结果差出 DRIFT_WARN 以上时只提醒、不拦:
# 拿错钟算出的过去时段,「晚于此刻」拦不住
DRIFT_WARN = dt.timedelta(minutes=30)
WINDOW_DRIFT = ("所给时段 %s ~ %s 与问题原文按库钟换算的时段 %s ~ %s 差了约 %d 分钟，可能用了本机时钟；"
                "照常按所给时段取数。时段不对时重跑首诊：" + CLOCK_FIX)


def _parsed(text: str, what: str) -> Optional[dt.datetime]:
    try:
        return timewin.parse_time((text or "").strip(), what) if (text or "").strip() else None
    except ValueError:
        return None


def future_begin(begin: str, db_now: Optional[dt.datetime], slack: dt.timedelta = FUTURE_SLACK) -> str:
    """起点晚于库此刻 + slack 时返回报错文字;库时刻取不到(None)、没给起点或起点不是绝对时刻时返回空串(不拦)。"""
    at = _parsed(begin, "--begin-time")
    if db_now is None or at is None:
        return ""
    return FUTURE_BEGIN % (at.strftime(FMT), db_now.strftime("%Y-%m-%d %H:%M")) if at > db_now + slack else ""


def window_drift(begin: str, end: str, derived: Tuple[str, str], db_now: Optional[dt.datetime],
                 limit: dt.timedelta = DRIFT_WARN) -> str:
    """所给时段没盖住问题原文换算出的时段(derived,relative_window 的结果)、差出 limit 以上时返回提醒文字,否则空串。
    差多少 = 换算时段伸出所给时段的那一截(所给时段更宽、把它盖住不算差);没给终点时按库此刻算。
    库时刻取不到、原文换算不出时段或所给时段认不出时不提醒。"""
    lo, hi = _parsed(derived[0], "derived"), _parsed(derived[1], "derived")
    given_lo = _parsed(begin, "--begin-time")
    given_hi = _parsed(end, "--end-time") or db_now
    if db_now is None or None in (lo, hi, given_lo, given_hi):
        return ""
    off = max(given_lo - lo, hi - given_hi, dt.timedelta(0))
    if off <= limit:
        return ""
    return WINDOW_DRIFT % (given_lo.strftime(FMT), given_hi.strftime(FMT), lo.strftime(FMT), hi.strftime(FMT),
                           int(off.total_seconds() // 60))


def absolute_times(begin: str, end: str, db_timezone: str,
                   now: Optional[dt.datetime] = None) -> Tuple[str, str]:
    """--begin-time/--end-time 里的 <N>m-ago、1h30m-ago、now 换成数据库所在时区的绝对时间;其余写法原样返回。
    写错抛 ValueError:列出可用写法(timewin.parse_time),再提示可以都不填(OMIT_HINT)。"""
    def one(text: str, what: str) -> str:
        raw = (text or "").strip()
        if raw.lower() == "now":
            return local_now(db_timezone, now).strftime(FMT)
        if not raw.lower().endswith("-ago"):
            return text or ""
        try:
            return timewin.parse_time(raw, what, local_now(db_timezone, now)).strftime(FMT)
        except ValueError as exc:
            raise ValueError("%s。%s" % (exc, OMIT_HINT)) from exc
    return one(begin, "--begin-time"), one(end, "--end-time")
