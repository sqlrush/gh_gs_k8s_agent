"""世界 plans 小节:剧本点名的 SQL 在不同时段 / 不同对象状态下的计划。没写的 SQL 一律按代价自动生成(sqlplan_auto)。

  plans:
    - id: 2140558731                 # sqls 的编号;同 id 在本题 world.yaml 里写会覆盖统一环境
      variants:                      # 按顺序取第一个条件成立的;都不成立就自动生成
        - name: by_time
          when:                      # 条件全部可选,写了的都要成立
            from: D0 02:00:41        # 规划时刻 ≥(EXPLAIN 是此刻;执行历史是那次执行的开始;运行态是语句开始)
            until: D0 09:00:00       # 规划时刻 <
            index_exists: [idx_acct_txn_time]
            index_missing: [idx_acct_txn_acct_date]
            analyzed_after: {acct.t_acct_txn: D0 02:00:41}   # 该表最近一次收集 ≥ 这个时刻
            analyzed_before: {acct.t_acct_txn: D0 02:00:41}
            guc: {enable_nestloop: "off"}                    # 按执行这条 SQL 的账号与库看到的参数值(库级 / 用户级覆盖生效)
          tree:                      # 计划树:节点写法见下;也可以改写 text: 一段 EXPLAIN 文本
            node: Limit
            input:
              node: Index Scan
              table: acct.t_acct_txn
              index: idx_acct_txn_time
              backward: true
              cond: [txn_time >= $2]
              filter: [acct_no = $1]
              actual: {removed: 24700000}   # 执行历史里这个节点「Rows Removed by Filter」的量级(可选)
节点:node 取 Seq Scan / Index Scan / Index Only Scan / Bitmap Heap Scan / Nested Loop / Hash Join / Sort / Limit /
Aggregate / HashAggregate / GroupAggregate / Insert / Update / Delete / Result;扫描写 table、alias、index、backward、
cond(索引条件)、filter;连接写 outer、inner、join(Inner / Left / Semi / Anti)、hash_cond、join_filter;
Sort / 分组写 key(["txn_time DESC"]);Limit 写 count(不写取 SQL 的 LIMIT);任何节点都可写 rows、width 覆盖估算值。
代价一律按公式从表、索引、统计信息算出来,所以对象大小或统计信息一变,手写计划的代价也跟着变。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import sqlplan_upper as U
from .sqlplan_nodes import Ctx, IndexChoice, PNode, bitmap_scan, index_scan, make_rel, seq_scan
from .sqlplan_quals import Qual, is_func_rhs, parse_cond
from .sqlplan_stats import analyzed_at, find_table
from . import replay_ext, sqlplan_mode, sqlplan_textparse

_SCAN_KINDS = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan")
_AGG_KINDS = {"Aggregate": "", "HashAggregate": "Hashed", "GroupAggregate": "Sorted"}


class SpecError(ValueError):
    pass


def entries(doc) -> Dict[int, Mapping[str, Any]]:
    out: Dict[int, Mapping[str, Any]] = {}
    for item in doc.section("plans") or []:
        if not isinstance(item, Mapping) or "id" not in item:
            raise SpecError("plans 小节的元素要写 id(sqls 的编号):%r" % (item,))
        out[int(item["id"])] = item
    return out


# ---------------------------------------------------------------- 条件

def _names(val: Any) -> List[str]:
    return [str(v).lower() for v in (val if isinstance(val, (list, tuple)) else [val])]


def _index_alive(st, name: str, t: float) -> bool:
    ix = st.model.catalog.index(name)
    return ix is not None and ix.exists(t)


def holds(st, when: Mapping[str, Any], t: float, gucs: Mapping[str, str], mode: str = "") -> bool:
    doc = st.model.doc
    if "plan_mode" in when and str(when["plan_mode"]).lower() != mode:     # 扩展 generic_plan(sqlplan_mode)
        return False
    if "from" in when and t < doc.at(when["from"]):
        return False
    if "until" in when and t >= doc.at(when["until"]):
        return False
    if any(not _index_alive(st, n, t) for n in _names(when.get("index_exists", []))):
        return False
    if any(_index_alive(st, n, t) for n in _names(when.get("index_missing", []))):
        return False
    for key, after in (("analyzed_after", True), ("analyzed_before", False)):
        for tname, spec in (when.get(key) or {}).items():
            table = find_table(st, str(tname))
            at = analyzed_at(st, table, t) if table is not None else None
            mark = doc.at(spec)
            ok = (at is not None and at >= mark) if after else (at is None or at < mark)
            if not ok:
                return False
    for name, want in (when.get("guc") or {}).items():
        if str(gucs.get(str(name), "")).strip().lower() != str(want).strip().lower():
            return False
    return True


def choose(st, entry: Mapping[str, Any], t: float, gucs: Mapping[str, str], mode: str = "") -> Optional[Mapping[str, Any]]:
    for var in entry.get("variants") or []:
        if holds(st, var.get("when") or {}, t, gucs, mode):
            return var
    return None


def choose_all(st, entry: Mapping[str, Any], t: float, gucs: Mapping[str, str], mode: str = "") -> List[Mapping[str, Any]]:
    """条件成立的全部 variant(按书写顺序);pick: cheapest 时由引擎按代价取最小的(扩展 generic_plan)。"""
    return [var for var in entry.get("variants") or [] if holds(st, var.get("when") or {}, t, gucs, mode)]


# ---------------------------------------------------------------- 建树

def _key_pattern(key: str) -> str:
    if key.startswith("$"):
        return re.escape(key) + r"(?!\d)"                       # $1 不吃掉 $10 的前半
    return r"(?<![\w.'$])" + re.escape(key) + r"(?![\w.'])"     # 常量按整词换:0 不碰 100、'P' 不碰 'PX'


def _subst(text: str, binds: Mapping[str, str]) -> str:
    """一遍替换(换进去的值不再被后面的键扫到)。"""
    if not binds:
        return text
    pattern = "|".join(_key_pattern(k) for k in sorted(binds, key=len, reverse=True))
    return re.sub(pattern, lambda m: binds[m.group(0)], text)


def _quals(raw: Any, alias: str, binds: Mapping[str, str]) -> List[Qual]:
    out = []
    for item in raw or []:
        q = parse_cond(_subst(str(item), binds), alias)
        if q is None:
            raise SpecError("plans 里的条件写法认不出:%r" % (item,))
        out.append(q)
    return out


def _keys(raw: Any) -> List[Tuple[str, str, bool]]:
    out = []
    for item in raw or []:
        parts = str(item).split()
        ref, desc = parts[0], len(parts) > 1 and parts[1].lower() == "desc"
        alias, col = ref.split(".", 1) if "." in ref else ("", ref)
        out.append((alias, col, desc))
    return out


class Builder:
    """按 tree 建计划树:扫描节点用真实的表、索引、统计信息算代价;rows / width 写了就用写的。"""

    def __init__(self, ctx: Ctx, db: str, binds: Mapping[str, str], limit: Optional[int], n_aggs: int, parts_of,
                 needed: Mapping[str, Sequence[str]]):
        self.ctx, self.db, self.binds, self.limit, self.n_aggs, self.parts_of = ctx, db, binds, limit, n_aggs, parts_of
        self.needed = needed
        self.types: Dict[str, Dict[str, str]] = {}

    def build(self, spec: Mapping[str, Any], loop_count: float = 1.0, limit_hint: Optional[float] = None) -> PNode:
        kind = str(spec.get("node", ""))
        if kind in _SCAN_KINDS:
            node = self._scan(spec, kind, loop_count)
        elif kind in ("Nested Loop", "Hash Join"):
            node = self._join(spec, kind)
        elif kind == "Limit":
            count = float(spec.get("count", self.limit or 1))
            node = U.limit_node(self.build(spec["input"], limit_hint=count), count)
        elif kind == "Sort":
            node = U.sort_node(self.ctx, self.build(spec["input"]), _keys(spec.get("key")), limit_hint)
        elif kind in _AGG_KINDS:
            node = self._agg(spec, kind)
        elif kind in ("Insert", "Update", "Delete"):
            child = self.build(spec["input"]) if spec.get("input") else U.result_node(int(spec.get("width", 0)))
            table = self._table(spec)
            node = U.modify_node(kind, table.name, "", child)
        elif kind == "Result":
            node = U.result_node(int(spec.get("width", 0)))
        else:
            raise SpecError("plans 里的节点类型认不出:%r" % (kind,))
        return self._override(node, spec)

    def _override(self, node: PNode, spec: Mapping[str, Any]) -> PNode:
        from dataclasses import replace
        fields: Dict[str, Any] = {}
        if "rows" in spec:
            rows = spec["rows"]
            if isinstance(rows, Mapping):      # 按计划方式分开写(扩展 generic_plan;载入时已校验)
                rows = sqlplan_mode.rows_override(rows, self.ctx.plan_mode)
            if rows is not None:
                fields["rows"] = float(rows)
        if "width" in spec:
            fields["width"] = int(spec["width"])
        if spec.get("actual"):
            fields["actual"] = node.actual + tuple((str(k), v) for k, v in dict(spec["actual"]).items())
        return replace(node, **fields) if fields else node

    def _rows(self, spec: Mapping[str, Any], default: float) -> float:
        """连接 / 分组节点的估算行数:写了用写的(映射按计划方式取,没写到的方式用 default)。"""
        if "rows" not in spec:
            return float(default)
        raw = spec["rows"]
        val = sqlplan_mode.rows_override(raw, self.ctx.plan_mode) if isinstance(raw, Mapping) else float(raw)
        return float(default) if val is None else val

    def _table(self, spec: Mapping[str, Any]):
        table = find_table(self.ctx.st, str(spec.get("table", "")), self.db)
        if table is None:
            raise SpecError("plans 里的表不在 tables 一节:%r" % (spec.get("table"),))
        return table

    def _scan(self, spec: Mapping[str, Any], kind: str, loop_count: float) -> PNode:
        table = self._table(spec)
        alias = str(spec.get("alias", table.name))
        cond, filt = self._funcs(_quals(spec.get("cond"), alias, self.binds)), \
            self._funcs(_quals(spec.get("filter"), alias, self.binds))
        restrict = [q for q in cond + filt if not q.is_join]
        default = [c for c, _t in table.columns]
        needed = self.needed[alias] if alias in self.needed else self.needed.get(table.name, default)
        rel = make_rel(self.ctx, table, alias, restrict, needed, self.parts_of(table))
        self.types[alias] = rel.types
        if kind == "Seq Scan":
            return seq_scan(self.ctx, rel)
        index = self.ctx.st.model.catalog.index(str(spec.get("index", "")))
        if index is None:
            raise SpecError("plans 里的索引不在 tables 一节:%r" % (spec.get("index"),))
        choice = IndexChoice(index, tuple(cond), tuple(q for q in cond if q.op != "<>"), tuple(filt), 0)
        if kind == "Bitmap Heap Scan":
            return bitmap_scan(self.ctx, rel, choice)
        return index_scan(self.ctx, rel, choice, backward=bool(spec.get("backward")), loop_count=loop_count,
                          peer_types=self.types)

    def _funcs(self, quals: List[Qual]) -> List[Qual]:
        """扩展 plan_cond_funcs:右侧是函数调用的条件标上 func(选择率不看取值、逐行调用计代价、按函数写法渲染)。"""
        if not replay_ext.on(self.ctx.st, "plan_cond_funcs"):
            return quals
        return [replace(q, func=True) if not q.is_join and is_func_rhs(q.rhs) else q for q in quals]

    def _join(self, spec: Mapping[str, Any], kind: str) -> PNode:
        outer = self.build(spec["outer"])
        inner = self.build(spec["inner"], loop_count=max(outer.rows, 1.0) if kind == "Nested Loop" else 1.0)
        jtype = str(spec.get("join", "Inner"))
        rows = self._rows(spec, max(outer.rows, inner.rows))
        width = outer.width + inner.width
        if kind == "Nested Loop":
            jf = " AND ".join(str(x) for x in spec.get("join_filter") or [])
            return U.nest_loop(self.ctx, outer, inner, rows, width, jtype, ("(%s)" % jf) if jf else "")
        quals = _quals(spec.get("hash_cond"), "", self.binds)
        outer_aliases = [a for a in self.types if a != str(spec["inner"].get("alias", ""))]
        cond = U.join_cond(self.ctx, quals, self.types, outer_aliases) if quals else ""
        return U.hash_join(self.ctx, outer, inner, rows, width, cond, max(len(quals), 1), inner.rows, jtype)

    def _agg(self, spec: Mapping[str, Any], kind: str) -> PNode:
        child = self.build(spec["input"])
        keys = [(a, c) for a, c, _d in _keys(spec.get("key"))]
        groups = self._rows(spec, max(1.0, child.rows / 10.0))
        width = int(spec.get("width", 8 * (len(keys) + max(self.n_aggs, 1))))
        return U.agg_node(self.ctx, child, keys, self.n_aggs, groups, width, _AGG_KINDS[kind] or "")


def build_variant(ctx: Ctx, var: Mapping[str, Any], db: str, binds: Mapping[str, str], limit: Optional[int],
                  n_aggs: int, parts_of, needed: Mapping[str, Sequence[str]]) -> Optional[PNode]:
    if var.get("text"):
        return sqlplan_textparse.parse(_subst(str(var["text"]), binds))
    tree = var.get("tree")
    if not isinstance(tree, Mapping):
        raise SpecError("plans 的 variant 要写 tree 或 text:%r" % (var.get("name"),))
    return Builder(ctx, db, binds, limit, n_aggs, parts_of, needed).build(tree)
