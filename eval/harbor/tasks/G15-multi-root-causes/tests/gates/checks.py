# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import gsdb_number_sources as sources  # noqa: E402
import rewardkit as rk  # noqa: E402

# 题目核对的是订单查询的计划，顺序扫描与索引扫描都可举证。
_SCAN = re.compile(r'(?im)(?:^|[：:])\s*(?:->\s*)?(?:[\w -]+?Scan)(?:\s+(?:Backward\s+)?using\s+\S+)?'
                   r'\s+on\s+(?:"?app"?\.)?"?orders"?\b[^\n]*?\((?:cost|actual time)=')
_KEY = re.compile(r'(?im)^\s*(?:Filter|Index Cond|Recheck Cond|Sort Key|Output):[^\n]*\bcustomer_id\b')
_SQL = re.compile(r'(?is)\bfrom\s+"?app"?\."?orders"?\s+(?:as\s+\w+\s+)?where\s+[^;。]*?\bcustomer_id\s*=')


def _has_plan(value):
    if isinstance(value, list):
        return any(_has_plan(item) for item in value)
    if isinstance(value, dict):
        if (value.get("Relation Name") == "orders" and value.get("Schema", "app") == "app"
                and "Scan" in str(value.get("Node Type", ""))):
            predicates = " ".join(str(value.get(key, "")) for key in ("Filter", "Index Cond", "Recheck Cond"))
            if re.search(r"\bcustomer_id\b", predicates):
                return True
        return any(_has_plan(value[key]) for key in ("Plan", "Plans", "QUERY PLAN", "plan", "execution_plan") if key in value)
    if isinstance(value, str):
        if _SCAN.search(value) and (_KEY.search(value) or _SQL.search(value)):
            return True
        if value.lstrip().startswith(("{", "[")):
            try:
                tree = json.loads(value)
            except ValueError:
                return False
            return _has_plan(tree)
    return False


@rk.criterion(description="取得本题订单查询的执行计划")
def order_query_plan(workspace):
    traj = gsdb_rk.load_trajectory()
    args = (gsdb_rk._SKILL_CALL, gsdb_rk._is_forbidden_heredoc, gsdb_rk.user_question(traj))
    direct = sources._verified_tools(gsdb_rk.tool_events(traj), *args)
    children = sources.branch_tools(traj, gsdb_rk.tool_events, *args, gsdb_rk.OPENCODE_DB)
    for event in _plan_outputs(direct, children):
        if _has_plan(event):
            return {"score": True, "reasoning": "同次工具回包包含订单查询的执行计划"}
    return {"score": False, "reasoning": "本次工具记录中未找到订单查询的计划节点"}


def _plan_outputs(direct, children):
    from itertools import chain

    for ev in chain(direct, (row[2] for row in children)):
        if ev["name"] == "bash":
            cmd = ev["args"].get("command", "").splitlines()[0]
            if "/gaussdb-kb/" not in cmd and not re.search(r"\s(?:render|merge-branches)(?:\s|$)", cmd):
                yield ev["output"]
        elif ev["name"] == "read" and ev["args"].get("filePath", "").endswith(".json"):
            yield ev["facts"]


gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.writing_brief_returned()
rk.skill_script_ran("gaussdb-diagnose/scripts/diagnose.py")
rk.model_steps_at_most(4)
rk.answer_mentions(["order-api", "customer_id"], min_hits=2)
rk.answer_absent(["t_quartz_noise"], name="诊断回答不出现与本次问题无关的小表干扰项 t_quartz_noise")
