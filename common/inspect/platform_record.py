"""按需取平台数据(设计 §3.3 第 3 轮「假设与区分性取证」的库外一侧):

    inspect.py record --ledger <台账> --session <句柄> --why "<为什么>" -- platform <函数名> [--from 起] [--to 止]
                      [--metrics 指标1,指标2] [--node 节点] [--sql-id 语句号] [--limit 条数] [--type 备份类型]

**为什么要有。** 库内取证有白名单技能可 record,库外只有编排在调(第 1 轮探查、check 补采):要区分「备份在跑」与
「业务读盘」、看两天前谁改了备份窗口,模型没有入口。这里只放行 common.mgmt 里只读的高层函数(FUNCS 白名单),
走同一个适配层与覆盖账本,结果按 platform_probe 的口径换成事实记进台账(source=api:<登记名>),写作时可引用编号。

**管控接口调用频率敏感,不许滥调**:一次巡检最多 MAX_CALLS 次;同一个函数同一组参数已取过的直接给出原来的编号,不再调;
不带时间与其他参数、而第 1 轮或 check 已调过的,也直接给台账里那几条的编号(要换时间窗就写 --from / --to);
没开通、平台报错、超时照覆盖账本的口径记进「查不了的部分」(按登记名),不要换个时间窗重试同一个接口。
不给 --from / --to 时:变化槽的(任务、操作日志、备份、参数修改历史等)从本次时间窗终点往回 72 小时,
其余用本次时间窗;巡检没有时间窗时各接口用自己的缺省。时间一律是数据库时钟 'YYYY-MM-DD HH:MM[:SS]'。
"""
from __future__ import annotations

import dataclasses
import re
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import call_gaps, connect, factlog, platform_probe as pp, probe_plan, workdir
from .facts import SLOT_CHANGE, SLOT_OBJECT, SLOT_PHENOMENON, SLOT_SCOPE

KEYWORD = "platform"
MAX_CALLS = 6
FUNCS: Mapping[str, str] = {
    "backups": SLOT_CHANGE, "backup_policy": SLOT_CHANGE, "tasks": SLOT_CHANGE, "operations": SLOT_CHANGE,
    "param_history": SLOT_CHANGE,
    "param_diff": SLOT_CHANGE, "sql_patches": SLOT_CHANGE, "plan_bindings": SLOT_CHANGE,
    "restorable_window": SLOT_PHENOMENON, "alarms": SLOT_PHENOMENON, "metric_groups": SLOT_PHENOMENON,
    "metric_series": SLOT_PHENOMENON, "platform_inspections": SLOT_PHENOMENON,
    "platform_inspection_items": SLOT_PHENOMENON, "top_sql": SLOT_SCOPE, "slow_sql_list": SLOT_SCOPE,
    "slow_sql_detail": SLOT_SCOPE, "dr_status": SLOT_OBJECT,
}
# 选项 → 适配函数的参数名;--from / --to 是时间窗
OPTIONS: Mapping[str, str] = {"--from": "start", "--to": "end", "--metrics": "metrics", "--node": "node",
                              "--sql-id": "sql_id", "--limit": "limit", "--type": "backup_type"}
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?$")
STATE_KEY = "platform_calls"
LOOKBACK = probe_plan.Group("按需取变化槽的平台数据", (), probe_plan.LOAD_LOOKBACK_H)


class RequestError(ValueError):
    """命令写错了(函数不在白名单、选项不认识、时间写法不对)。message 说清怎么改。"""


@dataclasses.dataclass(frozen=True)
class Request:
    func: str
    start: str = ""
    end: str = ""
    kwargs: Tuple[Tuple[str, Any], ...] = ()

    @property
    def key(self) -> str:
        return "%s|%s|%s|%s" % (self.func, self.start, self.end, ";".join("%s=%s" % kv for kv in self.kwargs))


def wanted(argv: Sequence[str]) -> bool:
    """record 的技能部分是不是 platform。"""
    items = list(argv)
    return "--" in items and items[items.index("--") + 1:items.index("--") + 2] == [KEYWORD]


