"""登录摘要里的「定时作业」一行:env.scheduled_jobs(pg_job)的作业名、调度周期与上次 / 下次运行(纯函数,无 IO)。

建档时就采了这条,原先只进档案文件,任何输出都看不到:问「是哪个作业」「作业几点跑的」时没有出处。
每个作业写:作业名(没有名字时写作业号)、作业号、所在库与属主、调度周期(pg_job.interval 原文)、上次开始 / 结束、
下次运行;停用、正在运行、上次失败与累计失败次数如实写。正在运行的排最前,其余按上次开始时间从近到远。
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence, Tuple

SCRIPT = "env.scheduled_jobs"
HEAD = "定时作业"
TOP_JOBS = 8
INTERVAL_CHARS = 60
_STATUS = {"r": "正在运行", "f": "上次失败", "d": "已停用"}


def _text(row: Mapping[str, Any], key: str) -> str:
    return str(row.get(key) or "").strip()


def _int(row: Mapping[str, Any], key: str) -> int:
    try:
        return int(float(_text(row, key) or 0))
    except ValueError:
        return 0


def _ordered(rows: Sequence[Mapping[str, Any]]) -> Tuple[Mapping[str, Any], ...]:
    """正在运行的在前;其余按上次开始时间从近到远,从未运行的最后。时间是 YYYY-MM-DD HH:MM:SS,按字符串比即可。"""
    recent_first = sorted(rows, key=lambda r: _text(r, "last_start"), reverse=True)
    return tuple(sorted(recent_first, key=lambda r: (_text(r, "job_status") != "r", not _text(r, "last_start"))))


def _state_bits(row: Mapping[str, Any]) -> Tuple[str, ...]:
    status = _text(row, "job_status")
    bits = []
    if _text(row, "is_enabled") == "0" and status != "d":
        bits.append("已停用")
    if status in _STATUS:
        bits.append(_STATUS[status])
    failures = _int(row, "failure_count")
    if failures:
        bits.append("累计失败 %d 次" % failures)
    return tuple(bits)


def _runs(row: Mapping[str, Any]) -> str:
    start, end, nxt = _text(row, "last_start"), _text(row, "last_end"), _text(row, "next_run")
    if not start:
        last = "从未运行"
    elif end and end >= start:
        last = "上次 %s 开始、%s 结束" % (start, end)
    else:
        last = "上次 %s 开始、尚未结束" % start
    return last + ("，下次 %s" % nxt if nxt else "")


def job_text(row: Mapping[str, Any]) -> str:
    """一个作业:名字(作业号，库，属主)：周期 …；上次 …，下次 …(状态)。没有名字时以作业号开头。"""
    job_id, name, db, owner = (_text(row, k) for k in ("job_id", "job_name", "dbname", "log_user"))
    where = ["%s 库" % db] if db else []
    where += ["属主 %s" % owner] if owner else []
    head, notes = (name, ["作业 %s" % job_id] + where) if name else ("作业 %s" % job_id, where)
    ident = "%s（%s）" % (head, "，".join(notes)) if notes else head
    interval = _text(row, "interval_expr")
    sched = "周期 %s；" % (interval[:INTERVAL_CHARS] + ("…" if len(interval) > INTERVAL_CHARS else "")) if interval else ""
    bits = _state_bits(row)
    return "%s：%s%s%s" % (ident, sched, _runs(row), "（%s）" % "，".join(bits) if bits else "")


def summary_line(rows: Sequence[Mapping[str, Any]], *, label: str = "", top: int = TOP_JOBS) -> str:
    """「定时作业」一行。查询成功但没有作业时写明没有;调用方在查询失败时不调用本函数。"""
    jobs = _ordered([r for r in rows if isinstance(r, Mapping)])
    tag = "（%s）" % label if label else ""
    if not jobs:
        return "- **%s**%s：pg_job 里没有定时作业" % (HEAD, tag)
    more = "；另有 %d 个作业未列出" % (len(jobs) - top) if len(jobs) > top else ""
    return "- **%s**%s（pg_job，共 %d 个）：%s%s" % (HEAD, tag, len(jobs), "；".join(job_text(j) for j in jobs[:top]), more)


__all__ = ["SCRIPT", "HEAD", "TOP_JOBS", "job_text", "summary_line"]
