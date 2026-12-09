"""冻结水位下钻到表(白名单 vacuum.table_freeze_age,1.6.1)—— 纯函数,不连库。

库级水位(freeze.py)是库里各表冻结号的最小值,只说「这个库多高」,指不出「是哪张表拖着」。这里把业务库里
事务号年龄最高的表与分区排出来:报告里列一张表,并把排在最前面的几张写进对应库那条 VACUUM_FREEZE_AGE 发现的
证据里 —— 健康检查只读子技能的 JSON 发现,不写进证据,汇总报告里就看不到是哪张表。

几条口径(SQL 侧的依据见 scripts/registry/vacuum/table_freeze_age.yaml 的头注释):
  · 占比的分母优先用表上存储参数 autovacuum_freeze_max_age(表级设了就按表级触发强制冻结),没有才用实例值;
  · 分区表本体那一行是各分区最小值的回写,和它最老的分区通常同龄 —— 它的分区也在清单里时只列分区;
    分区都不在清单里时(最老的分区已删、本体还没回写)本体行才是拖水位的那个,照列并写「整张分区表」;
  · 系统表、别的会话建的本地临时表同样参与库级水位,照列并标注(临时表 autovacuum 清不了,只有建它的会话能处理);
  · 分区行的最近 vacuum / autovacuum 时间是整张分区表的(统计按表记);清单里有分区行时节里写明(PART_VACUUM_NOTE)。

**同样不说「库要停写」** —— 理由见 freeze.py 模块说明(本内核 64 位事务号)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import pathlib
import sys
from dataclasses import replace

_HERE = pathlib.Path(__file__).resolve()
for _parent in _HERE.parents:
    if (_parent / "common" / "finding.py").exists():
        if str(_parent) not in sys.path:
            sys.path.insert(0, str(_parent))
        break

from common.grmp.values import as_float, is_null  # noqa: E402

FREEZE_CODE = "VACUUM_FREEZE_AGE"
MAX_ROWS = 10          # 报告里最多列几行(脚本按 --limit 取回,只摆最老的这些)
MAX_IN_EVIDENCE = 3    # 写进发现证据的表数
_SYSTEM_SCHEMAS = frozenset({
    "pg_catalog", "information_schema", "dbe_perf", "snapshot", "cstore", "pg_toast", "sys", "pkg_service",
    "db4ai", "dbe_pldebugger", "dbe_pldeveloper", "pkg_util", "blockchain", "sqladvisor", "dbe_sql_util",
})
_FREEZE_KEY = "autovacuum_freeze_max_age"
MB = 1024 * 1024
# 清单里有分区行时才出这句:分区行那两列清理时间取的是整张表的统计(pg_stat_all_tables 按表记),
# 不说明就会被读成「这个分区多久没清理了」。
PART_VACUUM_NOTE = ("> 分区行的「最近 vacuum」「最近 autovacuum」是整张表的统计（这里取的是表级清理时间），"
                    "不能读成这个分区自己的清理时间。\n")


def _num(value, default: float = -1.0) -> float:
    """取值还原成数;空值或认不出的一律给 default(调用方据此判「算不出」,不当 0)。"""
    try:
        return as_float(value, default)
    except (TypeError, ValueError):
        return default


def _reloption(reloptions, key: str) -> str:
    """'k=v,k2=v2' 里取 key 的值;没有返回空串。"""
    for part in ("" if is_null(reloptions) else str(reloptions)).split(","):
        k, sep, v = part.partition("=")
        if sep and k.strip().lower() == key:
            return v.strip()
    return ""


def max_age_of(row: dict) -> float:
    """这张表的强制冻结阈值:表级存储参数优先,其次实例的 autovacuum_freeze_max_age。取不到返回 -1。"""
    own = _num(_reloption(row.get("reloptions"), _FREEZE_KEY))
    if own > 0:
        return own
    cap = _num(row.get("max_age"))
    return cap if cap > 0 else -1.0


def pct(row: dict) -> float:
    """年龄占强制冻结阈值的百分比;算不出返回 -1(调用方显示「算不出」,不当 0)。"""
    age, cap = _num(row.get("freeze_age")), max_age_of(row)
    if age < 0 or cap <= 0:
        return -1.0
    return 100.0 * age / cap


def _part_name(row: dict) -> str:
    return "" if is_null(row.get("partition_name")) else str(row.get("partition_name")).strip()


def _is_parent(row: dict) -> bool:
    return str(row.get("is_partitioned") or "0").strip() in ("1", "t", "true")


def ranked(rows) -> list:
    """按年龄从高到低(SQL 已排好,这里再排一次,不依赖取数层保序);年龄算不出的排最后。

    分区表本体那一行是各分区最小值的回写,它的分区也在清单里时就是同一件事说两遍 —— 去掉本体行,
    指到具体分区更好处置。分区都不在清单里时(最老的分区已删、本体还没重新回写)本体行才是拖水位的那个,留着。
    """
    rows = [r for r in rows or [] if isinstance(r, dict)]
    with_parts = {(r.get("schema_name"), r.get("table_name")) for r in rows if _part_name(r)}
    kept = [r for r in rows if not (_is_parent(r) and (r.get("schema_name"), r.get("table_name")) in with_parts)]
    return sorted(kept, key=lambda r: -_num(r.get("freeze_age")))


def label(row: dict) -> str:
    """schema.table + 分区说明。"""
    name = "%s.%s" % (row.get("schema_name") or "?", row.get("table_name") or "?")
    part = _part_name(row)
    level = str(row.get("part_level") or "0").strip()
    if part:
        return "%s（%s %s）" % (name, "二级分区" if level == "2" else "分区", part)
    if _is_parent(row):
        return "%s（整张分区表）" % name
    return name


def notes(row: dict) -> list:
    """需要特别说明的情况:系统表、临时表、表上关了 autovacuum、表级冻结阈值。"""
    schema = str(row.get("schema_name") or "")
    out = []
    if schema.startswith("pg_temp"):
        out.append("本地临时表：autovacuum 清不了，只有建它的会话能处理（会话结束即删除）")
    elif schema in _SYSTEM_SCHEMAS:
        out.append("系统表")
    relopts = str(row.get("reloptions") or "").lower().replace(" ", "")
    if "autovacuum_enabled=false" in relopts:
        out.append("表上关了 autovacuum")
    own = _reloption(row.get("reloptions"), _FREEZE_KEY)
    if own:
        out.append("表级 autovacuum_freeze_max_age=%s" % own)
    return out


def _ago(seconds) -> str:
    if is_null(seconds):
        return "从未"
    s = _num(seconds, 0.0)
    if s >= 86400:
        return "%.0f 天前" % (s / 86400)
    if s >= 3600:
        return "%.0f 小时前" % (s / 3600)
    return "%.0f 分钟前" % (s / 60)


def _size(n) -> str:
    if is_null(n):
        return "-"
    v = _num(n, 0.0)
    return "%.1f GB" % (v / 1024 / MB) if v >= 1024 * MB else "%.0f MB" % (v / MB)


def _i64(n) -> str:
    """事务号这种量级带千分位(148366977 与 1483669770 裸着看一眼分不出差一个数量级)。"""
    v = _num(n)
    return "-" if v < 0 else "{:,}".format(int(v))


def _pct_text(row: dict) -> str:
    p = pct(row)
    return "算不出" if p < 0 else "%.1f%%" % p


def _db_of(rows) -> str:
    return next((str(r.get("db")) for r in rows or [] if not is_null(r.get("db"))), "")


def _culprits(rows) -> str:
    top = ranked(rows)[:MAX_IN_EVIDENCE]
    return "；".join("%s 年龄 %s（%s）" % (label(r), _i64(r.get("freeze_age")), _pct_text(r)) for r in top)


def enrich(findings: list, rows, metric_of) -> list:
    """把表级下钻写进对应库那条冻结水位发现的证据(返回新列表,不改原发现)。metric_of(库名) 给那条发现的 metric。"""
    db = _db_of(rows)
    if not db or not rows:
        return list(findings)
    want = metric_of(db)
    extra = ("拖住这个库水位的是（按年龄从高到低）：%s。在低峰期先对这几张表（分区表可只对最老的分区）"
             "手工 VACUUM FREEZE（需人工执行），做完再看库级水位是否回落。" % _culprits(rows))
    return [replace(f, evidence=f.evidence + extra) if f.code == FREEZE_CODE and f.metric == want else f
            for f in findings]


def _table(headers: list, rows: list) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def _worst_elsewhere(db: str, freeze_rows, pct_of) -> str:
    """库级水位最高的库不是这次下钻的库时,说明要换库再看。"""
    scored = [(pct_of(r), str(r.get("datname") or "")) for r in freeze_rows or []]
    scored = [(p, name) for p, name in scored if p >= 0 and name]
    if not scored or not db:
        return ""
    worst, name = max(scored)
    if name == db:
        return ""
    return ("> 库级水位最高的是库「%s」（%.1f%%），这里下钻的是库「%s」：要看「%s」的表，"
            "登录时带 `--database %s` 再跑一次。\n" % (name, worst, db, name, name))


def section(rows, note: str = "", unrouted: str = "", postgres_note: str = "",
            freeze_rows=(), pct_of=None) -> str:
    """报告里库级水位之后的一节。note 非空 = 取不到;unrouted 非空 = 没切到业务库(postgres_note 是统一开头)。"""
    title = "\n#### 年龄最高的表与分区（冻结水位下钻）\n\n"
    if note:
        return title + "> 表级冻结年龄取不到：%s。库级水位照常，但这次指不出是哪张表拖着。\n" % note.rstrip("。")
    head = ""
    if unrouted:
        head = ("> %s%s。\n> 冻结号按库各记一份，下面只是 postgres 库自己的表，**不能代表业务库**。\n"
                % (postgres_note, unrouted.rstrip("。")))
    if not rows:
        return title + head + ("\n" if head else "") + "没有取到表（库里没有用户表，或冻结号都还没有记录）。\n"
    db = _db_of(rows)
    elsewhere = _worst_elsewhere(db, freeze_rows, pct_of) if pct_of and not unrouted else ""
    shown = ranked(rows)[:MAX_ROWS]
    lines = [[label(r), _i64(r.get("freeze_age")), _pct_text(r), _size(r.get("table_bytes")),
              _ago(r.get("last_vacuum_age_s")), _ago(r.get("last_autovacuum_age_s")), "；".join(notes(r)) or "-"]
             for r in shown]
    where = ("在库「%s」上查" % db) if db else "库名未取到"
    part_note = PART_VACUUM_NOTE if any(_part_name(r) for r in shown) else ""
    return (title + head + elsewhere +
            "> 库级水位是库里各表冻结号的最小值 —— 下面按年龄从高到低列出拖着水位的表和分区（%s；TOAST 已并入主表）。"
            "占比按表级 `autovacuum_freeze_max_age`（有的话）或实例值算。\n"
            "> 处置：在低峰期对排在最前面的几张表（分区表可以只对最老的分区）手工 `VACUUM FREEZE`（需人工执行），"
            "做完再看库级水位是否回落；表上关了 autovacuum 的要先查清为什么关。\n" % where +
            part_note + "\n" +
            _table(["表 / 分区", "年龄", "占强制冻结阈值", "大小", "最近 vacuum", "最近 autovacuum", "说明"], lines))


__all__ = ["MAX_ROWS", "MAX_IN_EVIDENCE", "PART_VACUUM_NOTE", "max_age_of", "pct", "ranked", "label", "notes",
           "enrich", "section"]
