"""为 memanalyze 生成**按实例定制**的 registry 脚本。

memanalyze 与其他 skill 不同：它的 SQL 正文取决于目标实例有哪些视图、
每个视图有哪些列 —— 探测到什么就查什么，缺的列补 NULL。

    instance     gs_total_memory_detail / pv_total_memory_detail / dbe_perf...
    session_ctx  gs_session_memory_detail / pv_session_memory_detail
    ...共 11 个槽位，各有 1~3 个候选视图

固定白名单覆盖不了这种形态：同一条逻辑查询在不同实例上是不同的 SQL。

解法是把「脚本名」和「脚本正文」分开：
  · 脚本名固定（memanalyze.instance 等），skill 代码按名字调用，不感知实例差异
  · 脚本正文按目标实例生成 —— 交付时对行方实例跑一次本工具，
    产出的 YAML 与 DML 才是那套环境专用的

用法：
    python3 -m grmp_middleware.grmp_gen_memanalyze --conn og
    python3 -m grmp_middleware.grmp_gen_memanalyze --conn og --out scripts/registry/memanalyze

⚠️ 换一套实例就要重新生成。拿 A 实例生成的脚本去 B 实例跑，
   轻则报列不存在（会被降级逻辑接住），重则查到语义不同的列。

各脚本的 SQL 由下面的纯函数 sql_*(ViewInfo) 拼出来,不连库;tests/test_memanalyze_opclass_units.py 拿仓库里
YAML 头部记的列清单重算一遍,与 YAML 正文逐字核对 —— 手工改了 YAML 或改了这里没重新生成,那里就红。
"""
from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

_SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / \
    "skills" / "gaussdb-memanalyze" / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import common  # noqa: E402
import probe  # noqa: E402

DEFAULT_OUT = "scripts/registry/memanalyze"

# 与 collectors.py / wlm.py / opsnap.py / opinfer.py 里读的列保持一致
INSTANCE_COLS = ("memorytype", "memorymbytes")
CTX_COLS = ("contextname", "totalsize", "freesize", "usedsize")
SESS_COLS = ("sessid", "init_mem", "used_mem", "peak_mem")
# unique_sql_id:2026-12-01 v1.5.5 加,L5 按会话拆内存上下文时写「会话在跑 unique_sql_id X」,好交给 SQL 调优 / 执行计划
ACT_COLS = ("sessionid", "pid", "usename", "application_name", "state", "query", "unique_sql_id")
SQL_COLS = ("queryid", "query", "start_time", "duration", "estimate_memory",
            "used_memory", "max_peak_memory", "average_peak_memory", "spill_info")
OP_COLS = ("queryid", "plan_node_id", "plan_node_name", "duration",
           "estimate_memory", "memory_used", "max_peak_memory",
           "average_peak_memory", "spill_size", "warning")
# 2026-12-01 v1.5.5 新增两条(L5 不依赖 resource_track_level):按会话拆内存上下文 / SQL 的排序与哈希连接统计
SESS_CTX_COLS = ("sessid", "sesstype", "contextname", "parent", "totalsize", "usedsize")
STMT_TEXT_COLS = ("unique_sql_id", "user_name", "query")
STMT_NUM_COLS = ("n_calls", "sort_count", "sort_mem_used", "sort_spill_size",
                 "hash_count", "hash_mem_used", "hash_spill_size")

LIMIT_PARAM = (("limit", "INTEGER", "返回条数上限"),)
SESS_CTX_PARAMS = (("per_session", "INTEGER", "每个会话取最大的几个内存上下文"),
                   ("limit", "INTEGER", "返回条数上限（会话数 × 每个会话的上下文数）"))

HEADER = """\
# ⚠️ 本文件由内存分析脚本生成器 grmp_gen_memanalyze.py 生成，请勿手工编辑。
#
# memanalyze 的 SQL 正文取决于目标实例有哪些视图、每个视图有哪些列 ——
# 探测到什么就查什么，缺的列补 NULL。固定白名单覆盖不了这种形态，
# 所以脚本名固定、正文按实例生成。
#
# 生成依据（来自实例 %s）：
#   视图  %s
#   列    %s
#
# ⚠️ 换一套实例必须重新生成。
"""


# ---- 各脚本的 SQL(纯函数) -------------------------------------------------------------------------
def sql_instance(vi) -> str:
    return "SELECT %s FROM %s;" % (probe.columns_expr(vi, INSTANCE_COLS), vi.name)


