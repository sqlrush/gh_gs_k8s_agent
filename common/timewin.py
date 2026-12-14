"""时间段的覆盖解析 —— 用户说「最近 N 分钟」或「某个时间段」时,实际评估哪一段、为什么。

**原则(用户 2026-10-18 定):不追求精确,只要把用户说的时间段覆盖住;并且告诉用户
实际评估的是哪一段、为什么是这一段。**

累计计数器没有历史,任何「一段时间」都只能由两个时刻的累计值相减得到。可用的时刻有三类:

  snapshot  WDR 快照。库自己按 wdr_snapshot_interval 定时拍(openGauss 5.0.3 是每小时一个,
            保留 wdr_snapshot_retention_days 天)。最可靠,但粒度粗。
  sample    我们自己存的采样。有人问过才有,通常比快照更贴近用户要的时刻。
  live      此刻的实时值。用户的终点在最新快照之后(所有「最近 N 分钟」都是)时,
            只有它能当终点。

规则:
  起点 = 不晚于用户起点、离它最近的那个时刻;
  终点 = 不早于用户终点、离它最近的那个时刻(用户终点在此刻或之后 → 此刻)。
这样算出来的窗口**一定包住**用户要的时间段,代价是可能更宽 —— 宽多少、为什么,写进说明。

**起点与终点之间不能跨过实例重启或统计重置。** 计数器在那一刻清零,跨过去相减得到的是
负数或一个毫无意义的数。所以终点在重置之后时,起点只能从重置之后的时刻里选;
选不到「不晚于用户起点」的,就退而取重置之后最早的那个,并在说明里讲清楚少了哪一段 ——
**不悄悄只覆盖一部分**。

本模块只做选择与说明,不取数、不相减:每类计数器怎么读、怎么减,由各 skill 自己做。
时间一律用**数据库所在时区**的本地时间(快照时间就是这么存的,用户说的时间也按这个理解)。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import List, NamedTuple, Optional, Tuple

# 用户给的时间。秒可有可无;T 或空格分隔都认。
_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M")
_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.I)
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# `-ago` 前面的时长:单一单位(30m、2h),或 d/h/m/s 从大到小组合、每个单位至多一次(1h30m、2d3h、45m30s)。
# 1.6.2:用户常按「N 小时 M 分钟前」写组合写法,原先只认单一单位,被拒后报错又只提绝对时刻。
_AGO_UNITS = ("d", "h", "m", "s")
_AGO_RE = re.compile(r"^\s*" + r"\s*".join(r"(?:(\d+)\s*%s)?" % u for u in _AGO_UNITS) + r"\s*$", re.I)
# 时刻写错时列给用户的可用写法(parse_time 的报错);相对写法只在调用方给了此刻(now)时才列。
ABS_TIME_FORMS = "绝对时刻 YYYY-MM-DD HH:MM 或 YYYY-MM-DD HH:MM:SS（数据库所在时区），例如 2026-10-17 10:46"
REL_TIME_FORMS = ("相对此刻的 <N>d / <N>h / <N>m / <N>s 加 -ago（例如 30m-ago、2h-ago），"
                  "或把单位从大到小组合（例如 1h30m-ago、2d3h-ago）；now 表示此刻")

# cover 的 slack 说明里「为什么按同一时刻算」的默认说法(绝对时刻);相对写法的说法由调用方给(slack_why)
SNAP_SLACK_WHY = "快照通常在整点后几秒才打"
# 用户明说的时段的端点容忍(cover 的 slack,见 endpoint_slack)。WDR 快照通常在整点后几秒才打,按整点问一小时,
# 严格「包住」就要往外多退一个快照,评估成两小时、数字约翻倍。容忍取 min(2 分钟, 所问时长的 5%):
# 一小时容忍 2 分钟,十分钟容忍 30 秒 —— 少掉的几秒相对所问时长可以忽略,说明里如实写出差了几秒。
# Top SQL 时段榜与首诊按时段取快照共用这一套(原在 gaussdb-topsql 的 span.py,1.6.2 搬到这里)。
SNAP_SLACK_MAX_S = 120.0
SNAP_SLACK_SHARE = 0.05
# 相对写法(`Nm-ago` / `Nh-ago` / `now`)的端点容忍放宽到 min(10 分钟, 所问时长的 10%):相对写法的参照时刻是脚本
# 运行那一刻,而智能体常在用户提问几分钟后才调用,端点整体往后漂几分钟;按 2 分钟容忍又会多退一个快照。
REL_SLACK_MAX_S = 600.0
REL_SLACK_SHARE = 0.10
REL_SLACK_WHY = "你给的是相对写法，按脚本运行那一刻往回推，和提问时刻差几分钟是常态"
# 窗口比用户要的宽多少以内不必专门提醒 —— 快照落点差个一两分钟,说了反而是噪音。
WIDEN_QUIET_S = 120
# 宽到这个倍数以上,提醒「冲高会被摊薄」。
DILUTE_FACTOR = 2.0
# WDR 快照最短也保留这么久(wdr_snapshot_retention_days 取值 1~8 天)。最早的快照比这还新,
# 就不可能是「过了保留期被清理」—— 是快照(或实例)那时才开始有(2026-12-01 v1.5.5,试跑发现)。
MIN_RETENTION = _dt.timedelta(days=1)
# 统计重置时刻紧跟在实例启动之后(新起的实例,库级统计在首次访问时才落时刻)时,按「实例启动」说。
STARTUP_SLACK = _dt.timedelta(minutes=10)


class Point(NamedTuple):
    """一个可以当窗口端点的时刻。

    kind  "snapshot" | "sample" | "live"
    at    数据库本地时间
    ref   snapshot → 快照 ID;sample → 调用方自己的采样对象;live → None
    """
    kind: str
    at: _dt.datetime
    ref: object = None

    def label(self) -> str:
        if self.kind == "snapshot":
            return "快照 %s（%s）" % (self.ref, self.at.strftime("%m-%d %H:%M"))
        if self.kind == "sample":
            return "上次采样（%s）" % self.at.strftime("%m-%d %H:%M:%S")
        return "此刻（%s）" % self.at.strftime("%m-%d %H:%M:%S")


class Coverage(NamedTuple):
    """解析结果。start/end 为 None 表示一个端点都选不出来(此时 complete 必为 False)。"""
    want_from: _dt.datetime
    want_to: _dt.datetime
    start: Optional[Point]
    end: Optional[Point]
    complete: bool          # 是否完整包住了用户要的时间段
    note: str               # 给用户的说明 —— 调用方**原样**放进报告

    @property
    def span_s(self) -> float:
        if self.start is None or self.end is None:
            return 0.0
        return max(0.0, (self.end.at - self.start.at).total_seconds())


# ---------------------------------------------------------------- 解析用户的说法

def parse_time(text: str, what: str, now: Optional[_dt.datetime] = None) -> _dt.datetime:
    """绝对时刻(数据库所在时区),或相对调用那一刻的 `30m-ago` / `1h30m-ago` / `now`(要给 now)。"""
    raw = (text or "").strip()
    if now is not None and raw.lower() == "now":
        return now
    if now is not None and raw.lower().endswith("-ago"):
        secs = ago_seconds(raw[:-4])
        if secs is not None:
            try:
                return now - _dt.timedelta(seconds=secs)
            except (OverflowError, ValueError) as exc:
                raise ValueError("%s超出可表示的日期范围" % what) from exc
    for fmt in _TIME_FORMATS:
        try:
            return _dt.datetime.strptime(raw, fmt)
        except ValueError:
            continue
    forms = (ABS_TIME_FORMS, REL_TIME_FORMS) if now is not None else (ABS_TIME_FORMS,)
    raise ValueError("%s「%s」看不懂。可用写法：%s" % (what, raw, "；".join(forms)))


def ago_seconds(amount: str) -> Optional[int]:
    """`-ago` 前面的时长 → 秒:`30m` / `2h` / `1h30m` / `2d3h` / `45m30s`。单位只认 d/h/m/s,从大到小、
    每个单位至多一次;不合法(没有数字、单位不认识、顺序颠倒、重复)返回 None,由调用方报错,不猜。"""
    m = _AGO_RE.fullmatch(amount or "")
    if not m or not any(v is not None for v in m.groups()):
        return None
    return sum(int(v) * _UNIT_S[u] for v, u in zip(m.groups(), _AGO_UNITS) if v is not None)


def parse_window(text: str) -> int:
    """`10m` / `2h` / `1d` → 秒。不合法就抛 ValueError,不猜。"""
    m = _WINDOW_RE.match(text or "")
    if not m:
        raise ValueError("时间段要写成 <数字><s|m|h|d>,例如 10m、2h、1d,给的是 %r" % (text,))
    secs = int(m.group(1)) * _UNIT_S[m.group(2).lower()]
    if secs <= 0:
        raise ValueError("时间段必须大于 0,给的是 %s" % text)
    return secs


def parse_span(from_text: str, to_text: str, window_text: str,
               now: _dt.datetime) -> Tuple[_dt.datetime, _dt.datetime]:
    """用户的说法 → (起, 止)。

    `--window 10m` = (此刻 − 10 分钟, 此刻);`--from A [--to B]`,不给 B 就是到此刻。
    终点晚于此刻按此刻算 —— 未来的部分没有数据,而不是「出错」。
    """
    if window_text and (from_text or to_text):
        raise ValueError("--window 与 --from/--to 只能二选一")
    if window_text:
        secs = parse_window(window_text)
        return now - _dt.timedelta(seconds=secs), now
    if not from_text:
        raise ValueError("要给 --from(或 --window)")
    a = parse_time(from_text, "开始时间", now)
    b = parse_time(to_text, "结束时间", now) if to_text else now
    if a > b:
        raise ValueError("开始时间 %s 晚于结束时间 %s" % (from_text, to_text))
    if a > now:
        raise ValueError("开始时间 %s 在此刻(%s)之后,那段时间还没发生" % (from_text, now.strftime("%H:%M")))
    return a, min(b, now)


# ---------------------------------------------------------------- 选端点

def _human(secs: float) -> str:
    s = max(0.0, float(secs))
    if s < 90:
        return "%d 秒" % int(round(s))
    if s < 90 * 60:
        m = s / 60.0
        return ("%d 分钟" % round(m)) if abs(m - round(m)) < 0.05 else ("%.1f 分钟" % m)
    h = s / 3600.0
    return ("%d 小时" % round(h)) if abs(h - round(h)) < 0.05 else ("%.1f 小时" % h)


def _span_text(a: _dt.datetime, b: _dt.datetime) -> str:
    fmt = "%m-%d %H:%M" if a.date() != b.date() else "%H:%M"
    head = a.strftime("%m-%d %H:%M") if fmt == "%H:%M" else a.strftime(fmt)
    return "%s–%s（%s）" % (head, b.strftime(fmt), _human((b - a).total_seconds()))


def cover(want_from: _dt.datetime, want_to: _dt.datetime, points: List[Point],
          now: _dt.datetime, reset_at: Optional[_dt.datetime] = None,
          started_at: Optional[_dt.datetime] = None,
          slack: _dt.timedelta = _dt.timedelta(0), slack_why: str = "") -> Coverage:
    """选出包住 [want_from, want_to] 的最小窗口。见模块说明里的规则。

    `points` 是快照与自存采样(不含 live,live 由这里自己补);`reset_at` 是实例重启 /
    统计重置的时刻(取不到给 None);`started_at` 是实例启动时刻(可不给),只用来把
    「少了一段」的原因说准:实例那时才启动,还是统计那时被重置。

    `slack`(默认 0 = 原规则):端点容忍。快照通常在整点后几秒才打,用户按整点问一小时,严格包住就要
    往前多退一个快照、评估成两小时。给了 slack 时,起点取不晚于「用户起点 + slack」的最近一个时刻,
    终点取不早于「用户终点 − slack」的最早一个时刻(用户终点就是此刻时不放宽,终点仍是此刻);
    少掉的那几秒在说明里如实写出。`slack_why`:说明里「为什么按同一时刻算」那半句,不给用 SNAP_SLACK_WHY。
    """
    want_to = min(want_to, now)
    live = Point("live", now)
    pts = sorted((p for p in points if p.kind != "live" and p.at <= now), key=lambda p: p.at)
    end_floor = want_to - slack if want_to < now else want_to

    # 终点:不早于用户终点的最早一个时刻;一个都没有就是此刻
    end = next((p for p in pts if p.at >= end_floor), live)

    # 起点候选:终点在重置之后时,只能从重置之后的时刻里选
    usable = [p for p in pts if p.at < end.at]
    crossed = bool(reset_at and end.at >= reset_at)
    if crossed:
        usable = [p for p in usable if p.at >= reset_at]
    before = [p for p in usable if p.at <= want_from + slack]
    if before:
        start = before[-1]
        return Coverage(want_from, want_to, start, end, True,
                        _note_full(want_from, want_to, start, end, slack, slack_why))

    # 包不住起点:退而取能用的最早一个,并说清少了哪一段、为什么
    if usable:
        start = usable[0]
        why = _why_short(want_from, start, pts, reset_at, crossed, now, started_at)
        return Coverage(want_from, want_to, start, end, False,
                        "你要看的是 %s。只能评估 %s → %s：%s，%s 到 %s 这一段算不了。"
                        % (_span_text(want_from, want_to), start.label(), end.label(), why,
                           want_from.strftime("%H:%M"), start.at.strftime("%H:%M")))
    why = ("实例在 %s 重启 / 统计重置之后还没有任何快照或采样" % reset_at.strftime("%m-%d %H:%M")
           if crossed else "没有任何快照或历史采样（WDR 快照未开启或已全部过期）")
    return Coverage(want_from, want_to, None, end, False,
                    "你要看的是 %s。这段时间取不到起点：%s，没有可相减的前值。"
                    % (_span_text(want_from, want_to), why))


def _why_short(want_from, start, pts, reset_at, crossed, now=None, started_at=None) -> str:
    """包不住起点时,少了开头那一段的**真实**原因。

    2026-12-01 v1.5.5(试跑发现):实例刚起几分钟、用户问的起点比实例启动还早,原先一律说「更早的快照已按保留期
    清理」—— 原因说错了。分四种:跨过重启(重启前的快照不能相减);用户的起点早于实例启动 / 统计重置(那之前没有数);
    最早的快照比最短保留期(1 天)还新(快照那时才开始有,不是被清理);其余才是过了保留期。"""
    if crossed and any(p.at <= want_from for p in pts):
        return ("实例在 %s 重启 / 统计重置过，计数器在那一刻清零，"
                "重启之前的快照不能和之后的值相减" % reset_at.strftime("%m-%d %H:%M"))
    if crossed and reset_at is not None and want_from < reset_at:
        return _counted_from(reset_at, started_at)
    first = pts[0].at if pts else start.at
    if now is not None and now - first < MIN_RETENTION:
        return ("快照从 %s 才开始有（WDR 快照最少保留 1 天，不是过了保留期被清理），更早的时间没有快照"
                % first.strftime("%m-%d %H:%M"))
    return "更早的快照已按保留期清理（最早只到 %s）" % first.strftime("%m-%d %H:%M")


def _counted_from(reset_at: _dt.datetime, started_at: Optional[_dt.datetime]) -> str:
    """用户的起点早于计数器的起算时刻:实例那时才启动,还是统计那时被重置。"""
    at = reset_at.strftime("%m-%d %H:%M")
    if started_at is not None and _dt.timedelta(0) <= reset_at - started_at <= STARTUP_SLACK:
        return "实例在 %s 才启动，计数器从那时起算，更早的时间没有数据" % at
    if started_at is not None:
        return "统计在 %s 被重置过（实例更早就在运行），计数器从那时起算，更早的值不能相减" % at
    return "实例在 %s 启动或统计在那时重置，计数器从那时起算，更早的时间没有可相减的值" % at


def _note_full(want_from, want_to, start: Point, end: Point,
               slack: _dt.timedelta = _dt.timedelta(0), slack_why: str = "") -> str:
    """完整覆盖时给用户的说明:实际是哪一段、为什么是这一段、宽了多少意味着什么。"""
    got_s = (end.at - start.at).total_seconds()
    want_s = max(1.0, (want_to - want_from).total_seconds())
    head = ("你要看的是 %s。实际评估的是 %s → %s（%s）"
            % (_span_text(want_from, want_to), start.label(), end.label(), _human(got_s)))
    why = [_start_why(want_from, start, slack), _end_why(want_to, end, slack)]
    out = head + "：" + "，".join(w for w in why if w)
    inside = start.at <= want_from and end.at >= want_to
    if not inside:
        out += _slack_text(want_from, want_to, start, end, slack, slack_why)
    extra = got_s - want_s
    if extra > WIDEN_QUIET_S:
        out += "，%s比你要的宽 %s" % ("把你要的时间段完整包含在内，" if inside else "", _human(extra))
        if got_s > DILUTE_FACTOR * want_s:
            out += ("。结果是这 %s的总增量，你要的那段里的冲高会被摊薄一部分"
                    "——累计计数器只能在已有的时刻之间相减" % _human(got_s))
    return out + "。"


def _start_why(want_from: _dt.datetime, start: Point, slack: _dt.timedelta = _dt.timedelta(0)) -> str:
    """起点为什么是它。起点晚于用户起点只会发生在给了 slack 时(见 cover),差多少由 _slack_text 写。
    给了 slack(用户明说的时段)时,快照端点和终点同一写法:快照实际打的时刻 + 比所问早多少(1.6.2 复核提出:
    「不晚于 HH:MM 的最近一个快照」按分钟读,像是快照在那一分钟之前,其实可能在这一分钟内);slack 为 0 时说明一字不变。"""
    if start.kind == "snapshot":
        if start.at > want_from:
            return "起点用的是 %s 打的快照" % start.at.strftime("%H:%M:%S")
        if slack > _dt.timedelta(0):
            return "起点用的是 %s 打的快照（%s）" % (start.at.strftime("%H:%M:%S"), _offset_text(start.at, want_from))
        return "起点用的是不晚于 %s 的最近一个快照" % want_from.strftime("%H:%M")
    if start.kind == "sample":
        return "起点用的是 %s 那次采样" % start.at.strftime("%H:%M:%S")
    return ""


def _end_why(want_to: _dt.datetime, end: Point, slack: _dt.timedelta = _dt.timedelta(0)) -> str:
    """终点为什么是它。终点早于用户终点只会发生在给了 slack 时(见 cover);给了 slack 时写法同 _start_why。"""
    if end.kind == "live":
        return "终点是此刻"
    if end.kind == "snapshot":
        if end.at < want_to:
            return "终点用的是 %s 打的快照" % end.at.strftime("%H:%M:%S")
        if slack > _dt.timedelta(0):
            return "终点用的是 %s 打的快照（%s）" % (end.at.strftime("%H:%M:%S"), _offset_text(end.at, want_to))
        return "终点用的是不早于 %s 的最近一个快照" % want_to.strftime("%H:%M")
    return "终点用的是 %s 那次采样" % end.at.strftime("%H:%M:%S")


def _slack_text(want_from, want_to, start: Point, end: Point, slack: _dt.timedelta, why: str = "") -> str:
    """端点落在用户时刻内侧(给了 slack 时):如实写出差了多少、为什么按同一时刻算。"""
    gaps = []
    if start.at > want_from:
        gaps.append("起点比你要的 %s 晚 %s" % (want_from.strftime("%H:%M:%S"),
                                            _human((start.at - want_from).total_seconds())))
    if end.at < want_to:
        gaps.append("终点比你要的 %s 早 %s" % (want_to.strftime("%H:%M:%S"),
                                            _human((want_to - end.at).total_seconds())))
    return ("（%s，%s %s的容忍范围内：%s，按同一时刻算，不再往外多退一个快照把窗口拉宽）"
            % ("、".join(gaps), "都在" if len(gaps) > 1 else "在", _human(slack.total_seconds()), why or SNAP_SLACK_WHY))


def _offset_text(at: _dt.datetime, want: _dt.datetime) -> str:
    """端点快照相对用户时刻早 / 晚多少(落在用户时刻外侧或正好在上面时用)。两个时刻都写到秒了,
    差值到分钟以上就按整分钟说(不整时加「约」),不写「10.1 分钟」这种小数。"""
    if at == want:
        return "正是你要的 %s" % want.strftime("%H:%M:%S")
    secs = abs((at - want).total_seconds())
    mins = secs / 60.0
    side = "早" if at < want else "晚"
    if 90 <= secs < 90 * 60:
        gap = "%s%s%d 分钟" % (side, " " if abs(mins - round(mins)) < 0.05 else "约 ", round(mins))
    else:
        gap = "%s %s" % (side, _human(secs))
    return "比你要的 %s %s" % (want.strftime("%H:%M:%S"), gap)


def is_relative(text: Optional[str]) -> bool:
    """时刻写法是不是相对调用那一刻的(`30m-ago`、`1h30m-ago`、`now`)。"""
    raw = (text or "").strip().lower()
    return raw == "now" or raw.endswith("-ago")


def endpoint_slack(want_from: _dt.datetime, want_to: _dt.datetime, explicit: bool = True,
                   relative: bool = False) -> _dt.timedelta:
    """端点容忍(给 cover 的 slack):只给用户明说的时段;「最近 N 分钟」的终点就是此刻,不放宽(explicit=False)。
    relative:任一端是相对写法时按 REL_SLACK_*(两端共用一个容忍),否则按 SNAP_SLACK_*。"""
    if not explicit:
        return _dt.timedelta(0)
    want_s = max(0.0, (want_to - want_from).total_seconds())
    cap, share = (REL_SLACK_MAX_S, REL_SLACK_SHARE) if relative else (SNAP_SLACK_MAX_S, SNAP_SLACK_SHARE)
    return _dt.timedelta(seconds=min(cap, want_s * share))


def slack_why(relative: bool) -> str:
    """说明里「为什么按同一时刻算」那半句:相对写法另说;绝对时刻用 cover 的默认说法(空串 → SNAP_SLACK_WHY)。"""
    return REL_SLACK_WHY if relative else ""


def to_local(utc_stamp: str, offset: _dt.timedelta) -> Optional[_dt.datetime]:
    """自存采样的时间戳(`YYYYMMDDTHHMMSSZ`,容器时钟 UTC)→ 数据库本地时间。

    快照时间是数据库本地时间,两类时刻要放在同一根时间轴上比较才有意义。
    """
    try:
        return _dt.datetime.strptime(utc_stamp, "%Y%m%dT%H%M%SZ") + offset
    except (TypeError, ValueError):
        return None


def db_offset(db_now: _dt.datetime, utc_now: _dt.datetime) -> _dt.timedelta:
    """数据库本地时间相对 UTC 的偏移,取整到 15 分钟(时区偏移都是 15 分钟的整数倍)。

    两个时钟读数之间有几百毫秒的取数延迟,不取整的话偏移会带上这段噪音。
    """
    secs = (db_now - utc_now).total_seconds()
    return _dt.timedelta(seconds=round(secs / 900.0) * 900)
