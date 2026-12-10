"""gaussdb-lockwait 的 --format json → 台账条目。两种形状:

- 此刻(默认):{skill, findings, summary, checked_at}。summary 一条、发现逐条,时间口径是 checked_at。
- 时段回看(--from/--to):另有 asp 段与 limits。口径是回看时段 asp.begin – end(ts 取终点);
  根(被挡会话数)、阻塞对、阻塞链各取前 ROW_LIMIT 条,阻塞对 / 链按各自采到的最后时刻,是逐行明细
  (--dims 阻塞对 / 阻塞链 才记);
  没有落表样本的时段、样本数、采样间隔、限制说明各记一条;asp 不可用记「不可用」。
等待时长是技能写明的估算(采到次数 × 采样间隔),指标名里写「估算」;客户端地址不进台账。
会话对象写成「会话 N」(和 sql_id 区分开);发现里点名的会话从文字里认出(先看指标 / 数值,再看依据)。
一条发现点名了等待方和被等的一方时,被等的一方(根、阻塞对里的持锁方)排在前面:record 拿第一个对象作潜在根因
落点,落到被挡的等待方上就指反了。限制说明去掉 Markdown 标题和给模型的引导语,只留正文。
死锁日志解析(--deadlock-log)的输出不是对库的实测,不转。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Sequence, Set, Tuple

from .base import (INSTANCE, RecordError, Scope, as_detail, finding_item, full_ts, is_blank, item, limit_lines,
                   now_scope, object_metric, truncate, window_scope)

SKILL = "gaussdb-lockwait"
ROW_LIMIT = 10
CATEGORY_NOW = "锁等待（此刻）"
CATEGORY_SPAN = "锁阻塞（时段回看）"
CATEGORY_PAIRS = "阻塞对（时段回看）"     # 逐对明细:--dims 阻塞对
CATEGORY_CHAINS = "阻塞链（时段回看）"    # 逐链明细:--dims 阻塞链
SESSION_RE = re.compile(r"会话\s*(\d+)")
WAIT_METRIC = "等待时长(估算,s)"
CHAIN_METRIC = "链首等待时长(估算,s)"


def _session(sid: Any) -> str:
    return "会话 %s" % sid


def _named_sessions(text: str) -> List[str]:
    out: List[str] = []
    for sid in SESSION_RE.findall(text):
        name = _session(sid)
        out += [name] if name not in out else []
    return out


def _blockers(asp: Any) -> Tuple[Set[str], Set[Tuple[str, str]]]:
    """时段回看里的根(「会话 N」)与阻塞对(等待方, 持锁方);此刻模式没有 asp,两样都空。"""
    if not isinstance(asp, Mapping):
        return set(), set()
    roots = {_session(r["sessionid"]) for r in asp.get("roots") or []
             if isinstance(r, Mapping) and not is_blank(r.get("sessionid"))}
    pairs = {(_session(p["waiter"]), _session(p["holder"])) for p in asp.get("pairs") or []
             if isinstance(p, Mapping) and not is_blank(p.get("waiter")) and not is_blank(p.get("holder"))}
    return roots, pairs


def _holders_first(named: Sequence[str], asp: Any) -> List[str]:
    """根排最前,其次是挡着同一条发现里别的会话的持锁方,其余(只是在等的)最后;同一档保持原来的先后。"""
    roots, pairs = _blockers(asp)

    def rank(name: str) -> int:
        if name in roots:
            return 0
        return 1 if any((other, name) in pairs for other in named if other != name) else 2
    return sorted(named, key=rank)


def _finding(f: Mapping[str, Any], scope: Scope, asp: Any = None) -> Dict[str, Any]:
    head = _named_sessions("%s %s" % (f.get("metric") or "", f.get("value") or ""))
    named = head or _named_sessions(str(f.get("evidence") or ""))
    return finding_item(f, scope, SKILL, named=_holders_first(named, asp))


def _note(category: str, metric: str, value: Any, objects: Sequence[str], scope: Scope, extra: str = "") -> Dict[str, Any]:
    summary = "%s，%s：%s = %s%s" % (scope.label, category, object_metric(objects, metric), value, extra)
    return item(SKILL, category, metric, value, objects, scope, summary)


def _extra(row: Mapping[str, Any], cols: Sequence[str]) -> str:
    bits = ["%s=%s" % (c, truncate(row[c])) for c in cols if not is_blank(row.get(c))]
    return "（%s）" % "，".join(bits) if bits else ""


def _seen_scope(row: Mapping[str, Any], fallback: Scope) -> Scope:
    """阻塞对 / 链:按采到的首末时刻;末刻格式不对就用回看时段。"""
    last = full_ts(row.get("last"))
    if not last:
        return fallback
    return Scope("%s 采到 %s – %s" % (fallback.label, row.get("first", ""), row.get("last", "")),
                 ts=last, begin=full_ts(row.get("first")), end=last)


def _root_items(asp: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    cols = ("state", "app", "xact_start", "sql_id", "query")
    return [_note(CATEGORY_SPAN, "被挡会话数", r.get("blocked"), [_session(r.get("sessionid"))], scope, _extra(r, cols))
            for r in (asp.get("roots") or [])[:ROW_LIMIT]
            if isinstance(r, Mapping) and not is_blank(r.get("sessionid")) and not is_blank(r.get("blocked"))]


def _pair_items(asp: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    cols = ("event", "mode", "lock_object", "lock_decoded", "sql_id", "query")
    out: List[Dict[str, Any]] = []
    for p in (asp.get("pairs") or [])[:ROW_LIMIT]:
        if not isinstance(p, Mapping) or is_blank(p.get("waiter")) or is_blank(p.get("holder")):
            continue
        objects, at, extra = [_session(p["waiter"]), _session(p["holder"])], _seen_scope(p, scope), _extra(p, cols)
        out += [_note(CATEGORY_PAIRS, metric, p[key], objects, at, extra)
                for key, metric in (("wait_s", WAIT_METRIC), ("samples", "采到次数")) if not is_blank(p.get(key))]
    return as_detail(out)


def _chain_items(asp: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    cols = ("lock", "lock_object", "waiter_app", "sql_id", "query")
    return as_detail(_note(CATEGORY_CHAINS, CHAIN_METRIC, c["wait_s"], [_session(s) for s in c.get("path") or []],
                           _seen_scope(c, scope), _extra(c, cols))
                     for c in (asp.get("chains") or [])[:ROW_LIMIT]
                     if isinstance(c, Mapping) and c.get("path") and not is_blank(c.get("wait_s")))


def _gap_items(asp: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    out = []
    for g in asp.get("gaps") or []:
        if not isinstance(g, Mapping):
            continue
        at = Scope(scope.label, ts=full_ts(g.get("end")) or scope.ts, begin=scope.begin, end=scope.end)
        value = "%s – %s" % (g.get("begin", ""), g.get("end", ""))
        out.append(_note(CATEGORY_SPAN, "没有落表样本", value, [INSTANCE], at, "（无法回看这一段的阻塞）"))
    return out


def _asp_items(asp: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    if asp.get("available") is False:
        return [_note(CATEGORY_SPAN, "不可用", str(asp.get("unavailable") or "").strip() or "（未给原因）",
                      [INSTANCE], scope)]
    basics = [_note(CATEGORY_SPAN, metric, asp[key], [INSTANCE], scope)
              for key, metric in (("samples", "样本数"), ("step_s", "采样间隔(s)")) if not is_blank(asp.get(key))]
    trunc = [_note(CATEGORY_SPAN, "结果截断", True, [INSTANCE], scope, "（阻塞链太多，只取了一部分）")] \
        if asp.get("truncated") is True else []
    return (basics + trunc + _gap_items(asp, scope) + _root_items(asp, scope) + _pair_items(asp, scope)
            + _chain_items(asp, scope))


def _text_items(payload: Mapping[str, Any], category: str, scope: Scope) -> List[Dict[str, Any]]:
    out = []
    for key, metric in (("summary", "概况"), ("limits", "限制说明")):
        text = str(payload.get(key) or "").strip()
        if key == "limits":
            text = " ".join(limit_lines(text)) or text
        if text:
            out.append(item(SKILL, category, metric, text, [INSTANCE], scope,
                            "%s，%s %s：%s" % (scope.label, category, metric, text)))
    return out


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(payload.get("findings"), list):
        raise RecordError("%s 的输出不是 --format json 的形状(要有 findings;死锁日志解析的输出不转)" % SKILL)
    asp = payload.get("asp")
    if isinstance(asp, Mapping):
        scope = window_scope(asp.get("begin", ""), asp.get("end", ""), "回看时段")
        category = CATEGORY_SPAN
        body = _asp_items(asp, scope)
    else:
        scope, category, body = now_scope(str(payload.get("checked_at") or "")), CATEGORY_NOW, []
    findings = [_finding(f, scope, asp) for f in payload["findings"] if isinstance(f, Mapping)]
    return _text_items(payload, category, scope) + body + findings
