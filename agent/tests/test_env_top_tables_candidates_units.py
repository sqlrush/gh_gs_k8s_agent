"""env.top_tables 的候选集必须带一批「按实际总大小」取的表(1.6.1)。

最终 SELECT 按 pg_total_relation_size(含 TOAST 与索引)排序取前 limit,原先候选只按本体页数、估算行数粗筛前
GREATEST(limit*3, 50) 张:大字段(TOAST)或索引占大头、本体很小的表永远进不了候选 —— 日志表本体排第 87、limit 20 时
候选只有前 60,「最大的表」里就没有它。relpages 是统计估值,只插入的表 TOAST 子表可能从没 VACUUM、relpages 一直是 0,
靠它补不可靠。这里锁住:候选集里有一批按 pg_total_relation_size(oid) 排序、不加筛选、条数不少于 limit 的表,
且与最终排序是同一个量 —— 免得以后又改回只按估值粗筛。
"""
import pathlib
import re
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.grmp.script import load_script  # noqa: E402

_SQL = load_script(_AGENT / "scripts" / "registry" / "env" / "top_tables.yaml").script_content

_BY_TOTAL = re.compile(r"\bORDER\s+BY\s+(?:COALESCE\s*\(\s*)?pg_total_relation_size\s*\(\s*oid\s*\)", re.I)
# LIMIT {{limit}} 或 LIMIT GREATEST({{limit}} * N, M):条数不少于最终要的 limit
_ENOUGH = re.compile(r"\bLIMIT\s+(?:\{\{limit\}\}|GREATEST\s*\(\s*\{\{limit\}\}\s*\*\s*[1-9]\d*\s*,\s*\d+\s*\))", re.I)


def _close_of(sql: str, open_at: int) -> int:
    depth = 0
    for j in range(open_at, len(sql)):
        if sql[j] == "(":
            depth += 1
        elif sql[j] == ")":
            depth -= 1
            if depth == 0:
                return j
    raise AssertionError("括号不配对")


def _cte(sql: str, name: str) -> str:
    m = re.search(r"\b%s\s+AS\s*\(" % name, sql, re.I)
    assert m, "找不到 CTE %s" % name
    return sql[m.end():_close_of(sql, m.end() - 1)]


def _branches(body: str):
    """按最外层 UNION 切开,去掉每段外面那层括号。"""
    cuts, depth, last = [], 0, 0
    for m in re.finditer(r"[()]|\bUNION\b", body, re.I):
        if m.group(0) == "(":
            depth += 1
        elif m.group(0) == ")":
            depth -= 1
        elif depth == 0:
            cuts.append(body[last:m.start()])
            last = m.end()
    cuts.append(body[last:])
    out = []
    for part in (c.strip() for c in cuts):
        if part.startswith("(") and _close_of(part, 0) == len(part) - 1:
            part = part[1:-1].strip()
        out.append(part)
    return out


def size_branch_problems(sql: str):
    """候选集里没有「按实际总大小、取自全部 base、不加筛选、条数不少于 limit」的那一批时,返回问题说明。"""
    by_total = [b for b in _branches(_cte(sql, "candidates")) if _BY_TOTAL.search(b)]
    if not by_total:
        return ["候选集里没有按 pg_total_relation_size(oid) 排序的那一批"]
    ok = [b for b in by_total
          if re.search(r"\bFROM\s+base\b", b, re.I) and not re.search(r"\bWHERE\b", b, re.I) and _ENOUGH.search(b)]
    return [] if ok else ["按实际总大小的那一批加了筛选条件、不是取自 base,或条数少于 limit:%s" % " | ".join(by_total)]


def test_candidates_include_a_batch_ranked_by_actual_total_size():
    assert size_branch_problems(_SQL) == []


def test_the_final_ranking_uses_the_same_measure_as_that_batch():
    """候选那一批与最终排序同为 pg_total_relation_size:最终的前 limit 张必在那一批里。"""
    final = _SQL[_SQL.index(_cte(_SQL, "cand")):]
    assert re.search(r"pg_total_relation_size\s*\(\s*cand\.oid\s*\)\s*::\s*bigint\s+AS\s+total_bytes", final, re.I)
    assert re.search(r"ORDER\s+BY\s+total_bytes\s+DESC\s+LIMIT\s+\{\{limit\}\}\s*;?\s*$", final, re.I)


# 1.6.0 的候选集:只按本体页数 / 估算行数粗筛,外加未 VACUUM 的分区表 —— 守卫要能认出它少了按实际总大小的那一批
_OLD = """WITH base AS (SELECT 1),
candidates AS (
    (SELECT oid FROM base
      ORDER BY GREATEST(relpages * 8192, COALESCE(est_rows, 0) * 128, stat_tups * 128) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))
    UNION
    (SELECT oid FROM base WHERE parttype IN ('p', 's') AND relpages = 0
      ORDER BY GREATEST(COALESCE(est_rows, 0), stat_tups) DESC, oid DESC
      LIMIT GREATEST({{limit}} * 3, 50))%s
),
cand AS (SELECT 1)
SELECT 1"""


@pytest.mark.parametrize("extra", [
    "",                                                                            # 1.6.0 原样
    "\n    UNION\n    (SELECT oid FROM base WHERE parttype IN ('p', 's')\n"
    "      ORDER BY pg_total_relation_size(oid) DESC, oid DESC LIMIT GREATEST({{limit}} * 3, 50))",   # 只看分区表
    "\n    UNION\n    (SELECT oid FROM base\n"
    "      ORDER BY pg_total_relation_size(oid) DESC, oid DESC LIMIT 10)",       # 条数写死,可能少于 limit
], ids=["v160", "partitions-only", "fixed-limit"])
def test_the_guard_itself_can_fail(extra):
    assert size_branch_problems(_OLD % extra)


def test_the_guard_accepts_the_size_batch_with_or_without_coalesce():
    for order in ("pg_total_relation_size(oid)", "COALESCE(pg_total_relation_size(oid), 0)"):
        extra = "\n    UNION\n    (SELECT oid FROM base\n      ORDER BY %s DESC, oid DESC\n      LIMIT {{limit}})" % order
        assert size_branch_problems(_OLD % extra) == [], order
