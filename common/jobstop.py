"""库内定时作业的会话占着资源时的止血顺序(v1.7.3)。

**为什么要有。** 应用名 JobWorker 的会话是数据库内定时作业(DBE_TASK / PKG_SERVICE 提交的作业)的工作会话。
它占着大量内存或资源时,只取消或结束会话,下一轮调度会再拉起同一过程、再占一遍;只停用作业,这次执行已经占住的
内存又不会释放。所以止血是固定顺序的两步,两步都要做,不是二选一:先停用或暂停作业(置为 broken),防止重新拉起;
再取消该作业会话正在执行的语句。作业编号、会话号、所调过程从读数里取,取不到的写明怎么查。
按红线不写可直接执行的语句,函数名只在括号里当示例;本工具只读,不执行这些操作。
"""
from __future__ import annotations

import re
from typing import Any

JOB_APP = "jobworker"     # 库内定时作业工作会话的应用名(产品固定值,比较时不分大小写)
_CALL = re.compile(r"^\s*(?:call|exec(?:ute)?|select)\s+([a-z_][\w$]*(?:\.[a-z_][\w$]*){1,2})\s*\(", re.I)

# 兼容旧引用:不带读数的一句(首诊摘要等只需要顺序时用)
STOP_FIRST = ("这是库内定时作业的会话（应用名 JobWorker），止血按顺序、两步都要做、需人工执行：先由作业属主或 DBA 停用或暂停"
              "这个作业（置为 broken，如 DBE_TASK.FINISH(作业号, true) 或 PKG_SERVICE.JOB_FINISH），防止下一轮调度重新拉起；"
              "再取消该作业会话正在执行的语句 —— 只停作业不会释放这次执行已经占住的内存；修好后由作业负责人恢复作业")
VERIFY = "复查：该会话消失、动态内存回落，作业显示已停用（broken，没有下次运行时刻）。"


def is_job_session(app: Any) -> bool:
    return str(app or "").strip().lower() == JOB_APP


def called_proc(query: Any) -> str:
    """会话语句里调用的过程名(带模式);取不到为空串。"""
    m = _CALL.match(str(query or ""))
    return m.group(1) if m else ""


def _job_ref(job_id: Any, query: Any) -> str:
    job = str(job_id or "").strip()
    if job:
        return "作业 %s" % job
    proc = called_proc(query)
    return ("这个作业（本次读数没有作业编号：在作业列表里按所调过程 %s 查）" % proc if proc
            else "这个作业（本次读数没有作业编号：在作业列表里按会话正在执行的过程查）")


def steps_text(ids: str, query: Any = "", job_id: Any = "", canceller: str = "DBA") -> str:
    """两步止血(需人工执行)。ids:会话的 pid / sessionid 写法;canceller:由谁取消语句。"""
    return ("这是库内定时作业的会话（应用名 JobWorker），作业仍在调度时止血按顺序做两步，两步都要做、需人工执行："
            "① 先由作业属主或 DBA 停用或暂停%s（置为 broken，如 DBE_TASK.FINISH(作业号, true) 或 PKG_SERVICE.JOB_FINISH），"
            "防止下一轮调度重新拉起；② 再由 %s 取消该作业会话正在执行的语句（%s）—— 只停作业不会释放这次执行已经占住的内存。"
            "修好后由作业负责人恢复作业" % (_job_ref(job_id, query), canceller, ids or "会话号见读数"))