def _value(option: str, raw: str) -> Any:
    if option in ("--from", "--to"):
        if not _TIME.match(raw.strip()):
            raise RequestError("%s 要写数据库时钟 'YYYY-MM-DD HH:MM[:SS]'，收到「%s」" % (option, raw))
        text = raw.strip()
        return text if len(text) == 19 else text + ":00"
    if option == "--metrics":
        names = [m.strip() for m in raw.split(",") if m.strip()]
        if not names:
            raise RequestError("--metrics 要写指标名，逗号分隔（先用 platform metric_groups 查可用指标）")
        return tuple(names)
    if option == "--limit":
        if not raw.strip().isdigit() or not 0 < int(raw) <= 200:
            raise RequestError("--limit 要写 1–200 的整数，收到「%s」" % raw)
        return int(raw)
    return raw.strip()


def parse(args: Sequence[str]) -> Request:
    """`platform` 之后的部分 → Request。写错时抛 RequestError(说清白名单与可用选项)。"""
    items = list(args)
    if not items or items[0] not in FUNCS:
        raise RequestError("platform 后面要写白名单里的函数名：%s；收到「%s」" % (
            "、".join(FUNCS), items[0] if items else ""))
    found: Dict[str, Any] = {}
    i = 1
    while i < len(items):
        option = items[i].split("=", 1)[0]
        if option not in OPTIONS:
            raise RequestError("不认识的选项「%s」（可用：%s）" % (items[i], "、".join(OPTIONS)))
        if "=" in items[i]:
            raw, i = items[i].split("=", 1)[1], i + 1
        elif i + 1 < len(items):
            raw, i = items[i + 1], i + 2
        else:
            raise RequestError("选项 %s 缺少取值" % option)
        found[OPTIONS[option]] = _value(option, raw)
    start, end = found.pop("start", ""), found.pop("end", "")
    return Request(items[0], start, end, tuple(sorted(found.items())))


def _window(req: Request, window: Mapping[str, Any], now: str) -> Tuple[str, str]:
    """没给时间的按缺省补:变化槽的从时间窗终点往回 72 小时,其余用本次时间窗。给了的照用。"""
    if req.start or req.end:
        return req.start, req.end
    begin, end = str(window.get("begin") or ""), str(window.get("end") or "")
    if not begin:
        return "", ""
    return probe_plan.window_of(LOOKBACK, begin, end, now) if FUNCS[req.func] == SLOT_CHANGE else (begin, end)


@dataclasses.dataclass(frozen=True)
class Done:
    """一次调用的结果:记进台账的编号、没查成时的登记名与说明。"""
    ids: Tuple[str, ...] = ()
    lines: Tuple[str, ...] = ()
    failed_api: str = ""
    failed_line: str = ""


def _call(mgmt: Any, req: Request, start: str, end: str, ledger_path: str, ledger: Any) -> Done:
    probe = pp.Probe(req.func, FUNCS[req.func])
    result = pp.probe(mgmt, float("inf"), (probe,), start=start, end=end, clock=lambda: 0.0,
                      kwargs=dict(req.kwargs))
    (outcome,) = result.outcomes
    if outcome.fact is None:
        return Done(failed_api=outcome.api, failed_line=outcome.unchecked_line())
    from ..evidence.ledger import update_ledger
    holder: List[Tuple[str, ...]] = []

    def add(cur: Any) -> Any:
        updated, ids = factlog.record(cur, (outcome.fact,))
        holder.append(ids)
        return updated
    updated, _path = update_ledger(ledger_path, ledger, add)
    fact = outcome.fact
    ids = (holder[-1] if holder else ()) or tuple(
        it.id for it in updated.items if (it.source, it.summary) == (fact.source, fact.summary))[:1]
    return Done(ids=ids, lines=tuple("[%s] %s" % (i, line) for i, line in zip(ids, result.lines())))


def _state(work: Optional[Any]) -> Dict[str, Any]:
    if work is None:
        return {}
    try:
        return workdir.load_state(work)
    except (OSError, ValueError):
        return {}


def _render(req: Request, done: Done, start: str, end: str) -> str:
    span = "（时间窗 %s ~ %s）" % (start or "接口缺省", end or "此刻") if start or end else "（时间窗按接口缺省）"
    if done.failed_api:
        return ("## 平台数据没取到%s\n- %s\n已记进「查不了的部分」，正文要写明；不要换个时间窗重试同一个接口。\n"
                % (span, done.failed_line))
    body = "\n".join("- " + line for line in done.lines) or "- 取到了，但没能记进台账（台账写入失败）"
    return "## 平台数据（管控接口实测，已记进台账）%s\n%s\n写作时引用编号，数字照抄并注明接口。\n" % (span, body)


