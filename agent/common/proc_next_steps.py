"""存储过程拿不到运行时归因时的下一步:用现有技能找出过程里的语句,再按 SQL_ID 看执行历史与计划变化。

gaussdb-procinfo / gaussdb-proctune 共用(两边的 ## Runtime Attribution 段与 JSON 的 runtime_next_steps)。
两个技能都不按过程汇总运行时数据(嵌套语句要运维开 track_stmt_stat_level 才按过程记),报告只能按纯静态分析。
报告只写这一句时,模型往往只拿此刻的估算计划分析、不看语句的执行历史,过程里某条语句换了执行计划、变慢了
就查不出来。其实过程里的语句在语句统计 / 执行历史里与 CALL 那一行分开、各有自己的 SQL_ID:
gaussdb-slowsql(单次耗时)、gaussdb-topsql(某段时间的累计耗时)能把它们找出来;gaussdb-sqltune 按 SQL_ID 给
逐日 / 按小时的平均耗时(## Trend)和执行历史里记下的真实计划前后对比(## Plan Changes)。
命令写法与其他技能给的下一步相同:$GSDB_SKILLS_DIR 由运行环境给出;两个技能的 SKILL.md 里写同样的命令(单测核对一致)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

TITLE = "下一步:查过程里各条语句的执行历史与计划变化"
_LEAD = "本报告没有运行时数据,不要只凭源码结构或此刻的估算计划下结论,按下面的顺序查:"
_NO_SESSION = "(api 模式每条命令加 `--session <句柄>`。)"


@dataclass(frozen=True)
class Step:
    why: str
    cmd: str


def steps(session: str = "") -> Tuple[Step, ...]:
    """先找过程里语句的 SQL_ID,再逐条看趋势与计划变化;第 1 步对不上(循环里反复执行、单次很快)时换第 3 种找法。
    session 为空时不带 --session。"""
    s = " --session %s" % session if session else ""
    return (
        Step("找出过程里单次就慢的语句:过程内每条语句在语句统计里与 CALL 那一行分开记,按 QUERY 与过程源码对上 SQL_ID",
             "python3 $GSDB_SKILLS_DIR/gaussdb-slowsql/scripts/slowsql.py%s --threshold 1000 --limit 50" % s),
        Step("对上的语句逐条按 SQL_ID 查:## Trend 是逐日 / 按小时的平均耗时(哪天开始变慢),"
             "## Plan Changes 是执行历史里记下的真实计划前后有没有变",
             "python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py%s <sql_id>" % s),
        Step("第 1 步里对不上(过程里是循环中反复执行、单次很快的语句)时:看慢的那次所在时段累计耗时最多的语句,"
             "对上 SQL_ID 后同样做第 2 步。过程内的语句常排不进前 10,所以放宽条数;那次不在最近 6 小时内的,"
             "把 --window 换成 --from 'YYYY-MM-DD HH:MM' --to 'YYYY-MM-DD HH:MM' 包住那次执行",
             "python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py%s --by time --limit 30 --window 6h" % s),
    )


def markdown(session: str = "") -> str:
    lines = ["", "**%s**(%s)" % (TITLE, _LEAD), ""]
    for i, st in enumerate(steps(session), 1):
        lines += ["%d. %s:" % (i, st.why), "", "   ```bash", "   " + st.cmd, "   ```", ""]
    if not session:
        lines.append(_NO_SESSION)
    return "\n".join(lines).rstrip("\n") + "\n"


def as_json(session: str = "") -> list:
    return [{"why": st.why, "cmd": st.cmd} for st in steps(session)]
