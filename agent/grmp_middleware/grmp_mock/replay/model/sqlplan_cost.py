"""优化器代价公式(PostgreSQL 9.2 / openGauss 的 costsize.c 与 selfuncs.c 的 genericcostestimate / btcostestimate)。

按基线录像逐项核过(customers 5000 行 / orders 20 万行那组计划,代价到小数点后两位都对得上):
  - 顺序扫描:块数 × seq_page_cost + 行数 × (cpu_tuple_cost + 过滤条件代价)。
  - btree 索引:取 ceil(索引项数 × 索引块数 / 索引行数) 个叶子块,每块 random_page_cost;每个索引项
    cpu_index_tuple_cost + 每个索引条件一个 cpu_operator_cost;另加下降代价 (树高 + 1) × 50 × cpu_operator_cost,
    只进总代价、不进启动代价(openGauss 的口径,与 PostgreSQL 9.3 以后不同;按录像反推,待核实)。
  - 回表:Mackert-Lohman 估块数,按相关度平方在「全随机」与「顺序」之间插值。
  - 位图扫描:每取一行加 0.1 × cpu_operator_cost 的位图维护代价;回表每块代价随取块比例从 random 降到 seq。
  - 排序:比较代价 2 × cpu_operator_cost;带 LIMIT 且行数超过两倍时按有界堆排序;超 work_mem 走外排。
  - 聚合、嵌套循环、哈希连接、LIMIT 同 9.2。
所有函数都是纯函数:入参是数,出参是新的 Cost,不改任何东西。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping, Optional

DISABLE_COST = 1.0e10
BLCKSZ = 8192
HEAP_TUPLE_HEADER = 24          # MAXALIGN(SizeofHeapTupleHeader)
HJ_TUPLE_OVERHEAD = 16 + 16     # HJTUPLE_OVERHEAD + MAXALIGN(MinimalTupleData)
NTUP_PER_BUCKET = 10


@dataclass(frozen=True)
class CostParams:
    seq_page: float = 1.0
    random_page: float = 4.0
    cpu_tuple: float = 0.01
    cpu_index_tuple: float = 0.005
    cpu_operator: float = 0.0025
    cache_pages: float = 16384.0          # effective_cache_size(8 KB 页)
    work_mem_kb: float = 65536.0
    total_pages: float = 1.0              # 本查询涉及的表块数之和(root->total_table_pages)
    disabled: frozenset = frozenset()     # 被 enable_* 关掉的路径:seqscan / indexscan / bitmapscan / nestloop / hashjoin / sort …


@dataclass(frozen=True)
class Cost:
    startup: float
    total: float


def _num(raw: Optional[str], default: float) -> float:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


_ENABLE_KEYS = ("seqscan", "indexscan", "bitmapscan", "indexonlyscan", "nestloop", "hashjoin", "mergejoin", "sort",
                "hashagg", "material")


def params_from(settings: Mapping[str, str]) -> CostParams:
    """按参数现值(名字 → 文本)取代价常数;没写的按内核默认值。"""
    get = settings.get
    off = frozenset(k for k in _ENABLE_KEYS if str(get("enable_" + k, "on")).strip().lower() in ("off", "false", "0"))
    return CostParams(seq_page=_num(get("seq_page_cost"), 1.0), random_page=_num(get("random_page_cost"), 4.0),
                      cpu_tuple=_num(get("cpu_tuple_cost"), 0.01), cpu_index_tuple=_num(get("cpu_index_tuple_cost"), 0.005),
                      cpu_operator=_num(get("cpu_operator_cost"), 0.0025),
                      cache_pages=_num(get("effective_cache_size"), 16384.0), work_mem_kb=_num(get("work_mem"), 65536.0),
                      disabled=off)


def clamp_rows(n: float) -> float:
    """clamp_row_est:不足 1 行按 1 行,其余取整。"""
    return 1.0 if n <= 1.0 else float(round(n))


def penalty(cp: CostParams, kind: str) -> float:
    return DISABLE_COST if kind in cp.disabled else 0.0


def relation_bytes(tuples: float, width: float) -> float:
    return tuples * (8 * math.ceil(width / 8.0) + HEAP_TUPLE_HEADER)


def page_size(tuples: float, width: float) -> float:
    return math.ceil(relation_bytes(tuples, width) / BLCKSZ)


# ---------------------------------------------------------------- 扫描

def seq_scan(cp: CostParams, pages: float, tuples: float, qual_per_tuple: float) -> Cost:
    run = cp.seq_page * pages + (cp.cpu_tuple + qual_per_tuple) * tuples
    return Cost(penalty(cp, "seqscan"), penalty(cp, "seqscan") + run)


def pages_fetched(cp: CostParams, n_tuples: float, pages: float, index_pages: float) -> float:
    """index_pages_fetched(Mackert-Lohman):取 n_tuples 行要读多少个不同的块(考虑缓存)。"""
    t = max(pages, 1.0)
    total = max(cp.total_pages + index_pages, 1.0)
    b = max(math.ceil(cp.cache_pages * t / total), 1.0)
    if t <= b:
        pf = (2.0 * t * n_tuples) / (2.0 * t + n_tuples)
        return t if pf >= t else math.ceil(pf)
    lim = (2.0 * t * b) / (2.0 * t - b)
    pf = (2.0 * t * n_tuples) / (2.0 * t + n_tuples) if n_tuples <= lim else b + (n_tuples - lim) * (t - b) / t
    return math.ceil(pf)


def btree(cp: CostParams, idx_pages: float, idx_tuples: float, boundary_sel: float, n_quals: int, height: int,
          loop_count: float = 1.0) -> "tuple[Cost, float]":
    """btree 索引本身的代价(btcostestimate + genericcostestimate)。返回 (代价, 读到的索引项数)。"""
    n = min(float(round(boundary_sel * idx_tuples)), idx_tuples)
    n = max(n, 1.0)
    npages = math.ceil(n * idx_pages / idx_tuples) if idx_pages > 1 and idx_tuples > 1 else 1.0
    if loop_count > 1:
        io = pages_fetched(cp, n * loop_count, idx_pages, idx_pages) * cp.random_page / loop_count
    else:
        io = npages * cp.random_page
    total = io + n * (cp.cpu_index_tuple + cp.cpu_operator * n_quals) + (height + 1) * 50.0 * cp.cpu_operator
    return Cost(0.0, total), n


def index_scan(cp: CostParams, rel_pages: float, rel_tuples: float, idx: Cost, idx_pages: float, index_sel: float,
               correlation: float, qual_per_tuple: float, loop_count: float = 1.0, visible_frac: float = 0.0) -> Cost:
    """cost_index:索引代价 + 回表 IO(按相关度平方插值)+ 每行 CPU。visible_frac > 0 表示只读索引扫描。"""
    fetched = clamp_rows(index_sel * rel_tuples)
    sel_pages = math.ceil(index_sel * rel_pages)
    if loop_count > 1:
        max_io = pages_fetched(cp, fetched * loop_count, rel_pages, idx_pages) * cp.random_page / loop_count
        min_io = pages_fetched(cp, sel_pages * loop_count, rel_pages, idx_pages) * cp.random_page / loop_count
    else:
        max_io = pages_fetched(cp, fetched, rel_pages, idx_pages) * cp.random_page
        min_io = (cp.random_page + max(sel_pages - 1, 0) * cp.seq_page) if sel_pages > 0 else 0.0
    max_io, min_io = max_io * (1.0 - visible_frac), min_io * (1.0 - visible_frac)
    csq = correlation * correlation
    run = max_io + csq * (min_io - max_io) + (cp.cpu_tuple + qual_per_tuple) * fetched
    pen = penalty(cp, "indexonlyscan" if visible_frac > 0 else "indexscan")
    return Cost(idx.startup + pen, idx.total + run + pen)


def bitmap_heap(cp: CostParams, rel_pages: float, rel_tuples: float, idx_total: float, index_sel: float,
                qual_per_tuple: float) -> Cost:
    """cost_bitmap_heap_scan(单次):启动代价 = 位图索引扫描总代价 + 位图维护;回表按取块比例定每块代价。"""
    fetched = clamp_rows(index_sel * rel_tuples)
    startup = idx_total + 0.1 * cp.cpu_operator * fetched + penalty(cp, "bitmapscan")
    t = max(rel_pages, 1.0)
    pf = (2.0 * t * fetched) / (2.0 * t + fetched)
    pf = t if pf >= t else math.ceil(pf)
    per_page = cp.random_page - (cp.random_page - cp.seq_page) * math.sqrt(pf / t) if pf >= 2.0 else cp.random_page
    run = pf * per_page + (cp.cpu_tuple + qual_per_tuple) * fetched
    return Cost(startup, startup + run)


# ---------------------------------------------------------------- 排序、LIMIT、聚合

def _merge_order(mem_bytes: float) -> float:
    return max(6.0, mem_bytes / (35.0 * BLCKSZ))


def sort(cp: CostParams, child: Cost, tuples: float, width: float, limit: Optional[float] = None) -> Cost:
    cmp_cost = 2.0 * cp.cpu_operator
    n = max(tuples, 2.0)
    in_bytes = relation_bytes(n, width)
    bounded = limit is not None and 0 < limit < n
    out_bytes = relation_bytes(limit, width) if bounded else in_bytes
    mem = cp.work_mem_kb * 1024.0
    startup = child.total + penalty(cp, "sort")
    if out_bytes > mem:
        npages = math.ceil(in_bytes / BLCKSZ)
        nruns = (in_bytes / mem) * 0.5
        order = _merge_order(mem)
        log_runs = math.ceil(math.log(nruns) / math.log(order)) if nruns > order else 1.0
        startup += cmp_cost * n * math.log2(n) + 2.0 * npages * log_runs * (cp.seq_page * 0.75 + cp.random_page * 0.25)
    elif bounded and (n > 2 * limit or in_bytes > mem):
        startup += cmp_cost * n * math.log2(2.0 * limit)
    else:
        startup += cmp_cost * n * math.log2(n)
    return Cost(startup, startup + cp.cpu_operator * n)


def sort_spills(cp: CostParams, tuples: float, width: float, limit: Optional[float] = None) -> bool:
    bounded = limit is not None and 0 < limit < tuples
    return relation_bytes(limit if bounded else max(tuples, 2.0), width) > cp.work_mem_kb * 1024.0


def limit(child: Cost, child_rows: float, count: float, offset: float = 0.0) -> Cost:
    rows = max(child_rows, 1.0)
    startup = child.startup + (child.total - child.startup) * min(offset, rows) / rows
    take = min(count + offset, rows)
    return Cost(startup, child.startup + (child.total - child.startup) * take / rows)


def agg_plain(cp: CostParams, child: Cost, rows_in: float, n_aggs: int) -> Cost:
    startup = child.total + cp.cpu_operator * n_aggs * rows_in
    return Cost(startup, startup + cp.cpu_tuple)


def agg_hashed(cp: CostParams, child: Cost, rows_in: float, n_keys: int, n_aggs: int, groups: float) -> Cost:
    startup = child.total + cp.cpu_operator * n_keys * rows_in + cp.cpu_operator * n_aggs * rows_in
    startup += penalty(cp, "hashagg")
    return Cost(startup, startup + cp.cpu_tuple * groups)


def agg_sorted(cp: CostParams, child: Cost, rows_in: float, n_keys: int, n_aggs: int, groups: float) -> Cost:
    total = child.total + cp.cpu_operator * (n_keys + n_aggs) * rows_in + cp.cpu_tuple * groups
    return Cost(child.startup, total)


# ---------------------------------------------------------------- 连接

def nestloop(cp: CostParams, outer: Cost, outer_rows: float, inner: Cost, inner_rows: float,
             qual_per_tuple: float = 0.0) -> Cost:
    """initial/final_cost_nestloop:内层每个外层行重扫一次(参数化索引扫描的代价已按 loop_count 摊过)。"""
    startup = outer.startup + inner.startup + penalty(cp, "nestloop")
    run = (outer.total - outer.startup) + max(outer_rows, 1.0) * (inner.total - inner.startup)
    run += max(outer_rows - 1.0, 0.0) * inner.startup
    run += (cp.cpu_tuple + qual_per_tuple) * outer_rows * inner_rows
    return Cost(startup, startup + run)


def hash_batches(cp: CostParams, inner_rows: float, inner_width: float) -> "tuple[int, int]":
    """ExecChooseHashTableSize 的近似:返回 (桶数, 批数)。"""
    tupsize = HJ_TUPLE_OVERHEAD + 8 * math.ceil(inner_width / 8.0)
    inner_bytes = max(inner_rows, 1.0) * tupsize
    mem = cp.work_mem_kb * 1024.0
    batches = 1
    if inner_bytes > mem:
        batches = 2 ** int(math.ceil(math.log2(inner_bytes / mem)))
    per_batch = max(inner_rows / batches, 1.0)
    buckets = 2 ** int(math.ceil(math.log2(max(per_batch / NTUP_PER_BUCKET, 1024.0))))
    return buckets, batches


def hashjoin(cp: CostParams, outer: Cost, outer_rows: float, outer_width: float, inner: Cost, inner_rows: float,
             inner_width: float, n_clauses: int, bucket_frac: float, out_rows: float) -> Cost:
    startup = outer.startup + inner.total + (cp.cpu_operator * n_clauses + cp.cpu_tuple) * inner_rows
    startup += penalty(cp, "hashjoin")
    run = (outer.total - outer.startup) + cp.cpu_operator * n_clauses * outer_rows
    _buckets, batches = hash_batches(cp, inner_rows, inner_width)
    if batches > 1:
        inner_pages, outer_pages = page_size(inner_rows, inner_width), page_size(outer_rows, outer_width)
        startup += cp.seq_page * inner_pages
        run += cp.seq_page * (inner_pages + 2.0 * outer_pages)
    run += cp.cpu_operator * n_clauses * outer_rows * clamp_rows(inner_rows * bucket_frac) * 0.5
    run += cp.cpu_tuple * out_rows
    return Cost(startup, startup + run)