def sql_context(vi) -> str:
    return ("SELECT contextname, sum(totalsize) AS totalsize,\n"
            "       sum(freesize) AS freesize, sum(usedsize) AS usedsize\n"
            "FROM (SELECT %s FROM %s) t\n"
            "GROUP BY contextname ORDER BY 4 DESC NULLS LAST\n"
            "LIMIT {{limit}};" % (probe.columns_expr(vi, CTX_COLS), vi.name))


def sql_session(vi) -> str:
    return ("SELECT %s FROM %s\n"
            "ORDER BY %s DESC NULLS LAST LIMIT {{limit}};"
            % (probe.columns_expr(vi, SESS_COLS), vi.name,
               "peak_mem" if probe.has_col(vi, "peak_mem") else "used_mem"))


def sql_activity(vi) -> str:
    return "SELECT %s FROM %s;" % (probe.columns_expr(vi, ACT_COLS), vi.name)


def sql_wlm(vi, cols) -> str:
    return "SELECT %s FROM %s%s LIMIT {{limit}};" % (probe.columns_expr(vi, cols), vi.name, _order_by(vi))


def sql_session_ctx_top(vi) -> str:
    """内存最高的会话各自最大的几个上下文(2026-12-01 v1.5.5)。

    视图只扫一次:库内按会话汇总(窗口函数),结果只有 会话数 × 每会话上下文数 行 —— 现场 5000 连接,
    不能把几十万行上下文明细搬出库。按 totalsize 排:动态内存记的是分配量;GaussDB 的 TempSmallContextGroup
    一行的 usedsize 是个数不是字节(官方文档)。sessid 并列时按 sessid 排,同一会话的行挨在一起。"""
    return ("SELECT sessid, sesstype, contextname, parent, totalsize, usedsize, sess_total\n"
            "FROM (SELECT sessid, sesstype, contextname, parent, totalsize, usedsize,\n"
            "             sum(totalsize) OVER (PARTITION BY sessid) AS sess_total,\n"
            "             row_number() OVER (PARTITION BY sessid ORDER BY totalsize DESC) AS rn\n"
            "        FROM (SELECT %s FROM %s) d) t\n"
            "WHERE rn <= {{per_session}}\n"
            "ORDER BY sess_total DESC, sessid, totalsize DESC\n"
            "LIMIT {{limit}};" % (probe.columns_expr(vi, SESS_CTX_COLS), vi.name))


def _num_cols(vi, wanted) -> str:
    """数值列:缺的补 0 —— 补 NULL 时子查询里是 unknown/text 类型,外层 sum / 加法会报类型不匹配。"""
    return ", ".join(w if probe.has_col(vi, w) else "0 AS %s" % w for w in wanted)


def sql_sort_hash(vi) -> str:
    """归一化 SQL 的排序 / 哈希连接统计(2026-12-01 v1.5.5)。单位 KB;按平均每次执行的「内存 + 落盘」排:
    og5 实测落盘的大排序 sort_mem_used 记 0、只有 sort_spill_size。同一 unique_sql_id 按用户分行,先合并(同 topsql)。"""
    return ("SELECT unique_sql_id::text AS unique_sql_id, user_name, n_calls,\n"
            "       sort_count, sort_mem_used, sort_spill_size,\n"
            "       hash_count, hash_mem_used, hash_spill_size,\n"
            "       substr(query, 1, 300) AS query\n"
            "  FROM (SELECT unique_sql_id,\n"
            "               max(query) AS query,\n"
            "               sum(n_calls) AS n_calls,\n"
            "               sum(COALESCE(sort_count, 0)) AS sort_count,\n"
            "               sum(COALESCE(sort_mem_used, 0)) AS sort_mem_used,\n"
            "               sum(COALESCE(sort_spill_size, 0)) AS sort_spill_size,\n"
            "               sum(COALESCE(hash_count, 0)) AS hash_count,\n"
            "               sum(COALESCE(hash_mem_used, 0)) AS hash_mem_used,\n"
            "               sum(COALESCE(hash_spill_size, 0)) AS hash_spill_size,\n"
            "               CASE WHEN count(DISTINCT user_name) = 1 THEN max(user_name) END AS user_name\n"
            "          FROM (SELECT %s, %s FROM %s) s\n"
            "         GROUP BY unique_sql_id) t\n"
            " WHERE sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size > 0\n"
            " ORDER BY (sort_mem_used + hash_mem_used + sort_spill_size + hash_spill_size)::numeric"
            " / GREATEST(n_calls, 1) DESC\n"
            " LIMIT {{limit}};" % (probe.columns_expr(vi, STMT_TEXT_COLS), _num_cols(vi, STMT_NUM_COLS), vi.name))


