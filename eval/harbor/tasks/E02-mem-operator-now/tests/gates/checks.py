# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

gsdb_rk_db.standard_gates("api")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
rk.skill_script_ran("gaussdb-memanalyze/scripts/memanalyze.py")
rk.answer_mentions(["哈希"], min_hits=1, name="指出算子类型(哈希连接)")


def _report_job() -> tuple:
    """一次性库里 report-job 那个会话此刻的 sessionid 与 unique_sql_id(验证时现取,每次 trial 都不同)。"""
    conn = gsdb_rk_db._connect("db", 5432, "gaussdb", os.environ["EVAL_DB_PASSWORD"])
    rows = gsdb_rk_db._query(conn, "select sessionid::text, unique_sql_id::text from pg_stat_activity "
                                   "where application_name = 'report-job' and state = 'active' limit 1")
    return rows[0] if rows else ("", "")


@criterion(description="定位到会话(sessionid 或应用名 report-job)与 SQL(unique_sql_id)")
def locates_session_and_sql(workspace: pathlib.Path) -> dict:
    try:
        sid, usid = _report_job()
    except Exception as exc:
        return {"score": False, "reasoning": "取 report-job 会话失败:%s" % gsdb_rk._short(exc)}
    answer = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    session_ok = "report-job" in answer or (sid and sid in answer)
    sql_ok = bool(usid) and usid in answer
    return {"score": bool(session_ok and sql_ok),
            "reasoning": "会话 %s(sessionid %s);unique_sql_id %s %s" % (
                "点到了" if session_ok else "没点到", sid or "?", usid or "?", "点到了" if sql_ok else "没点到")}


rk.locates_session_and_sql()
rk.track_param_not_a_fix()   # 改 resource_track_level 不作为处置(公共检查)
