"""等待方逐条明细的输出上限(v1.6.1)。

一条阻塞链上可能排着成百上千个等待会话:首诊对每条等待边各记一条等待方语句,链有多长就记多少条。
台账和首诊明细文件照旧保留全量(证据门、grounding、corrections 都按全量核对),
只是给模型看的标准输出——首诊 JSON、detail、confirm 的 JSON、render 的写作素材和回执行——
逐条只列前 WAITER_SHOWN 个等待方、前 PAIR_SHOWN 条锁等待记录,其余按应用、阻塞方和语句归并成一句,
总数照实写。不超过上限时输出与原来逐字相同。
"""
from __future__ import annotations

from typing import Any, Callable, Collection, Dict, Iterable, List, Mapping, Sequence, Tuple

# 逐条列出的等待方 / 锁等待记录条数;归并说明最多几组(按人数从多到少),再多的合成一句。
# 锁等待记录来自 lockwait.pairs(首诊取前 20 行),少量等待方各带一两条锁记录时不到 PAIR_SHOWN,原样列出。
WAITER_SHOWN = 8
PAIR_SHOWN = 12
GROUP_SHOWN = 4
# 写作素材里锁等待逐条说明合计的字节上限:语句很长时再少列几条,保证整份 render 输出不超预算。
MATERIAL_MAX_BYTES = 8 * 1024
# 单次技能调用的标准输出(含回执行和 JSON)的目标上限;opencode 单次工具输出约 50 KB / 2000 行就截断。
STDOUT_BUDGET_BYTES = 30 * 1024

_PAIR_KEY = ("locktype", "lock_object", "holder_sessionid", "holder_mode", "waiter_mode")


def waiter_key(sample: Mapping[str, Any]) -> Tuple[str, str, str]:
    """同一应用、同一阻塞方、同一条语句的等待方归为一组。"""
    return (str(sample.get("app") or ""), str(sample.get("holder_sessionid") or ""), str(sample.get("query") or ""))


def pair_key(pair: Mapping[str, Any]) -> Tuple[str, ...]:
    return tuple(str(pair.get(k) or "") for k in _PAIR_KEY)


def pick(items: Sequence[Mapping[str, Any]], *, limit: int, key: Callable[[Mapping[str, Any]], Any],
         first: Callable[[Mapping[str, Any]], bool] = lambda _item: False):
    """不超过上限时原样返回 (全部, ())。超过时先选 first 为真的每组第一条,再选其余各组第一条,
    再按原顺序补满;返回 (列出的, 归并的),列出的 first 为真的在前,其余保持原顺序。"""
    items = tuple(items)
    if len(items) <= limit:
        return items, ()
    heads, seen = [], set()
    for index, item in enumerate(items):
        group = key(item)
        if group not in seen:
            seen.add(group)
            heads.append(index)
    preferred = [i for i in heads if first(items[i])]
    leading = [i for i, item in enumerate(items) if first(item)]
    ranked = list(dict.fromkeys((*preferred, *heads, *leading, *range(len(items)))))
    keep = sorted(ranked[:max(0, limit)], key=lambda i: (not first(items[i]), i))
    chosen = set(keep)
    return tuple(items[i] for i in keep), tuple(it for i, it in enumerate(items) if i not in chosen)


def groups(items: Iterable[Mapping[str, Any]], key: Callable[[Mapping[str, Any]], Any]) -> List[Tuple[Any, List]]:
    """按 key 分组,人数多的在前,同样多按首次出现的顺序。"""
    found: Dict[Any, List] = {}
    for item in items:
        found.setdefault(key(item), []).append(item)
    return sorted(found.items(), key=lambda kv: -len(kv[1]))


def _ages(samples: Sequence[Mapping[str, Any]]) -> Tuple[float, ...]:
    ages = []
    for sample in samples:
        try:
            ages.append(float(sample.get("query_age_s")))
        except (TypeError, ValueError):
            continue
    return tuple(ages)


def age_span(samples: Sequence[Mapping[str, Any]]) -> str:
    """等待方语句已运行时长的范围(秒,最短–最长);都没采到返回空串。"""
    ages = _ages(samples)
    if not ages:
        return ""
    low, high = min(ages), max(ages)
    return "%ss" % low if low == high else "%s–%ss" % (low, high)


def _apps(samples: Sequence[Mapping[str, Any]]) -> str:
    return "、".join(dict.fromkeys(str(s["app"]) for s in samples if s.get("app"))) or "应用未知"


