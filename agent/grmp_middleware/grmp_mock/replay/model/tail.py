"""长尾 SQL:真库的语句级统计里有成百上千条 SQL,剧本只点名其中几条(「其余每条都在 1,0xx 秒以下」)。
这里按表和列确定性地生成一批像样的业务 SQL,承担点名 SQL 之外的那部分负载,让 Top SQL、活跃会话、
按表计数器看起来像一个真库。生成结果是普通的 sqls 条目,下游与点名 SQL 一视同仁。

世界文件写法(统一环境给,本题可整体覆盖或写 count: 0 关掉):
  tail:
    count: 400                       # 条数
    cap_s: 900                       # 单条每小时总耗时上限(秒,白天)
    per_hour:                        # 长尾合计(白天一小时):次数、耗时与分项(秒)、块数
      calls: 18500000
      ms: 109000                     # 秒
      cpu_ms: 56000
      io_ms: 6000
      lwlock_ms: 15000
      lock_ms: 9000
      net_ms: 6500
      blks_read: 15000000
      blks_hit: 2000000000
    tables: [acct.t_account, acct.t_cust_info, ...]  # 可选,不写用世界里全部写了 columns 的表
    seed: base
    exclude_tables: [trade.t_order]  # 可选,本题要精确控制某张表的读写量时把它排除
    shifts:                          # 可选,某时刻起长尾整体变化(乘系数;分项变了单次耗时跟着变)
      - {from: "D-1 20:00:03", scale: {blks_read: 1.03, io_ms: 1.03}}
      - {from: "D0 10:04", apps: [trade-svc], dml: true, scale: {rate: 0.04}}   # apps / dml 可选:只动这些应用的、增删改的
      - {from: "D-1 14:02", scale: {ms: 1.15, lock_ms: 1.6}}   # ms:单次整体乘系数(多出的记「其余」),再加上分项的增量
次数、各分项、块数的合计与 per_hour 一致(配平);单条的单次耗时、行数按类型(点查、范围、汇总、插入、更新)取值。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .. import noise
from ..world import WorldDoc, WorldError

COMPONENTS = ("cpu_ms", "io_ms", "lwlock_ms", "lock_ms", "net_ms")
# 类型 → (占比, 单次 ms 范围, 各分项占单次的比例, 每 CPU 毫秒的命中块数范围)
# 每次读块数按 数据文件读耗时 / 单块读耗时(0.35–0.9 ms)折算,命中块数按 CPU 耗时折算,最后整体配平到 per_hour。
_ARCH: Dict[str, Tuple[float, Tuple[float, float], Mapping[str, float], Tuple[float, float]]] = {
    "point": (0.30, (0.3, 2.4), {"cpu_ms": .55, "io_ms": .05, "lwlock_ms": .12, "lock_ms": 0, "net_ms": .18}, (6, 20)),
    "exists": (0.05, (0.2, 0.9), {"cpu_ms": .58, "io_ms": .03, "lwlock_ms": .12, "lock_ms": 0, "net_ms": .2}, (6, 16)),
    "range": (0.30, (5.0, 100.0), {"cpu_ms": .62, "io_ms": .12, "lwlock_ms": .09, "lock_ms": 0, "net_ms": .1}, (15, 60)),
    "agg": (0.13, (25.0, 900.0), {"cpu_ms": .7, "io_ms": .18, "lwlock_ms": .04, "lock_ms": 0, "net_ms": .02}, (20, 80)),
    "insert": (0.10, (0.8, 12.0), {"cpu_ms": .3, "io_ms": .03, "lwlock_ms": .2, "lock_ms": .12, "net_ms": .06}, (8, 24)),
    "update": (0.10, (3.0, 40.0), {"cpu_ms": .15, "io_ms": .03, "lwlock_ms": .08, "lock_ms": .6, "net_ms": .03}, (8, 24)),
    "delete": (0.02, (3.0, 40.0), {"cpu_ms": .18, "io_ms": .04, "lwlock_ms": .08, "lock_ms": .5, "net_ms": .03}, (8, 24)),
}
# 三组:快查询(点查 / 存在性)、增删改(行锁等待都落在这组)、范围与汇总(大头耗时)
_GROUP = {"point": "fast", "exists": "fast", "insert": "dml", "update": "dml", "delete": "dml", "range": "heavy", "agg": "heavy"}
# 长尾单次平均耗时的上限:执行历史只留超过 1 秒的语句,长尾平均要远低于 1 秒(留出 shifts 放大的余量),
# 否则「慢 SQL 列表里平均一秒多、执行历史里却一条没有」就露馅了。超过的落到 上限 × 0.7–1.0 之间(不扎堆在同一个数)
TAIL_MS_CAP = 450.0
_DML_LOCK_SHARE = 0.55                     # 增删改组的耗时里行锁等待约占一半多(热点行更新排队)
_APPS_BY_SCHEMA = {"acct": ["trade-svc", "query-svc", "trade-svc", "batch-svc"], "trade": ["order-svc", "trade-svc", "query-svc"],
                   "crm": ["query-svc", "trade-svc", "order-svc"], "pay": ["trade-svc", "order-svc", "query-svc"],
                   "rpt": ["report-svc"], "log": ["trade-svc", "query-svc"], "sys": ["query-svc", "trade-svc", "order-svc"],
                   "prod": ["order-svc", "query-svc", "trade-svc"]}
_TIME_HINT = ("time", "date", "_dt")


def _pick(seq: Sequence[Any], *key: object) -> Any:
    if not seq:
        raise WorldError("tail:内部错误,候选为空(%s)" % (key,))
    return seq[int(noise.unit(*key) * len(seq)) % len(seq)]


def _log_uniform(lo: float, hi: float, *key: object) -> float:
    if lo <= 0:
        return lo + noise.unit(*key) * (hi - lo)
    return math.exp(math.log(lo) + noise.unit(*key) * (math.log(hi) - math.log(lo)))


class _Table:
    def __init__(self, spec: Mapping[str, Any]):
        self.name = str(spec["name"])
        self.schema = self.name.split(".", 1)[0]
        self.cols = [str(c[0]) for c in spec.get("columns") or []]
        self.types = {str(c[0]): str(c[1]).lower() if len(c) > 1 else "" for c in spec.get("columns") or []}
        self.rows = float(spec.get("rows", 0) if not isinstance(spec.get("rows"), (list, dict)) else 1e6)
        idx = [list(i.get("cols") or []) for i in spec.get("indexes") or []]
        self.keys = [c[0] for c in idx if c] or self.cols[:1]
        self.pk = (idx[0][0] if idx and idx[0] else (self.cols[0] if self.cols else "id"))
        self.secondary = [k for k in self.keys if k != self.pk]                 # 二级索引的前导列(范围查询用)
        self.time_col = next((c for c in self.cols if any(h in c for h in _TIME_HINT)), "")

    def group_col(self, *key: object) -> str:
        cands = [c for c in self.cols if c != self.pk and not c.endswith("_id") and not any(h in c for h in _TIME_HINT)
                 and self.types.get(c, "").startswith(("char", "varchar", "smallint"))] or [self.pk]
        return _pick(cands, *key)


def _select_cols(tb: _Table, i: int, seed: str) -> List[str]:
    n = max(1, min(len(tb.cols), 2 + int(noise.unit(seed, "ncol", i) * 4)))
    start = int(noise.unit(seed, "c0", i) * max(1, len(tb.cols)))
    return [tb.cols[(start + k) % len(tb.cols)] for k in range(n)] if tb.cols else ["1"]


def _text(arch: str, tb: _Table, i: int, seed: str) -> Tuple[str, Dict[str, float], float]:
    """(SQL 正文, 对表的单次作用, 每次返回行数)。"""
    cols = ", ".join(_select_cols(tb, i, seed))
    key = _pick(tb.keys, seed, "key", i)
    t = tb.time_col
    if arch == "point":
        return "SELECT %s FROM %s WHERE %s = $1" % (cols, tb.name, key), {"idx_scan": 1, "tup_fetched": 1}, 1.0
    if arch == "exists":
        return "SELECT 1 FROM %s WHERE %s = $1 LIMIT 1" % (tb.name, key), {"idx_scan": 1, "tup_fetched": 1}, 1.0
    if arch == "range":
        lim = _pick([10, 20, 50, 100], seed, "lim", i)
        key = _pick(tb.secondary, seed, "rkey", i) if tb.secondary else ""
        if key and t and t != key:                     # 走二级索引,再按时间过滤排序
            where, order = "%s = $1 AND %s >= $2" % (key, t), t
        elif t and t in tb.keys:                       # 时间列本身有索引
            where, order = "%s >= $1" % t, t
        else:                                          # 只能按主键范围
            where, order = "%s >= $1" % tb.pk, tb.pk
        rows = float(max(3, int(lim * (0.2 + 0.6 * noise.unit(seed, "rr", i)))))
        return ("SELECT %s FROM %s WHERE %s ORDER BY %s DESC LIMIT %d" % (cols, tb.name, where, order, lim),
                {"idx_scan": 1, "tup_fetched": rows * 1.6}, rows)
    if arch == "agg":
        g = tb.group_col(seed, "g", i)
        if t and t in tb.keys:
            where, fetched = "%s >= $1 AND %s < $2" % (t, t), _log_uniform(3000, 60000, seed, "af", i)
        else:
            k2 = _pick(tb.secondary, seed, "akey", i) if tb.secondary else tb.pk
            where, fetched = "%s = $1" % k2, _log_uniform(200, 6000, seed, "af", i)
        rows = float(max(2, int(_log_uniform(3, 80, seed, "ar", i))))
        return ("SELECT %s, count(*) AS cnt FROM %s WHERE %s GROUP BY %s" % (g, tb.name, where, g),
                {"idx_scan": 1, "tup_fetched": float(int(fetched))}, rows)
    if arch == "insert":
        cs = tb.cols[: max(2, min(len(tb.cols), 4 + i % 5))] or ["id"]
        vals = ", ".join("$%d" % (k + 1) for k in range(len(cs)))
        return "INSERT INTO %s (%s) VALUES (%s)" % (tb.name, ", ".join(cs), vals), {"tup_inserted": 1}, 1.0
    if arch == "update":
        cands = [c for c in tb.cols if c not in (tb.pk,)] or tb.cols
        c = _pick(cands, seed, "uc", i)
        tail = ", upd_time = now()" if "upd_time" in tb.cols and c != "upd_time" else ""
        return ("UPDATE %s SET %s = $1%s WHERE %s = $2" % (tb.name, c, tail, tb.pk),
                {"idx_scan": 1, "tup_updated": 1}, 1.0)
    return "DELETE FROM %s WHERE %s = $1" % (tb.name, tb.pk), {"idx_scan": 1, "tup_deleted": 1}, 1.0


def _weights(n: int, total: float, cap: float, seed: str, mult: Sequence[float] = ()) -> List[float]:
    """每条的小时总耗时(秒):长尾分布(乘上各条的类型系数),单条不超过 cap,合计 = total。"""
    raw = [1.0 / (k + 4) ** 0.85 * (0.75 + 0.5 * noise.unit(seed, "w", k)) for k in range(n)]
    order = sorted(range(n), key=lambda k: noise.unit(seed, "perm", k))
    raw = [raw[order[k]] * (mult[k] if mult else 1.0) for k in range(n)]
    out = [total * w / sum(raw) for w in raw]
    for _ in range(30):
        over = sum(max(0.0, v - cap) for v in out)
        if over <= 1e-6:
            break
        free = [k for k, v in enumerate(out) if v < cap]
        base = sum(out[k] for k in free)
        if base <= 0 or sum(cap - out[k] for k in free) < over:
            raise WorldError("tail:条数太少,%d 条每条不超过 %.0f 秒装不下 %.0f 秒" % (n, cap, total))
        out = [min(v, cap) for v in out]
        out = [v + over * v / base if k in free else v for k, v in enumerate(out)]      # 溢出按原比例分给未封顶的
    return out


def _archetype(k: int, seed: str) -> str:
    u, acc = noise.unit(seed, "arch", k), 0.0
    for name, spec in _ARCH.items():
        acc += spec[0]
        if u < acc:
            return name
    return "point"


def _draft(k: int, tables: Sequence[_Table], seed: str) -> Dict[str, Any]:
    arch = _archetype(k, seed)
    writable = [t for t in tables if t.rows > 10000 and t.schema not in ("rpt", "sys", "prod")] or list(tables)
    big = [t for t in tables if t.rows >= 1_000_000] or list(tables)        # 范围 / 汇总只落在大表上
    if arch == "insert":
        pool = writable
    elif arch in ("update", "delete"):
        pool = [t for t in writable if t.schema != "log"] or writable           # 日志表只追加
    elif arch in ("range", "agg"):
        pool = big
    else:
        pool = list(tables)
    tb = _pick(pool, seed, "tb", k)
    text, eff, rows = _text(arch, tb, k, seed)
    _, ms_rng, ratio, hit_rng = _ARCH[arch]
    return {"arch": arch, "table": tb, "text": text, "eff": eff, "rows": rows,
            "ms": _log_uniform(ms_rng[0], ms_rng[1], seed, "ms", k), "ratio": dict(ratio),
            "ms_per_read": _log_uniform(0.35, 0.9, seed, "rd", k), "hits_per_cpu_ms": _log_uniform(hit_rng[0], hit_rng[1], seed, "ht", k)}


def _sql_id(k: int, seed: str, used: set) -> int:
    for j in range(50):
        sid = 1_000_000_000 + int(noise.unit(seed, "id", k, j) * 3_290_000_000)
        if sid not in used:
            used.add(sid)
            return sid
    raise WorldError("tail:生成 SQL 编号冲突太多")


def generate(doc: WorldDoc, existing_ids: Sequence[int]) -> List[Dict[str, Any]]:
    """按 tail 一节生成 sqls 条目(与世界文件里手写的 sqls 写法相同)。"""
    spec = doc.section("tail") or {}
    n = int(spec.get("count", 0))
    if n <= 0:
        return []
    ph = {k: float(v) for k, v in (spec.get("per_hour") or {}).items()}
    if not ph.get("ms") or not ph.get("calls"):
        raise WorldError("tail.per_hour 至少要写 calls 和 ms")
    seed = str(spec.get("seed", "base"))
    names = spec.get("tables")
    skip = set(spec.get("exclude_tables") or [])
    specs = [t for t in doc.section("tables") or []
             if (not names or t.get("name") in names) and t.get("columns") and t.get("name") not in skip]
    if not specs:
        if names:
            raise WorldError("tail.tables 里没有写了 columns 的表")
        return []                                                  # 世界里没有带列定义的表(小测试世界):不生成
    tables = [_Table(t) for t in specs]
    drafts = [_draft(k, tables, seed) for k in range(n)]
    totals = _split_time(drafts, ph, float(spec.get("cap_s", 900)), seed)
    out = _balance(drafts, totals, ph, seed, set(int(x) for x in existing_ids))
    return [_shifted(o, spec.get("shifts") or []) for o in out]


_SHIFT_COMPONENTS = frozenset(COMPONENTS)


def _shifted(sql: Dict[str, Any], shifts: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """按 shifts 给这条长尾 SQL 追加分段(相对第一段乘系数)。"""
    if not shifts:
        return sql
    first = sql["load"][0]
    segs = [first]
    for sh in shifts:
        if "from" not in sh:
            raise WorldError("tail.shifts 的每一项要写 from")
        if not _shift_applies(sql, sh):
            continue
        seg = {"from": sh["from"]}
        scale = dict(sh.get("scale") or {})
        ms = float(first["ms"]) * _ms_factor(scale.pop("ms", None))
        for key, f in scale.items():
            old = float(first.get(key, 0.0))
            seg[key] = round(old * float(f), 4)
            if key in _SHIFT_COMPONENTS:
                ms += seg[key] - old
        seg["ms"] = round(max(ms, 0.01), 4)
        segs.append(seg)
    return {**sql, "load": segs}


def _ms_factor(f: Any) -> float:
    """scale 里的 ms:单次整体乘这个系数,多出来的记在「其余」(排队等 CPU 这类不属于任何分项的时间),分项不变。"""
    if f is None:
        return 1.0
    if float(f) <= 0:
        raise WorldError("tail.shifts 的 scale.ms 要大于 0:%r" % (f,))
    return float(f)


_DML_VERBS = ("INSERT", "UPDATE", "DELETE")


def _shift_applies(sql: Mapping[str, Any], sh: Mapping[str, Any]) -> bool:
    """shifts 一项的过滤:apps 只动这些应用的长尾;dml: true 只动增删改。都不写 = 全部。"""
    apps = sh.get("apps")
    if apps is not None:
        if not isinstance(apps, list) or not apps:
            raise WorldError("tail.shifts 的 apps 要写成应用名列表:%r" % (apps,))
        if sql.get("app") not in {str(a) for a in apps}:
            return False
    if sh.get("dml"):
        return str(sql.get("text", "")).lstrip().upper().startswith(_DML_VERBS)
    return True


def _harmonic_ms(drafts: Sequence[Dict[str, Any]], shape: Sequence[float]) -> float:
    """按组内耗时权重加权的单次耗时调和平均:组耗时 T 折出的次数 = T × 1000 / 它。"""
    calls = sum(w / d["ms"] for w, d in zip(shape, drafts))
    return sum(shape) / calls if calls > 0 else 1.0


def _split_time(drafts: Sequence[Dict[str, Any]], ph: Mapping[str, float], cap: float, seed: str) -> List[float]:
    """先定三组各自的小时耗时,再在组内按长尾分布分到各条(单条不超过 cap):
    增删改组 = 行锁等待合计 / _DML_LOCK_SHARE;快查询组与范围汇总组按「次数合计 = calls」解出来。
    这样各条的单次耗时留在本类型的常见范围里,_balance 里的整体缩放 g 接近 1。"""
    total, calls = ph["ms"], ph["calls"] / 1000.0                  # 秒、千次(秒 / 毫秒 = 千次)
    groups = {g: [k for k, d in enumerate(drafts) if _GROUP[d["arch"]] == g] for g in ("fast", "dml", "heavy")}
    shape = {g: _weights(len(ks), 1.0, float("inf"), seed + ":" + g) if ks else [] for g, ks in groups.items()}
    hm = {g: _harmonic_ms([drafts[k] for k in ks], shape[g]) for g, ks in groups.items()}
    if ph.get("lock_ms"):
        t_dml = min(0.5 * total, ph["lock_ms"] / _DML_LOCK_SHARE)
    else:
        t_dml = total * len(groups["dml"]) / max(1, len(drafts))
    rest, want = total - t_dml, calls - t_dml / hm["dml"]
    inv_f, inv_h = 1.0 / hm["fast"], 1.0 / hm["heavy"]
    t_fast = (want - rest * inv_h) / (inv_f - inv_h) if inv_f > inv_h else rest * 0.1
    t_fast = min(max(t_fast, 0.02 * rest), 0.6 * rest)
    budget = {"fast": t_fast, "dml": t_dml, "heavy": rest - t_fast}
    out = [0.0] * len(drafts)
    for g, ks in groups.items():
        if not ks:
            continue
        for k, v in zip(ks, _weights(len(ks), budget[g], cap, seed + ":" + g)):
            out[k] = v
    return out


def _ipf(rows: List[float], cols: Mapping[str, float], seed_matrix: List[Dict[str, float]]) -> List[Dict[str, float]]:
    """双向配平(迭代比例拟合):每行合计 = rows[k](单条小时耗时),每列合计 = cols[c](分项小时合计)。"""
    m = [dict(r) for r in seed_matrix]
    for c, want in cols.items():
        if want > 0 and sum(r.get(c, 0.0) for r in m) <= 0:
            raise WorldError("tail:分项 %s 有合计 %.0f 秒,但没有哪类 SQL 会产生它" % (c, want / 1000.0))
    for _ in range(300):
        for c, want in cols.items():
            have = sum(r.get(c, 0.0) for r in m)
            f = want / have if have > 0 else 0.0
            m = [{**r, c: r.get(c, 0.0) * f} for r in m]
        m = [{c: v * (rows[k] / sum(r.values())) for c, v in r.items()} if sum(r.values()) > 0 else r for k, r in enumerate(m)]
        err = max(abs(sum(r.get(c, 0.0) for r in m) - want) / max(want, 1.0) for c, want in cols.items())
        if err < 1e-6:
            break
    return m


def _calls(drafts: List[Dict[str, Any]], row_ms: List[float], total: float, seed: str) -> List[float]:
    """每条的小时次数:合计 = total;单次耗时按草稿的 ms 整体缩放,超过 TAIL_MS_CAP 的钉在上限以下,
    差出来的次数由其余各条按比例让出(让出后又超上限的再钉,几轮就稳定)。"""
    pinned: Dict[int, float] = {}
    calls: List[float] = []
    for _ in range(20):
        free = [k for k in range(len(drafts)) if k not in pinned]
        want = [row_ms[k] / drafts[k]["ms"] for k in free]
        g = sum(want) / max(total - sum(pinned.values()), 1.0)                 # 单次耗时整体缩放,让次数合计对上
        calls = [0.0] * len(drafts)
        for k, c in pinned.items():
            calls[k] = c
        over = []
        for k, w in zip(free, want):
            calls[k] = w / g
            if row_ms[k] / calls[k] > TAIL_MS_CAP:
                over.append(k)
        if not over:
            return calls
        for k in over:
            pinned[k] = row_ms[k] / (TAIL_MS_CAP * (0.7 + 0.3 * noise.unit(seed, "cap", k)))
    raise WorldError("tail:单次耗时压不到 %.0f ms 以下(per_hour 的 ms / calls 太大)" % TAIL_MS_CAP)


def _balance(drafts: List[Dict[str, Any]], totals: List[float], ph: Mapping[str, float], seed: str,
             used: set) -> List[Dict[str, Any]]:
    """配平:次数、各分项、块数的合计与 per_hour 一致;单条的小时总耗时保持 _weights 给的值(不超上限)。"""
    row_ms = [tot * 1000.0 for tot in totals]
    calls = _calls(drafts, row_ms, ph["calls"], seed)
    seed_m = [{**{c: rm * d["ratio"].get(c, 0.0) for c in COMPONENTS}, "other": rm * max(0.0, 1.0 - sum(d["ratio"].values()))}
              for rm, d in zip(row_ms, drafts)]
    col = {c: (ph[c] * 1000.0 if c in ph else sum(r[c] for r in seed_m)) for c in COMPONENTS}
    col["other"] = max(0.0, ph["ms"] * 1000.0 - sum(col.values()))
    m = _ipf(row_ms, col, seed_m)
    reads = [m[k]["io_ms"] / cl / d["ms_per_read"] for k, (d, cl) in enumerate(zip(drafts, calls))]
    hits = [m[k]["cpu_ms"] / cl * d["hits_per_cpu_ms"] for k, (d, cl) in enumerate(zip(drafts, calls))]
    rd, ht = sum(r * cl for r, cl in zip(reads, calls)), sum(h * cl for h, cl in zip(hits, calls))
    f_rd = ph.get("blks_read", rd) / rd if rd > 0 else 0.0
    f_ht = ph.get("blks_hit", ht) / ht if ht > 0 else 0.0
    out = []
    for k, (d, cl) in enumerate(zip(drafts, calls)):
        comps = {c: round(m[k][c] / cl, 4) for c in COMPONENTS}
        load = {"from": "start", "rate": round(cl / 3600.0, 4), "ms": max(round(row_ms[k] / cl, 4), 0.01), **comps,
                "blks_read": round(reads[k] * f_rd, 4), "blks_hit": round(hits[k] * f_ht, 3), "rows": d["rows"]}
        if d["arch"] in ("insert", "update", "delete"):
            load["wal_bytes"] = int(_log_uniform(240, 1500, seed, "wal", k))
        out.append({"id": _sql_id(k, seed, used), "text": d["text"], "app": _pick(_APPS_BY_SCHEMA.get(d["table"].schema, ["query-svc"]), seed, "app", k),
                    "tables": {d["table"].name: dict(d["eff"])}, "load": [load], "tail": True})
    return out
