"""触发线现算 + 四条手工清理判定 —— 纯函数，不连库。

四条规则互不短路：一张表可以同时命中 R1/R2/R3/R4，`evaluate()` 把它们分别
判一遍再拼进同一个列表，不是 elif 链 —— elif 会让一张「autovacuum 被关掉、
死元组比例同时也爆表」的表只报出排在前面的那一条，另一条真实存在的问题就
从报告里消失了。

R4 是本模块存在的核心理由：死元组能不能被回收，取决于有没有更老事务的
快照可能还用得到它们；只要这样的事务/复制槽存在，`VACUUM` 就是一条白费的
指令。所以 R4 命中时**不压制** R1/R2/R3 —— 那会把真实的膨胀问题藏起来 ——
而是给它们的 evidence 都缀上一句提示，让"建议 VACUUM"不至于误导人去跑一条
没用的命令（详见 skills/gaussdb-vacuum/SKILL.md 的「R4」一节）。

复制槽（replication_slot）这一路的 `xmin_age_s` 恒为空 —— 不是取数失败，是
`pg_replication_slots` 在这个内核上没有任何时间戳列（取数脚本那边逐列核对过
information_schema，故意把它留 NULL 而不是编造一个秒数）。
所以 R4 的判定绝不能依赖"xmin_age_s 是个可用的数字"，只依赖"oldest_xmin
里有没有条目"——一旦哪天改成依赖数值比较（哪怕只是 `if age:` 这种看似无害
的写法），复制槽这一整类阻塞源就会从判定里静默消失，而它照样在挡回收，
只是没人知道挡了多久。见 tests/test_vacuum_rules_units.py 里专门为这条防线
写的 test_r4_fires_on_a_replication_slot_with_no_usable_age。

取值一律走 common/grmp/values.py 的 is_null/as_bool/as_float —— 协议把 NULL
渲染成空串而不是 None，裸 `is None` 在这层协议下永远不成立；`or 0` 类写法
则会把「刚跑过（0 秒）」和「从没跑过（NULL）」这两个相反的事实混在一起。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import pathlib
import re
import sys

_HERE = pathlib.Path(__file__).resolve()
for _parent in _HERE.parents:
    if (_parent / "common" / "finding.py").exists():
        if str(_parent) not in sys.path:
            sys.path.insert(0, str(_parent))
        break

from common.finding import Finding, Severity  # noqa: E402
from common.grmp.values import as_bool, as_float, is_null  # noqa: E402

from thresholds import Thresholds, default_thresholds  # noqa: E402
import inflight  # noqa: E402

__all__ = [
    "Thresholds", "default_thresholds", "trigger_line", "evaluate",
    "judge_tables", "SMALL_TABLE_OBSERVE_BYTES", "is_small_table_noise",
    "partition_table_findings",
]

DIMENSION = "Dead Tuples"
SMALL_TABLE_OBSERVE_BYTES = 50 * 1024 * 1024  # <50 MB 且无 xmin 阻塞的小热表降为观察项(消除小队列表误报)

_GLOBAL_THRESHOLD_KEY = "autovacuum_vacuum_threshold"
_GLOBAL_SCALE_KEY = "autovacuum_vacuum_scale_factor"

_CODES = {
    "R1": "VACUUM_OVERDUE",
    "R2": "VACUUM_DISABLED",
    "R3": "VACUUM_DEAD_RATIO",
    "R4": "VACUUM_XMIN_BLOCKED",
}

# 报告里给人看的规则名(与 SKILL.md 各条的小标题一致)。R1~R4 只在判定与发现里内部使用,
# 不写进报告正文——读的人不知道编号指什么,写回答时照抄过去也是一串看不懂的代号。
RULE_NAMES = {
    "R1": "autovacuum 没追上",
    "R2": "autovacuum 在这张表上被关掉了",
    "R3": "死元组比例高",
    "R4": "有更老的事务挡着回收",
}

_BLOCK_NOTE_TEMPLATE = (
    "注意：%s卡住了回收，现在跑 VACUUM 也回收不掉，先处理该事务/复制槽再说。"
)

_BLOCKER_LABELS = {
    "xmin_holder": "%s",                 # 标识已是整句(会话、应用、用户),见 blockers()
    "long_xact": "会话 %s 的长事务",
    "prepared_xact": "两阶段事务 %s",
    "replication_slot": "复制槽 %s",
}


def _parse_reloptions(reloptions) -> dict:
    """`'k=v,k2=v2'` -> `{'k': 'v', 'k2': 'v2'}`。空串/None 给空字典。"""
    if is_null(reloptions):
        return {}
    out = {}
    for item in str(reloptions).split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def trigger_line(reltuples: float, settings: dict, reloptions: str) -> float:
    """`threshold + scale_factor × reltuples`。

    全局值来自 `pg_settings`（`settings` 参数），逐表的 `reloptions` 里的同名
    项覆盖 —— 覆盖是逐项独立生效的：一张表可以只覆盖 scale_factor、
    threshold 仍然吃全局值（反之亦然）。
    """
    opts = _parse_reloptions(reloptions)
    threshold = as_float(
        opts.get(_GLOBAL_THRESHOLD_KEY, settings.get(_GLOBAL_THRESHOLD_KEY, 0)))
    scale = as_float(
        opts.get(_GLOBAL_SCALE_KEY, settings.get(_GLOBAL_SCALE_KEY, 0)))
    return threshold + scale * as_float(reltuples)


def _dead_ratio(table: dict) -> float:
    live = as_float(table.get("n_live_tup"))
    dead = as_float(table.get("n_dead_tup"))
    denom = live + dead
    if denom <= 0:
        return 0.0
    return dead / denom


def _table_autovac_enabled(table: dict) -> bool:
    """`reloptions` 里的 `autovacuum_enabled=false` 优先，其次看列本身的值。"""
    opts = _parse_reloptions(table.get("reloptions", ""))
    raw = opts.get("autovacuum_enabled")
    if raw is not None and not is_null(raw):
        return as_bool(raw)
    val = table.get("autovac_enabled", True)
    if is_null(val):
        return True
    return as_bool(val)


def _blocker_label(x: dict) -> str:
    source = x.get("source", "?")
    identifier = x.get("identifier", "?")
    template = _BLOCKER_LABELS.get(source, "%s %%s" % source)
    return template % identifier


def _blocker_age_text(x: dict) -> str:
    age = x.get("xmin_age_s")
    if is_null(age):
        return "年龄未知（这一路没有时间戳列，算不出挡了多久，但它照样在挡回收）"
    return "已持续 %.0f 秒" % as_float(age)


# 存储过程调用(v1.6.1):CALL / EXEC / EXECUTE / PERFORM 开头的照旧算;SELECT 开头的只认「SELECT [schema.]函数(...)」
# 且没有 FROM 子句(FROM dual 这种 A 兼容写法也算没有)、函数不是内置聚合或系统函数。原先 SELECT 一律算,
# 把 `SELECT count(*) FROM <表> …` 这类普通查询标成「正在执行存储过程」。
_PROC_CALL = re.compile(r"^\s*(call|exec(ute)?|perform)\s+[\w.\"]+\s*\(", re.I)
_SELECT_CALL = re.compile(r"^\s*select\s+((?:[\w\"]+\s*\.\s*)?[\w\"]+)\s*\(", re.I)
_FROM = re.compile(r"\bfrom\b(?!\s+(?:sys\s*\.\s*)?dual\b)", re.I)
_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "dbe_perf", "snapshot", "sys"})
_SYSTEM_PREFIXES = ("pg_", "gs_", "dbe_", "txid_", "current_", "to_", "string_", "array_", "json", "regexp_")
_BUILTIN_FUNCS = frozenset({
    # 聚合
    "count", "sum", "avg", "min", "max", "every", "bool_and", "bool_or", "bit_and", "bit_or", "stddev",
    "stddev_pop", "stddev_samp", "variance", "var_pop", "var_samp", "listagg", "group_concat", "median",
    "percentile_cont", "percentile_disc", "mode", "corr", "covar_pop", "covar_samp",
    # 常见系统 / 内置函数
    "now", "sysdate", "localtimestamp", "clock_timestamp", "statement_timestamp", "transaction_timestamp",
    "timeofday", "date_part", "date_trunc", "extract", "age", "coalesce", "nvl", "nvl2", "nullif", "decode",
    "greatest", "least", "length", "lengthb", "substr", "substring", "upper", "lower", "trim", "ltrim", "rtrim",
    "replace", "concat", "concat_ws", "lpad", "rpad", "instr", "round", "trunc", "abs", "ceil", "floor", "mod",
    "power", "sqrt", "random", "md5", "nextval", "currval", "setval", "lastval", "version", "set_config",
    "cast", "convert", "format", "generate_series", "unnest", "row_number", "rank", "dense_rank",
})


def _bare_name(qualified: str):
    """'"Fl".settle_all' → ('fl', 'settle_all');去引号、转小写。"""
    parts = [p.strip().strip('"').lower() for p in qualified.split(".")]
    return (parts[0] if len(parts) > 1 else ""), parts[-1]


def is_proc_call(query) -> bool:
    """这条语句是不是在调存储过程 / 自定义函数(只看语句开头,不解析整条 SQL)。"""
    q = str(query or "")
    if _PROC_CALL.match(q):
        return True
    m = _SELECT_CALL.match(q)
    if not m or _FROM.search(q):
        return False
    schema, name = _bare_name(m.group(1))
    if schema in _SYSTEM_SCHEMAS or schema.startswith("dbe_"):
        return False
    return name not in _BUILTIN_FUNCS and not name.startswith(_SYSTEM_PREFIXES)


def _holder_label(h: dict) -> str:
    """会话 4840（应用 batch_job，用户 app_user，后台 / 作业线程）的事务。"""
    bits = []
    app = str(h.get("application_name") or "").strip()
    if app:
        bits.append("应用 " + app)
    user = str(h.get("usename") or "").strip()
    if user:
        bits.append("用户 " + user)
    if as_bool(h.get("background")):
        bits.append("后台 / 作业线程")
    sid = h.get("sessionid") or h.get("pid") or h.get("xact_id") or "?"
    return "会话 %s%s的事务" % (sid, ("（%s）" % "，".join(bits)) if bits else " ")


holder_label = _holder_label        # holdwait.py 用:称呼挡住持有者的那个会话


def _holder_detail(h: dict) -> str:
    q = str(h.get("query") or "").strip()
    parts = ["state=%s" % (h.get("state") or "")]
    if not is_null(h.get("unique_sql_id")) and str(h.get("unique_sql_id")) not in ("", "0"):
        parts.append("sql_id=%s" % h.get("unique_sql_id"))
    if q:
        parts.append("query=" + q[:160])
    if is_proc_call(q):
        parts.append("正在执行存储过程:用 gaussdb-proctune 看过程里有没有循环内的 EXCEPTION 块"
                     "(每进入一次就建一个子事务,事务越拖越长)")
    return " ".join(parts)


def blockers(holders, oldest_xmin: list, th: Thresholds) -> list:
    """卡住回收的来源。

    holders 是 vacuum.xmin_holder 的行(None = 没取到,白名单还没导入新脚本时):取到了就用它精确定位
    「持有 xmin 超过 th.xmin_hold_s 的事务」,长事务那一路不再从 oldest_xmin 里取(那一路只能列出
    「此刻有哪些长事务」,指不出持有者);两阶段事务与复制槽仍从 oldest_xmin 取。没取到时退回原口径。
    """
    if holders is None:
        return list(oldest_xmin)
    out = []
    for h in holders:
        age = h.get("xact_age_s")
        if is_null(age) or as_float(age) < th.xmin_hold_s:
            continue                     # 正常并发里的短事务,不算卡住
        if inflight.is_lazy_vacuum(h.get("query")):
            continue                     # lazy VACUUM(含 autovacuum worker)不挡别的 VACUUM 回收,见 inflight.py
        out.append({"source": "xmin_holder", "identifier": _holder_label(h), "xmin_age_s": age,
                    "detail": _holder_detail(h), "is_oldest": as_bool(h.get("is_oldest")),
                    "sessionid": str(h.get("sessionid") or h.get("pid") or "")})
    return out + [x for x in oldest_xmin if x.get("source") != "long_xact"]


def lazy_vacuum_holders(holders, th: Thresholds) -> list:
    """持有事务号够久、但只是在做 lazy VACUUM 的会话(没算进阻塞源),给报告交代一句用。"""
    out = []
    for h in holders or ():
        age = h.get("xact_age_s")
        if not is_null(age) and as_float(age) >= th.xmin_hold_s and inflight.is_lazy_vacuum(h.get("query")):
            out.append(_holder_label(h))
    return out


def _writes_text(table: dict) -> str:
    """死元组从哪来:这张表上的更新 / 删除次数(站在应用 DBA 角度:是哪类业务操作造成的)。"""
    if all(is_null(table.get(k)) for k in ("n_tup_upd", "n_tup_del")):
        return ""
    upd, hot, dele = (int(as_float(table.get(k))) for k in ("n_tup_upd", "n_tup_hot_upd", "n_tup_del"))
    return ("死元组来自这张表上的更新与删除:统计窗口内 UPDATE %d 次(其中 HOT %d 次)、DELETE %d 次 —— "
            "要看是哪个业务在批量更新 / 删除,用 gaussdb-topsql --by writes。" % (upd, hot, dele))


# 证据里点名的阻塞源上限(v1.6.1):持有 xmin 的事务取全量后可能有上百个(例如大批排队会话都开着事务),
# 计数(R4 的值)按全部算,证据只点名最老的几个;两阶段事务与复制槽总是列出(条数少,且最容易被忽略)。
BLOCKERS_SHOWN = 5
_XACT_SOURCES = frozenset({"xmin_holder", "long_xact"})


def shown_blockers(oldest_xmin: list, n: int) -> list:
    """列给人看的阻塞源:事务类只留前 n 个(持有者取数时已按 xmin 从老到新排),其余来源全留,原有先后不变。"""
    xacts = [x for x in oldest_xmin if x.get("source") in _XACT_SOURCES]
    if n <= 0 or len(xacts) <= n:
        return list(oldest_xmin)
    keep = {id(x) for x in xacts[:n]}
    return [x for x in oldest_xmin if x.get("source") not in _XACT_SOURCES or id(x) in keep]


def _block_note(oldest_xmin: list) -> str:
    shown = shown_blockers(oldest_xmin, BLOCKERS_SHOWN)
    labels = "、".join(_blocker_label(x) for x in shown)
    if len(shown) < len(oldest_xmin):
        labels += "等 %d 个" % len(oldest_xmin)
    return _BLOCK_NOTE_TEMPLATE % labels


def evaluate(table: dict, settings: dict, oldest_xmin: list,
             th: Thresholds) -> list:
    """返回这张表命中的规则码列表。四条规则各自独立判定，互不短路。"""
    hits = []

    reltuples = table.get("reltuples", table.get("n_live_tup", 0))
    trigger = trigger_line(reltuples, settings, table.get("reloptions", ""))
    n_dead = as_float(table.get("n_dead_tup"))

    # R1：死元组过了触发线，且 autovacuum 没跟上（从没服务过，或服务完已经很久）
    over_line = n_dead > trigger
    last_autovac_age = table.get("last_autovacuum_age_s")
    overdue = (is_null(last_autovac_age)
               or as_float(last_autovac_age) > th.autovac_overdue_s)
    # 正被 autovacuum worker 清理的表不算「没跟上」—— 它正在追(inflight.py)
    if over_line and overdue and inflight.RUNNING_KEY not in table:
        hits.append("R1")

    # R2：表级把 autovacuum 整个关掉了 —— 不管死元组堆多少、不看触发线，单独判
    if not _table_autovac_enabled(table):
        hits.append("R2")

    # R3：死元组比例高，且表大到值得管（小表比例再高也没有半夜处理的价值）
    ratio = _dead_ratio(table)
    table_bytes = as_float(table.get("table_bytes"))
    if ratio >= th.dead_ratio_warn and table_bytes >= th.min_table_bytes:
        hits.append("R3")

    # R4：有更老的事务/复制槽挡着回收 —— 只看 oldest_xmin 里有没有条目，
    #     绝不看 xmin_age_s 是不是个可用的数字（复制槽那一路恒为空）。
    #     只标在死元组已过触发线、或比例到了 R3 门槛的表上(1.6.2,试跑发现):阻塞源是全实例的,
    #     死元组比例 0.x%、远低于触发线的表也挂 R4,整张风险表都是 R4、失去区分度,还把人引向不相干的表。
    #     阻塞源本身不受影响:照样在「回收阻塞源」一节列出,合并的那条 R4 发现在没有表够格时也照出(_with_r4)。
    if oldest_xmin and n_dead > 0 and (over_line or ratio >= th.dead_ratio_warn):
        hits.append("R4")

    return hits


def _tname(table: dict) -> str:
    """证据开头写上是哪张表:两张表都命中同一条规则时,文字一模一样看起来像重复(2026-09-23 大盘上撞到)。"""
    return "%s.%s：" % (table.get("schema") or "?", table.get("table") or "?")


def _r1_finding(table: dict, trigger: float, th: Thresholds,
                note: str) -> Finding:
    last_autovac_age = table.get("last_autovacuum_age_s")
    if is_null(last_autovac_age):
        history = "从未被 autovacuum 服务过（last_autovacuum 为 NULL）"
    else:
        history = "距上次 autovacuum 已过 %.0f 秒（超过过期阈值 %.0f 秒）" % (
            as_float(last_autovac_age), th.autovac_overdue_s)
    n_dead = as_float(table.get("n_dead_tup"))
    evidence = _tname(table) + "死元组 %d 已超过触发线 %.0f；%s。" % (int(n_dead), trigger, history)
    evidence += _writes_text(table)
    if note:
        evidence += note
    return Finding(
        dimension=DIMENSION, code=_CODES["R1"], severity=Severity.WARN,
        metric="死元组数 / 触发线", value="%d" % int(n_dead),
        threshold="%.0f" % trigger, evidence=evidence,
    )


def _r2_finding(table: dict, note: str) -> Finding:
    evidence = (_tname(table) + "reloptions 里 autovacuum_enabled=false，autovacuum 永远不会"
                "处理这张表，不管死元组堆多少、触发线过没过。")
    if note:
        evidence += note
    return Finding(
        dimension=DIMENSION, code=_CODES["R2"], severity=Severity.WARN,
        metric="autovacuum_enabled", value="false", threshold="true",
        evidence=evidence,
    )


def _r3_finding(table: dict, th: Thresholds, note: str) -> Finding:
    ratio = _dead_ratio(table)
    table_bytes = as_float(table.get("table_bytes"))
    sev = Severity.CRITICAL if ratio >= th.dead_ratio_crit else Severity.WARN
    evidence = _tname(table) + ("死元组比例 %.1f%%（活 %d / 死 %d），表大小 %.0f MB —— "
                "比例过警戒线 %.0f%% 且表过门槛 %.0f MB。" % (
                    ratio * 100,
                    int(as_float(table.get("n_live_tup"))),
                    int(as_float(table.get("n_dead_tup"))),
                    table_bytes / (1024 * 1024),
                    th.dead_ratio_warn * 100,
                    th.min_table_bytes / (1024 * 1024)))
    evidence += _writes_text(table)
    if note:
        evidence += note
    return Finding(
        dimension=DIMENSION, code=_CODES["R3"], severity=sev,
        metric="死元组比例", value="%.1f%%" % (ratio * 100),
        threshold="warn>=%.0f%% / crit>=%.0f%%" % (
            th.dead_ratio_warn * 100, th.dead_ratio_crit * 100),
        evidence=evidence,
    )


R4_TABLES_SHOWN = 5     # R4 合并成一条后,证据里点名的表数上限
# 读数的口径(v1.7.3):这个数把挡着回收的事务和复制槽合在一起数,事务不论会话处在什么状态。写在依据开头(摘要截断时也留得住),
# 免得拿它当事务中空闲的会话数(两者常常接近,却不是同一个数)
R4_COUNT_BASIS = "挡着回收的事务和复制槽合计 %d 个，事务不论会话状态，不等于事务中空闲的会话数"


def _r4_finding(oldest_xmin: list, tables: tuple = ()) -> Finding:
    """R4 一条就够(v1.6.1):阻塞源是全库的,与哪张表无关。原先每张命中的表各出一条、文字一模一样,
    健康检查的结论表里重复十几行;现在合并成一条,写明影响了几张表、点名前几张。"""
    shown = shown_blockers(oldest_xmin, BLOCKERS_SHOWN)
    parts = ["%s：%s" % (_blocker_label(x), _blocker_age_text(x)) for x in shown]
    detail = "；".join(parts)
    if len(shown) < len(oldest_xmin):
        detail += "；共 %d 个（事务只列 xmin 最老的 %d 个，完整清单见 gaussdb-vacuum 的「回收阻塞源」一节）" % (
            len(oldest_xmin), BLOCKERS_SHOWN)
    evidence = ("存在更老的事务/复制槽挡着回收（%s）：%s。这些快照可能还用得到这些"
                "死元组，回收不掉——现在跑 VACUUM 也没用，先处理这些事务/"
                "复制槽。" % (R4_COUNT_BASIS % len(oldest_xmin), detail))
    if tables:
        names = "、".join(tables[:R4_TABLES_SHOWN])
        evidence += "受影响的表 %d 张：%s%s。" % (
            len(tables), names, " 等" if len(tables) > R4_TABLES_SHOWN else "")
    holders = [x for x in oldest_xmin if x.get("source") == "xmin_holder"]
    if holders:
        evidence += ("处置在应用侧:让应用方结束或拆短这个事务(批量分段提交、循环里的 EXCEPTION 挪出循环、"
                     "ORM 关掉自动 savepoint);要先放行回收的,由 DBA 断开该会话(写明会话号)。")
    return Finding(
        dimension=DIMENSION, code=_CODES["R4"], severity=Severity.WARN,
        metric="阻塞回收的事务/复制槽数", value=str(len(oldest_xmin)),
        threshold="0（存在即命中）", evidence=evidence,
    )


def oldest_blocker_age(oldest_xmin: list):
    """最老阻塞源已持续的秒数;有一个说不清(复制槽没有时间戳)就返回 None —— 按「可能很老」保守处理。"""
    ages = [x.get("xmin_age_s") for x in oldest_xmin]
    if not ages or any(is_null(a) for a in ages):
        return None
    return max(as_float(a) for a in ages)


def _table_label(table: dict) -> str:
    return "%s.%s" % (table.get("schema") or "?", table.get("table") or "?")


def _per_table_findings(table: dict, hits: list, settings: dict, oldest_xmin: list, th: Thresholds) -> list:
    """一张表的 R1/R2/R3(R4 不在这里出,由调用方合并成一条)。"""
    reltuples = table.get("reltuples", table.get("n_live_tup", 0))
    trigger = trigger_line(reltuples, settings, table.get("reloptions", ""))
    note = (_block_note(oldest_xmin) if "R4" in hits else "") + inflight.running_note(
        table, blocked="R4" in hits, blocker_age_s=oldest_blocker_age(oldest_xmin))
    out = []
    for code in hits:
        if code == "R1":
            out.append(_r1_finding(table, trigger, th, note))
        elif code == "R2":
            out.append(_r2_finding(table, note))
        elif code == "R3":
            out.append(_r3_finding(table, th, note))
    return out


def _with_r4(findings: list, first_at, r4_tables: list, oldest_xmin: list) -> list:
    """把合并后的那一条 R4 放回第一张命中表原先的位置(保持原有的先后顺序)。没有表够格挂 R4 时,
    只要有阻塞源也照出一条(放在最后):阻塞源是实例级的事实,不能因为暂时没有表过触发线就从发现里消失。"""
    if first_at is None:
        return findings + [_r4_finding(oldest_xmin, ())] if oldest_xmin else findings
    merged = _r4_finding(oldest_xmin, tuple(r4_tables))
    return findings[:first_at] + [merged] + findings[first_at:]


def judge_tables(tables: list, settings: dict, oldest_xmin: list,
                  th: Thresholds) -> list:
    """把每张表命中的规则码转成 Finding。R4 命中时给 R1/R2/R3 的 evidence 加一句提示;R4 本身全表合并成一条。"""
    out: list = []
    r4_tables: list = []
    first_r4 = None
    for table in tables:
        hits = evaluate(table, settings, oldest_xmin, th)
        if not hits:
            continue
        if "R4" in hits:
            first_r4 = len(out) + hits.index("R4") if first_r4 is None else first_r4
            r4_tables.append(_table_label(table))
        out += _per_table_findings(table, hits, settings, oldest_xmin, th)
    return _with_r4(out, first_r4, r4_tables, oldest_xmin)


def is_small_table_noise(table: dict, oldest_xmin: list) -> bool:
    """判断单表是否属于「<50 MB、未被 xmin 阻塞、未关闭 autovacuum」的小热表观察项。"""
    if oldest_xmin or not _table_autovac_enabled(table):
        return False
    raw_bytes = table.get("table_bytes")
    if is_null(raw_bytes):
        return False
    tbytes = as_float(raw_bytes)
    return 0 < tbytes < SMALL_TABLE_OBSERVE_BYTES


def partition_table_findings(tables: list, settings: dict, oldest_xmin: list, th: Thresholds):
    """按小表规模与影响门槛将死元组结果拆分为 (需处理的 Finding 列表, 观察项列表)。R4 同样全表合并成一条。"""
    actionable: list = []
    observations: list = []
    r4_tables: list = []
    first_r4 = None
    for table in tables:
        hits = evaluate(table, settings, oldest_xmin, th)
        if not hits:
            continue
        if is_small_table_noise(table, oldest_xmin) and set(hits) <= {"R1", "R3"}:
            reltuples = table.get("reltuples", table.get("n_live_tup", 0))
            trigger = trigger_line(reltuples, settings, table.get("reloptions", ""))
            tmb = as_float(table.get("table_bytes")) / (1024 * 1024)
            observations.append({
                "table": _table_label(table),
                "n_dead_tup": int(as_float(table.get("n_dead_tup"))),
                "trigger_line": int(trigger),
                "table_mb": round(tmb, 1),
                "note": "小表(%.1f MB < 50 MB)且未被 xmin 阻塞，暂列观察项，持续增长再处理" % tmb,
            })
            continue
        if "R4" in hits:
            first_r4 = len(actionable) + hits.index("R4") if first_r4 is None else first_r4
            r4_tables.append(_table_label(table))
        actionable += _per_table_findings(table, hits, settings, oldest_xmin, th)
    return _with_r4(actionable, first_r4, r4_tables, oldest_xmin), observations
