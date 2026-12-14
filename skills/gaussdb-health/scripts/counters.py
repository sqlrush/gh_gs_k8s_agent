"""累计计数器的「距上次」增量(健康检查用)。

**要解决的问题:** 死锁数、回滚数、缓存命中这些都是**自上次统计重置以来**的累计值。
一旦发生过一次死锁,`deadlocks` 就永远 > 0,健康检查从此每次都报「死锁累计数 24」——
报了三个月,而其中可能两个月零新增。看报告的人分不出「正在发生」和「历史上发生过」,
久了就把这条当背景噪音忽略掉,真的新增死锁时也看不见。

**做法:** 每次巡检把这些计数器存成基线,下次巡检与基线相减,给出「距上次新增」。
累计值照样显示(它回答「历史上有没有」),但判定以增量为准(它回答「现在有没有」)。

**与 topsql 的增量是同一套思路,但数据形状不同** —— 这里是几个标量计数器,
那边是每条 SQL 一组计数器,所以没有合并成一个模块:合并之后两边的取值、重置判定、
呈现都要加分支,反而更难读。两处的共同教训都写在各自的 docstring 里。

**计数器变小 = 统计被重置过**(`pg_stat_reset()` / 实例重启),这时增量无意义,
必须明说,不能把负数当 0 —— 那会变成一句「距上次没有新增」,而那是错的。

**口径(v1.6.2)。** 原来取的是「当前连接的那一个库」(中间件默认连 postgres 库,业务库的回滚、死锁不在里面),
现在取全实例各库合计(concurrency.py)。两种口径的累计值不能相减 —— 全实例合计减单库的旧值,
业务库自统计重置以来的全部回滚、死锁都会被算成「距上次新增」。基线与存档报告都按口径认:
没写口径的(旧基线、旧报告)一律当单库口径;口径不同就当没有可比的,并在报告里说明。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json
import pathlib
import re
from typing import Dict, NamedTuple, Optional, Tuple


def _int(v) -> int:
    """中间件 / 基线里的整数可能是小数形态("3704.0"):按值截断,空当 0;非数字照旧报错(2026-11-08 本行报告 M4)。"""
    return int(float(v)) if v not in (None, "") else 0

BASELINE_NAME = "_counters.json"

# 要跟踪的累计计数器。键名就是报告里的说法,顺序即呈现顺序。
TRACKED = ("deadlocks", "xact_commit", "xact_rollback")

# 计数器的统计口径。没写口径的基线 / 报告(本版之前留下的)都是单库口径。
SCOPE_INSTANCE = "instance"
SCOPE_DATABASE = "database"
SCOPE_TEXT = {SCOPE_INSTANCE: "全实例各库合计", SCOPE_DATABASE: "当前连接的那一个库"}
# 报告里写口径的那一行(concurrency.py 写,load_from_reports 据此认口径)
SCOPE_ROW = "统计口径"
_SCOPE_CHANGED = "上一次巡检的死锁 / 提交回滚是按"


def scope_changed(before: str, now: str) -> str:
    """口径变了、给不出增量的原因(进报告)。"""
    return ("%s「%s」统计的，本次是「%s」，两种口径的累计值不能相减"
            % (_SCOPE_CHANGED, SCOPE_TEXT.get(before, before), SCOPE_TEXT.get(now, now)))


def is_scope_change(why: str) -> bool:
    return str(why or "").startswith(_SCOPE_CHANGED)


class Delta(NamedTuple):
    """一个计数器的「现在」与「距上次新增」。

    delta 为 None = 没有可比的基线(第一次巡检),或统计被重置过 —— 两种都不能当 0。
    """
    name: str
    now: int
    delta: Optional[int]


class Deltas(NamedTuple):
    items: Dict[str, Delta]
    since: str          # 基线的时刻(空 = 没有基线)
    reset: bool         # 计数器变小 → 统计被重置过,增量不可用
    note: str           # 给报告照抄的一句话


def _path(base_dir: Optional[pathlib.Path], instance_key: str) -> Optional[pathlib.Path]:
    if base_dir is None or not instance_key:
        return None
    return base_dir / "health" / instance_key / BASELINE_NAME


def baseline_path(base_dir, instance_key: str):
    """基线放在报告存档目录里:`<dir>/health/<实例键>/_counters.json`。

    没有存档目录(非容器环境)就没有基线 —— 返回 None,调用方如实说明「给不出增量」,
    不能悄悄退回「累计值当增量」。
    """
    return _path(base_dir, instance_key)


# 读不到基线的原因只说「为什么没有可比的」;这次留没留下基线由调用方补(它才知道存没存成)。
NO_ARCHIVE = "没有报告存档目录(GSDB_REPORTS_DIR 未设置),没有上一次巡检可比"
FIRST_RUN = "这是第一次对这个实例做完整巡检,没有上一次可比"


def load(path: Optional[pathlib.Path], scope: str = SCOPE_DATABASE) -> Tuple[Dict[str, int], str, str]:
    """读基线。返回 (计数器, 基线时刻, 读不到的原因)。基线口径与 scope 不同 → 当没有可比的。"""
    if path is None:
        return {}, "", NO_ARCHIVE
    if not path.exists():
        return {}, "", FIRST_RUN
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, "", "基线读不出来(%s)" % exc
    vals = d.get("counters") if isinstance(d, dict) else None
    if not isinstance(vals, dict):
        return {}, "", "基线里没有计数器"
    got = str(d.get("scope") or SCOPE_DATABASE)
    if got != scope:
        return {}, "", scope_changed(got, scope)
    out: Dict[str, int] = {}
    for k, v in vals.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    if not out:
        return {}, "", "基线里的计数器都解析不了"
    return out, str(d.get("at") or ""), ""


def load_baseline(path: Optional[pathlib.Path], scope: str = SCOPE_DATABASE) -> Tuple[Dict[str, int], str, str]:
    """先读基线文件;没有 / 读不出来时退回存档里上一份完整巡检报告(同一目录)。两处都按口径认。"""
    vals, at, why = load(path, scope)
    if vals or path is None:
        return vals, at, why
    rvals, rat, rwhy = load_from_reports(path.parent, scope)
    if rvals:
        return rvals, rat, ""
    # 没有基线文件、上一份报告是另一种口径:说口径变了,不说「第一次」
    return vals, at, (rwhy if why == FIRST_RUN and is_scope_change(rwhy) else why)


# 存档报告里这几个计数器所在的维度与行(collectors.collect_concurrency 写的形状)。
REPORT_DIM = "Transactions / Concurrency"
_COMMIT_ROLLBACK = re.compile(r"^\s*(\d+)/(\d+)")


def load_from_reports(report_dir: Optional[pathlib.Path],
                      scope: str = SCOPE_DATABASE) -> Tuple[Dict[str, int], str, str]:
    """存档里上一份**完整「此刻」巡检**报告 → (计数器, 报告时刻, 读不到的原因)。

    基线文件是 2026-10-17 才有的,在那之前存档的实例第一次升级上来时没有它,
    而上一份报告里明明写着当时的累计值 —— 不用它,就白白再等一次巡检。
    时段报告(*.span.json)不算:它的数是窗口内的增量,维度也不同。
    """
    if report_dir is None:
        return {}, "", NO_ARCHIVE
    idx = _read_json(report_dir / "index.json")
    entries = [e for e in (idx if isinstance(idx, list) else [])
               if isinstance(e, dict) and ".span" not in str(e.get("file", ""))]
    if not entries:
        return {}, "", FIRST_RUN
    last = max(entries, key=lambda e: str(e.get("at", "")))
    vals, got = _counters_in_report(_read_json(report_dir / str(last.get("file"))))
    if not vals:
        return {}, "", "上一份存档报告(%s)里找不到死锁 / 提交回滚计数" % last.get("at", "?")
    if got != scope:
        return {}, "", scope_changed(got, scope)
    return vals, str(last.get("at") or ""), ""


def _read_json(path: pathlib.Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _counters_in_report(payload) -> Tuple[Dict[str, int], str]:
    """(计数器, 口径)。没有「统计口径」那一行的是本版之前的报告:单库口径。"""
    dims = payload.get("dims") if isinstance(payload, dict) else None
    dim = next((d for d in dims or [] if isinstance(d, dict) and d.get("dimension") == REPORT_DIM), {})
    out: Dict[str, int] = {}
    scope = SCOPE_DATABASE
    for row in dim.get("rows") or []:
        if not isinstance(row, list) or len(row) < 2:
            continue
        label, value = str(row[0]), str(row[1])
        if label == SCOPE_ROW and value.startswith(SCOPE_TEXT[SCOPE_INSTANCE]):
            scope = SCOPE_INSTANCE
        if label == "deadlocks" and value.strip().isdigit():
            out["deadlocks"] = int(value)
        m = _COMMIT_ROLLBACK.match(value) if label == "commit/rollback" else None
        if m:
            out["xact_commit"], out["xact_rollback"] = int(m.group(1)), int(m.group(2))
    return out, scope


def save(path: Optional[pathlib.Path], at: str, counters: Dict[str, int],
         scope: str = SCOPE_DATABASE) -> bool:
    """留下基线(带口径)。失败返回 False —— 存不下基线不该让这次巡检失败。"""
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"at": at, "scope": scope, "counters": counters}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(path)
        return True
    except (OSError, TypeError, ValueError):
        return False


def compute(now: Dict[str, int], before: Dict[str, int], since: str) -> Deltas:
    """现在的计数器 vs 基线 → 每项的增量。"""
    if not before:
        # 留没留下基线这里不知道(局部巡检不留、存档目录可能没有),不在这里许诺
        return Deltas(items={k: Delta(k, _int(now.get(k, 0)), None) for k in TRACKED},
                      since="", reset=False, note="没有基线,这次只能给累计值")
    # 任一项变小 → 统计被重置过。只看两边都有的项。
    shrunk = [k for k in TRACKED
              if k in before and _int(now.get(k, 0)) < _int(before[k])]
    if shrunk:
        return Deltas(items={k: Delta(k, _int(now.get(k, 0)), None) for k in TRACKED},
                      since=since, reset=True,
                      note=("计数器比上次小了(%s)—— 统计被重置过(pg_stat_reset 或实例重启),"
                            "这次给不出「距上次新增」,**不是「没有新增」**" % "、".join(shrunk)))
    items = {}
    for k in TRACKED:
        cur = _int(now.get(k, 0))
        items[k] = Delta(k, cur, cur - _int(before[k]) if k in before else None)
    return Deltas(items=items, since=since, reset=False,
                  note="「距上次新增」是与上一次巡检(%s)相比的增量" % (since or "未知时刻"))


def rollback_pct(d: Deltas, window: str = "delta") -> Optional[float]:
    """回滚率。window='delta' 用增量算(这段时间的回滚率),'total' 用累计值算。

    **增量回滚率才反映现在。** 累计回滚率被历史摊平:库跑了一个月、刚才十分钟疯狂回滚,
    累计回滚率可能还是 0.1%,而这十分钟其实是 90%。
    """
    c, r = d.items.get("xact_commit"), d.items.get("xact_rollback")
    if c is None or r is None:
        return None
    if window == "delta":
        if c.delta is None or r.delta is None:
            return None
        total = c.delta + r.delta
        return 100.0 * r.delta / total if total > 0 else None
    total = c.now + r.now
    return 100.0 * r.now / total if total > 0 else None