def merged_waiter_lines(samples: Sequence[Mapping[str, Any]], *, waiting: Callable[[Mapping[str, Any]], bool] = None,
                        limit: int = GROUP_SHOWN) -> List[str]:
    """归并的等待方:前 limit 组各一句「另有 M 个等待方(应用,语句相同)…」,其余合成一句。"""
    found = groups(samples, waiter_key)
    lines = []
    for (app, holder, query), members in found[:limit]:
        if query:
            who = "（%s，语句相同）" % app if app else "（语句相同）"
        else:
            who = "（%s）" % app if app else ""
        parts = ["另有 %d 个等待方%s等待阻塞方会话 %s" % (len(members), who, holder or "未知"),
                 ("当前语句 " + query) if query else "没采到等待方语句"]
        span = age_span(members)
        if span:
            parts.append("等待方语句已运行 " + span)
            if waiting and all(waiting(s) for s in members):
                parts.append("这段时间基本都在等锁")
        lines.append("，".join(parts))
    rest = [s for _key, members in found[limit:] for s in members]
    if rest:
        lines.append(_rest_line(rest))
    return lines


def _statements(samples: Sequence[Mapping[str, Any]]) -> Tuple[int, int]:
    """(语句种数, 没采到语句的个数)。语句种数按语句原文去重,不按(应用、阻塞方、语句)分组数 ——
    排成队列时每个等待方的阻塞方都不同,分组数等于人数。"""
    queries = {str(s.get("query")) for s in samples if s.get("query")}
    return len(queries), sum(1 for s in samples if not s.get("query"))


def _rest_line(rest: Sequence[Mapping[str, Any]]) -> str:
    kinds, missing = _statements(rest)
    if not kinds:
        return "其余 %d 个等待方都没采到语句（%s），未逐条列出" % (len(rest), _apps(rest))
    note = "；其中 %d 个没采到语句" % missing if missing else ""
    return "其余 %d 个等待方分属 %d 种语句（%s%s），未逐条列出" % (len(rest), kinds, _apps(rest), note)


def text_bytes(lines: Iterable[str]) -> int:
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


def _sid(sample: Mapping[str, Any]) -> str:
    return str(sample.get("sessionid") or "")


def _holder(sample: Mapping[str, Any]) -> str:
    return str(sample.get("holder_sessionid") or "")


def _queues(samples: Sequence[Mapping[str, Any]], roots: Collection[str]) -> int:
    """不直接等根会话的等待方都在等另一个等待方、且每个等待方身后至多排一个时是队列,返回队列条数;否则 0。"""
    waiters = {_sid(s) for s in samples}
    behind = [_holder(s) for s in samples if _holder(s) not in roots]
    if not behind or len(set(behind)) != len(behind) or any(h not in waiters for h in behind):
        return 0
    taken = set(behind)
    return sum(1 for s in samples if _holder(s) in roots and _sid(s) in taken)


def waiter_total_line(samples: Sequence[Mapping[str, Any]], shown: Sequence[Mapping[str, Any]],
                      roots: Collection[str]) -> str:
    """阻塞链等待方总数这一行:直接等根会话的几个,其余是排成队列(依次等前一个)还是经别的等待方间接等;
    逐条列出的里有没采到语句的写明几个。roots 是根会话的会话号(及对象)。"""
    total = len(samples)
    direct = sum(1 for s in samples if _holder(s) in roots)
    head = "这条阻塞链共 %d 个等待方，其中直接等根会话的 %d 个" % (total, direct)
    if total > direct:
        queues = _queues(samples, roots)
        shape = ("一条队列" if queues == 1 else " %d 条队列" % queues) if queues else ""
        head += ("，其余 %d 个排成%s，依次等前一个" % (total - direct, shape) if shape
                 else "，其余 %d 个经别的等待方间接等待" % (total - direct))
    missing = _statements(shown)[1]
    note = "；其中 %d 个没采到语句" % missing if missing else ""
    return "%s。下面逐条列出 %d 个（直接等根会话的优先%s），其余 %d 个按应用、阻塞方和语句归并。" % (
        head, len(shown), note, total - len(shown))


def merged_pair_lines(pairs: Sequence[Mapping[str, Any]], *, limit: int = GROUP_SHOWN) -> List[str]:
    """归并的锁等待记录:按锁类型、表、阻塞方和模式各写一句,其余合成一句。"""
    found = groups(pairs, pair_key)
    lines = []
    for (kind, table, holder, held, wanted), members in found[:limit]:
        fields = ["锁类型 " + (kind or "未知")]
        if table:
            fields.append("锁记录中的表 " + table)
        fields.append("阻塞方会话 " + (holder or "未知"))
        fields.extend(label + value for label, value in (("持有模式 ", held), ("请求模式 ", wanted)) if value)
        lines.append("另有 %d 条锁等待记录（%s）未逐条列出" % (len(members), "，".join(fields)))
    rest = sum(len(members) for _key, members in found[limit:])
    if rest:
        lines.append("其余 %d 条锁等待记录未逐条列出" % rest)
    return lines