# (文件名, 脚本名, 说明, 槽位, SQL 构造, 参数)。上下文槽位在实例上二选一,见 _context_slot
SPECS = (
    ("instance.yaml", "memanalyze.instance", "实例级内存分布", "instance", sql_instance, ()),
    ("context.yaml", "memanalyze.context", "内存上下文占用 Top N", None, sql_context, LIMIT_PARAM),
    ("session.yaml", "memanalyze.session", "会话级内存 Top N", "session_mem", sql_session, LIMIT_PARAM),
    ("activity.yaml", "memanalyze.activity", "会话在跑什么（用于关联）", "activity", sql_activity, ()),
    ("wlm_sql.yaml", "memanalyze.wlm_sql", "SQL 级资源跟踪（实时）", "wlm_session",
     lambda vi: sql_wlm(vi, SQL_COLS), LIMIT_PARAM),
    ("wlm_sql_hist.yaml", "memanalyze.wlm_sql_hist", "SQL 级资源跟踪（历史）", "wlm_session_hist",
     lambda vi: sql_wlm(vi, SQL_COLS), LIMIT_PARAM),
    ("wlm_operator.yaml", "memanalyze.wlm_operator", "算子级资源跟踪（实时）", "wlm_operator",
     lambda vi: sql_wlm(vi, OP_COLS), LIMIT_PARAM),
    ("wlm_operator_hist.yaml", "memanalyze.wlm_operator_hist", "算子级资源跟踪（历史）", "wlm_operator_hist",
     lambda vi: sql_wlm(vi, OP_COLS), LIMIT_PARAM),
    ("session_ctx_top.yaml", "memanalyze.session_ctx_top",
     "内存最高的会话各自最大的内存上下文（按会话拆，定位哪类算子；不依赖 resource_track_level）",
     "session_ctx", sql_session_ctx_top, SESS_CTX_PARAMS),
    ("sql_sort_hash.yaml", "memanalyze.sql_sort_hash",
     "SQL 的排序 / 哈希连接内存与落盘（平均每次执行最高的；不依赖 resource_track_level）",
     "stmt_summary", sql_sort_hash, LIMIT_PARAM),
)


def render_yaml(name: str, desc: str, conn_name: str, vi, sql: str, params=()) -> str:
    """一个脚本文件的全文(纯函数)。"""
    body = [HEADER % (conn_name, vi.name, ", ".join(vi.columns)),
            "name: %s" % name,
            "description: %s" % desc,
            "sql: |"]
    body += ["  " + line for line in sql.strip().splitlines()]
    if params:
        body.append("params:")
        for key, typ, pdesc in params:
            body += ["  - key: %s" % key, "    type: %s" % typ,
                     "    description: %s" % pdesc]
    return "\n".join(body) + "\n"


def _context_slot(cat) -> str:
    return "session_ctx" if cat.has("session_ctx") else "thread_ctx"


def generate(conn_name: str, out: pathlib.Path) -> list:
    db = common.Database.connect(conn_name)
    try:
        cat = probe.probe_views(db)
    finally:
        db.close()

    out.mkdir(parents=True, exist_ok=True)
    made = []
    for fname, name, desc, slot, build, params in SPECS:
        vi = cat.get(slot or _context_slot(cat))
        if not vi.available:
            made.append((name, None, "槽位 %s 不可用：%s" % (slot, vi.reason)))
            continue
        (out / fname).write_text(render_yaml(name, desc, conn_name, vi, build(vi), params), encoding="utf-8")
        made.append((name, vi.name, "%d 列" % len(vi.columns)))
    return made


def _order_by(vi) -> str:
    """与 wlm.py 的 _order_by 同源：优先按峰值内存排序，没有该列就不排。"""
    if probe.has_col(vi, "max_peak_memory"):
        return "\nORDER BY max_peak_memory DESC NULLS LAST"
    return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="为 memanalyze 生成按实例定制的 registry 脚本")
    ap.add_argument("--conn", required=True, help="目标实例的连接名")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args(argv)

    out = pathlib.Path(args.out).expanduser()
    try:
        made = generate(args.conn, out)
    except (common.ConfigError, common.CredentialError, common.DBError) as exc:
        print("探测失败：%s" % exc, file=sys.stderr)
        return 2

    print("按实例 %r 生成到 %s：" % (args.conn, out))
    for name, view, note in made:
        if view is None:
            print("  跳过  %-28s %s" % (name, note))
        else:
            print("  生成  %-28s %-34s %s" % (name, view, note))
    print("\n⚠️ 换一套实例必须重新跑本工具 —— 脚本正文与实例强绑定。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
