"""改写验证「经中间件只比估算代价」—— sqltune 与 proctune 的 verify.py 共用(2026-12-01 v1.5.5)。

没有原始会话(经中间件,每次调用一条独立连接)时,verify 做不了全套:结果集等价要把用户 SQL 包进子查询、
索引组合要「建虚拟索引 → 同一会话里 EXPLAIN」,都需要持久会话。能做的只有「两条 SQL 各经已登记的只读
EXPLAIN 模板估算一次、比总代价」:不执行 SQL,结果是否一致没有核对,写进「限制说明」。

这条路原来只在 sqltune 的 verify.py 里(2026-11-30);proctune 的 verify 在中间件上直接报错退出,而它的
SKILL.md 却写着「走中间件时只比估算代价、命令加 --schema」,模型照做会撞上「unrecognized arguments」。
现在实现挪到这里两边共用,各技能只给三样:
  · precheck(原, 改写):各自的入口检查(占位符、语句类型、系统对象……),不通过抛 ValueError;
  · json_plan(runner, sql, schema):JSON / YAML 计划(经已登记模板,见 json_plan_via_script);
  · text_plan(runner, sql, schema):文本计划,只为报告里的「改写前 / 改写后」两棵计划。
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Callable

from common import limits, plantree, rewritediff
from common import search_path as sp
from common.grmp.statement import ensure_explainable, is_read_only

DEFAULT_MIN_SPEEDUP = 1.3
# 两个技能都用 sqltune 那两条已登记的 JSON / YAML 计划模板(只读、单语句、ANALYZE false);proctune 没有自己的一份,
# 不为它再登记两条一样的 —— 白名单上同样的口子越少越好
PLAN_JSON_SCRIPT = "sqltune.plan_json"
PLAN_YAML_SCRIPT = "sqltune.plan_yaml"   # M 兼容业务库上 JSON 计划取不到原值时的退路(v1.5.2)


@dataclass(frozen=True)
class CostOnlyVerdict:
    """经中间件只比估算代价:没有执行 SQL,结果是否一致没有核对。passed = 估算代价下降达标。"""
    orig_cost: float
    new_cost: float
    speedup: float
    passed: bool = False
    reason: str = ""
    diff: str = ""
    orig_plan: str = ""
    new_plan: str = ""
    index_requested: bool = False      # 要了索引组合:做不了,写进限制说明


def guard_middleware(sql: str) -> None:
    """递进 EXPLAIN 模板前的两道守卫:单语句 + 注入检查;只读(现场中间件只受理只读语句的执行计划)。"""
    ensure_explainable(sql, analyze=False)
    if not is_read_only(sql):
        raise ValueError("经中间件只能比较只读语句的执行计划,这条不是只读语句;写语句的改写请在测试环境核对")


def json_plan_via_script(runner, sql_text: str, schema: str = "",
                         json_script: str = PLAN_JSON_SCRIPT, yaml_script: str = PLAN_YAML_SCRIPT):
    """JSON 计划,走已登记模板 —— 中间件路径。只有 ANALYZE false 一种(比的是规划器的估算代价)。

    M 兼容业务库:FORMAT JSON 的输出列是 json 类型,经现场中间件取回来是 [B@…(Java 字节数组,原值丢失)。
    FORMAT YAML 的输出列是 text 类型、内容同构,plantree.parse 两种都认(v1.5.2)。调用前要过 guard_middleware。
    """
    raw = sp.explain_plan(runner, json_script, sql_text, schema)[0]
    if str(raw).lstrip()[:1] in ("[", "{") and not str(raw).lstrip().startswith("[B@"):
        return raw
    try:
        return sp.explain_plan(runner, yaml_script, sql_text, schema)[0]
    except Exception as exc:  # noqa: BLE001 —— 退路也失败:把两边的情况一起说清楚
        raise RuntimeError("JSON 格式的计划取回来是 %r;改取 YAML 格式(%s)也失败:%s"
                           % (str(raw)[:40], yaml_script, str(exc).splitlines()[0][:160])) from exc


def cost_only(runner, orig_sql: str, rewrite_sql: str, *, precheck: Callable[[str, str], None],
              json_plan: Callable, text_plan: Callable, schema: str = "",
              min_speedup: float = DEFAULT_MIN_SPEEDUP, index_requested: bool = False) -> CostOnlyVerdict:
    """没有原始会话时的改写对比:两次 EXPLAIN(估算,不执行),比总代价。"""
    min_speedup = max(min_speedup, 1.0)
    precheck(orig_sql, rewrite_sql)
    for s in (orig_sql, rewrite_sql):
        guard_middleware(s)
    orig_cost = plantree.parse(json_plan(runner, orig_sql, schema)).total_cost
    if orig_cost <= 0:
        raise ValueError(f"verify rewrite: orig cost {orig_cost} <= 0, cannot compare")
    new_cost = plantree.parse(json_plan(runner, rewrite_sql, schema)).total_cost
    speedup = orig_cost / new_cost if new_cost > 0 else float("inf")
    passed = speedup >= min_speedup
    reason = "" if passed else f"估算代价只降到原来的 1/{speedup:.2f},不到 {min_speedup:.1f}×"
    return CostOnlyVerdict(orig_cost=orig_cost, new_cost=new_cost, speedup=speedup, passed=passed, reason=reason,
                           diff=rewritediff.sql_diff(orig_sql, rewrite_sql),
                           orig_plan=str(text_plan(runner, orig_sql, schema)),
                           new_plan=str(text_plan(runner, rewrite_sql, schema)), index_requested=index_requested)


def limit_items(index_requested: bool) -> list:
    """「限制说明」的条目:结果是否一致没核对;要了索引组合时再加一条。"""
    return ["result_equivalence"] + (["index_measure"] if index_requested else [])


def run(args, compute: Callable[[object], CostOnlyVerdict], render: Callable[[CostOnlyVerdict], str]) -> int:
    """verify.py 没拿到原始会话时的那一段:取中间件 runner → 算 → 按 --format 输出。退出码与原来一致:
    连不上 2,算不了(入口检查不过、计划取不到 / 解析不了)1,成功 0。"""
    from common import access
    from common import CredentialError, ConfigError, DBError
    from common.grmp.hints import ensure_hint
    try:
        runner = access.for_conn(args.conn, timeout=args.timeout)
    except (ConfigError, CredentialError, DBError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        v = compute(runner)
    except (ValueError, RuntimeError, plantree.PlanParseError, DBError, access.QueryError) as exc:
        print(f"error: {ensure_hint(str(exc))}", file=sys.stderr)
        return 1
    if args.format == "json":
        print(json.dumps(dict(v.__dict__, limits=limits.section(limit_items(v.index_requested))),
                         ensure_ascii=False, indent=2))
    else:
        print(render(v), end="")
    return 0


def report(v: CostOnlyVerdict, min_speedup: float = DEFAULT_MIN_SPEEDUP) -> str:
    sb = ["## Rewrite Cost Comparison(经中间件:只比估算代价,没有执行 SQL)\n",
          f"- Original cost: {v.orig_cost:.2f}",
          f"- Rewrite cost: {v.new_cost:.2f}",
          f"- Speedup: {v.speedup:.2f}×\n"]
    if v.passed:
        sb.append(f"✅ COST-PASS:估算代价下降达标(≥{min_speedup}×)。结果是否与原 SQL 一致没有核对,原因见「限制说明」")
    else:
        sb.append(f"❌ COST-REJECT:{v.reason}")
    if v.index_requested:
        sb.append("\n要求的索引组合这次没有做,原因见「限制说明」;上面只是改写本身的代价对比。")
    sb.append("\n" + rewritediff.comparison_md(v.diff, v.orig_plan, v.new_plan))
    return "\n".join(sb) + "\n" + limits.section(limit_items(v.index_requested))