def _remember(work: Any, state: Mapping[str, Any], req: Request, done: Done) -> None:
    calls = list(state.get(STATE_KEY) or []) + [{"key": req.key, "ids": list(done.ids), "api": done.failed_api}]
    unchecked = list(state.get("unchecked") or [])
    errors = list(state.get(call_gaps.ERRORS_KEY) or [])
    if done.failed_api:
        unchecked = list(dict.fromkeys(unchecked + [done.failed_api]))
        errors = list(dict.fromkeys(errors + [done.failed_line]))      # 收尾按说明分类(参数不全 / 超时 / 被拒)
    probed = list(dict.fromkeys(list(state.get("probed") or []) + [req.func]))
    try:
        workdir.updated_state(work, **{STATE_KEY: calls, "unchecked": unchecked, "probed": probed,
                                       call_gaps.ERRORS_KEY: errors})
    except (OSError, ValueError) as exc:
        print("warn: 平台取数没写进巡检状态（%s）" % exc, file=sys.stderr)


def _earlier_ids(ledger: Any, func: str) -> Tuple[str, ...]:
    """第 1 轮 / check 按同一函数记进台账的事实编号(事实的 values.probe 记着函数名)。"""
    return tuple(it.id for it in ledger.items if isinstance(it.value, Mapping) and it.value.get("probe") == func)


def _repeat(state: Mapping[str, Any], req: Request, ledger: Any) -> str:
    if not (req.start or req.end or req.kwargs) and req.func in (state.get("probed") or ()):
        ids = _earlier_ids(ledger, req.func)
        got = "、".join(ids) if ids else "没查成，已在「查不了的部分」"
        return ("这一项第 1 轮或 check 已经按缺省时间窗取过（%s），不再重复调管控接口；要换时间窗请写 --from / --to。\n"
                % got)
    for call in state.get(STATE_KEY) or ():
        if call.get("key") == req.key:
            got = "、".join(call.get("ids") or ()) or ("没查成（%s）" % call.get("api") if call.get("api") else "无新增")
            return "这一项本次巡检已经取过（%s），不再重复调管控接口：直接引用台账里的编号。\n" % got
    if len(state.get(STATE_KEY) or ()) >= MAX_CALLS:
        return ("本次巡检按需取平台数据已到 %d 次上限（管控接口调用频率敏感），不再调；"
                "按现有证据推进，没取到的写进「待人工确认」。\n" % MAX_CALLS)
    return ""


def run(ledger_ref: str, handle: str, args: Sequence[str], work: Optional[Any]) -> Tuple[int, str]:
    """一次按需取数。返回 (退出码, 输出)。命令写错 2;取到、没查成、重复、到上限都是 0(结果写在输出里)。"""
    try:
        req = parse(args)
    except RequestError as exc:
        return 2, "error: %s\n" % exc
    from ..evidence.ledger import load_ledger
    try:
        ledger = load_ledger(ledger_ref)
    except (OSError, ValueError) as exc:
        return 2, "error: 台账读不到（%s）\n" % exc
    state = _state(work)
    repeat = _repeat(state, req, ledger)
    if repeat:
        return 0, repeat
    try:
        mgmt = connect.mgmt_session(connect.open_session(handle))
    except Exception as exc:          # noqa: BLE001 —— 句柄失效等:说清楚,不当成平台没开通
        return 2, "error: 会话不可用（%s），先按回执重新登录拿句柄\n" % type(exc).__name__
    if mgmt is None:
        done = Done(failed_api=pp.NO_SESSION_NAME, failed_line="管控平台接口：本实例没有可用的管控会话")
        start = end = ""
    else:
        window = (ledger.inspect.get("window") or {}) if ledger.inspect else {}
        start, end = _window(req, window, str(mgmt.now()) if hasattr(mgmt, "now") else "")
        done = _call(mgmt, req, start, end, ledger_ref, ledger)
    if work is not None:
        _remember(work, state, req, done)
    return 0, _render(req, done, start, end)


__all__ = ["FUNCS", "KEYWORD", "MAX_CALLS", "OPTIONS", "Request", "RequestError", "parse", "run", "wanted"]