def _roots(record: Mapping[str, Any]) -> set:
    return {str(v) for v in (record.get("sessionid"), *(record.get("objects") or ())) if v}


def _merged_summary(samples: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    found = groups(samples, waiter_key)
    rows = [{"count": len(members), "app": app, "holder_sessionid": holder, "query": query,
             **({"query_age_s": age_span(members)} if age_span(members) else {})}
            for (app, holder, query), members in found[:GROUP_SHOWN]]
    rest = [s for _key, members in found[GROUP_SHOWN:] for s in members]
    if rest:
        kinds, missing = _statements(rest)
        rows.append({"count": len(rest), "statements": kinds, "apps": _apps(rest),
                     **({"no_statement": missing} if missing else {})})
    return rows


def _merged_pairs(pairs: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    found = groups(pairs, pair_key)
    rows = [{"count": len(members), **{k: v for k, v in zip(_PAIR_KEY, key) if v}}
            for key, members in found[:GROUP_SHOWN]]
    rest = sum(len(members) for _key, members in found[GROUP_SHOWN:])
    if rest:
        rows.append({"count": rest})
    return rows


def compact_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    """JSON 视图:waiter_statements / waiter_pairs 超过上限时只留前几条,另记总数和归并组;否则原样。"""
    out = dict(record)
    roots = _roots(record)
    samples = record.get("waiter_statements") or ()
    if isinstance(samples, (list, tuple)) and len(samples) > WAITER_SHOWN:
        shown, rest = pick(samples, limit=WAITER_SHOWN, key=waiter_key,
                           first=lambda s: str(s.get("holder_sessionid") or "") in roots)
        out.update(waiter_statements=list(shown), waiter_statements_total=len(samples),
                   waiter_statements_merged=_merged_summary(rest))
    pairs = record.get("waiter_pairs") or ()
    if isinstance(pairs, (list, tuple)) and len(pairs) > PAIR_SHOWN:
        shown, rest = pick(pairs, limit=PAIR_SHOWN, key=pair_key)
        out.update(waiter_pairs=list(shown), waiter_pairs_total=len(pairs), waiter_pairs_merged=_merged_pairs(rest))
    return out


def _compact_list(rows: Any) -> Any:
    if not isinstance(rows, (list, tuple)):
        return rows
    return [compact_record(r) if isinstance(r, Mapping) else r for r in rows]


def compact_section(name: str, data: Any) -> Any:
    """首诊明细区块的输出视图:证据和阻塞链摘要里的等待方明细按上限归并,其余区块原样。"""
    if name in ("evidence", "added_evidence"):
        return _compact_list(data)
    if name == "lock_summary" and isinstance(data, Mapping) and "root_sessions" in data:
        return {**data, "root_sessions": _compact_list(data["root_sessions"])}
    return data


def _same_details(evidence: Any, root: Mapping[str, Any]) -> str:
    """阻塞链摘要的根会话与哪条证据带着完全相同的等待方明细;没有返回空串。"""
    for item in evidence if isinstance(evidence, (list, tuple)) else ():
        if (isinstance(item, Mapping) and item.get("id")
                and list(item.get("waiter_statements") or ()) == list(root.get("waiter_statements") or ())
                and list(item.get("waiter_pairs") or ()) == list(root.get("waiter_pairs") or ())):
            return str(item["id"])
    return ""


def _root_view(root: Any, evidence: Any) -> Any:
    if not isinstance(root, Mapping) or len(root.get("waiter_statements") or ()) <= WAITER_SHOWN:
        return compact_record(root) if isinstance(root, Mapping) else root
    same = _same_details(evidence, root)
    if not same:
        return compact_record(root)
    # 整份首诊包里同一份等待方明细只写一遍(在证据里),这里留总数和出处。
    view = {key: value for key, value in root.items() if key not in ("waiter_statements", "waiter_pairs")}
    view.update(waiter_statements_total=len(root.get("waiter_statements") or ()),
                waiter_pairs_total=len(root.get("waiter_pairs") or ()), waiter_details_in=same)
    return view


def compact_pack(data: Mapping[str, Any]) -> Dict[str, Any]:
    """首诊包整份 JSON 的输出视图。"""
    out = {key: compact_section(key, value) for key, value in data.items()}
    summary = data.get("lock_summary")
    if isinstance(summary, Mapping) and isinstance(summary.get("root_sessions"), (list, tuple)):
        roots = [_root_view(root, data.get("evidence")) for root in summary["root_sessions"]]
        out["lock_summary"] = {**summary, "root_sessions": roots}
    return out
