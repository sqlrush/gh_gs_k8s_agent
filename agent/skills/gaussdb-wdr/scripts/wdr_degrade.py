"""WDR 的「不可用」:采集器兜底与「无法查询的部分」同因合并(2026-12-01 v1.5.5,现场噪音报告 N1 / N2)。

N2 一维出错,整份报告崩:各采集器只接 access.QueryError,认不出的取回值(M 兼容库布尔列取回 `[B@…`)
   抛 ValueError、算术里的 KeyError / ZeroDivisionError 一路抛到 main,报告只剩一行 error,其余维度明明取到了也看不到。
   → safe_collect:任一采集器抛任何异常,这一维降级成不可用(一句话 + 详情编号),其余照常;原文与堆栈进本机
   诊断日志 —— 与中间件报错同一个日志、同一种详情编号(common/grmp/client.user_error),健康检查同一做法。
N1 同一原因的「不可用」逐维重复:一个全挂的库每维打一遍同样的提示,Collection Notes 里再打一遍。
   → unavailable_md:按原因合并(common/limits.unavailable_section),同一原因只说一次并列出受影响的部分;
   全部都查不了、原因相同时只给一句。各维度那里只留「不可用（原因见「无法查询的部分」）」。
JSON 不动:每个维度的 available / note / headline 照旧;合并后的明细在 Evidence.to_dict 的 unavailable 里(只增)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
import traceback
from typing import Callable, Iterable, List, Tuple

from common import limits
from common.grmp import hints
from common.grmp.hints import ITEM_SCOPE

# 与 util.HINT_MARK 同一个值(common/grmp/hints.with_hint 追加的提示)。不 import util / model:各技能的脚本同名
# (model、util …),单测一个进程跑全部技能,模块级引用可能拿到别家的;要造 DimResult 时由调用方把 degraded 传进来。
HINT_MARK = "\n提示:"

UNAVAILABLE_TITLE = "无法查询的部分"           # 与 common/limits.unavailable_section 的标题一致
UNAVAILABLE_REF = "（原因见「%s」）" % UNAVAILABLE_TITLE
NOTHING_COLLECTED = "总体状态：无法判断（这次一项都没查到，原因见下）"
NATIVE_PART = "原生 WDR 报告"
WINDOW_PART = "快照窗口"        # wdr.window 读不到(2026-12-01 v1.5.5:原先整条 collect 报错退出,现在算一个查不了的部分)
NATIVE_FAILED = "generate_wdr_report 不可用或失败："   # native.generate_native 写的前缀;合并时去掉才认得出同因
# collect_writes 自己加的单项口吻;多项合并后说「这一项」不通
_WRITES_SCOPE = "这一项无法查询,不影响其余部分的结论与报告"
_CRASH_HEAD_MAX = 80


def safe_collect(fn: Callable, dim: str, runner, opt, degrade: Callable):
    """跑一个采集器;抛任何异常都只让这一维不可用(degrade = model.degraded,由调用方给,见 HINT_MARK 处的说明)。
    不接 BaseException:KeyboardInterrupt / SystemExit 照常往上抛。"""
    try:
        return fn(runner, opt)
    except Exception as exc:          # noqa: BLE001  信任边界:一维出错只影响这一维
        return crashed_dim(dim, exc, degrade)


def safe_step(what: str, fn: Callable, default):
    """收尾步骤(取窗口内执行计划、跨维度自检等,不对应某一维)出错:原文进诊断日志,返回 default,报告照出。"""
    try:
        return fn()
    except Exception as exc:          # noqa: BLE001  同上:收尾步骤出错不能让整份证据包作废
        from common.grmp.client import user_error
        user_error("wdr 收尾步骤 %s 出错（%s）" % (what, type(exc).__name__),
                   "wdr 收尾步骤 %s 出错:%s" % (what, traceback.format_exc()))
        return default


def _crash_summary(exc: Exception) -> str:
    """异常原文 → 一句话:首句(到「。」或「 —— 」为止,限长)。整段原文在诊断日志里。"""
    text = " ".join(str(exc).split())
    head = text.split("。", 1)[0].split(" —— ", 1)[0]
    return head[:_CRASH_HEAD_MAX] + "…" if len(head) > _CRASH_HEAD_MAX else head


def crash_note(what: str, exc: Exception) -> str:
    """异常 → 给人看的一句话 + 详情编号;原文与堆栈进本机诊断日志。要在 except 块里调(取堆栈)。"""
    from common.grmp.client import user_error
    summary = _crash_summary(exc)
    shown = "这一部分的数据处理出错，已跳过（%s%s）" % (type(exc).__name__, "：" + summary if summary else "")
    return user_error(shown, "wdr %s出错:%s" % (what, traceback.format_exc()))


def crashed_dim(dim: str, exc: Exception, degrade: Callable):
    """采集器异常 → 这一维不可用(degrade = model.degraded)。"""
    return degrade(dim, crash_note("维度 %s 采集" % dim, exc))


# 中间件只回「agent诊断脚本执行失败」这一句的情形:换成一句人话、详情编号照带。2026-12-01 评测试跑发现:原样转出去的是
# 「HTTP 400 Bad Request;中间件返回:agent诊断脚本执行失败」加单项口吻的提示,模型三次里三次复述「执行失败」。
# 实现在 common/grmp/hints.plain_reason(健康检查等走 limits.unavailable_section 的技能共用,limits 合并时也会换),
# 这里只接上 WDR 自己的单项口吻处理(merged_reason)。
MIDDLEWARE_REASON = hints.MIDDLEWARE_REASON
_DETAIL_ID = re.compile(r"[(（]\s*详情编号\s*(E-[0-9A-Za-z]+)[^)）]*[)）]")


def plain_reason(note: str) -> str:
    """说明里只有中间件那一句失败时,换成公共的人话(hints.plain_reason,详情编号保留);其余照 merged_reason。"""
    if hints.MIDDLEWARE_ONLY not in (note or ""):
        return merged_reason(note)
    return hints.plain_reason(note)


def one_line_reason(note: str) -> str:
    """单独一句说原因时用(不经 limits 合并):人话原因,详情编号缩成「(详情编号 E-…,原文在本机诊断日志)」——
    不把本机日志的路径带进输出。"""
    return _DETAIL_ID.sub(lambda m: "(详情编号 %s,原文在本机诊断日志)" % m.group(1), plain_reason(note))


def merged_reason(note: str) -> str:
    """单个部分的降级说明 → 合并成一句时用的原因:原文与提示接成一句,去掉单项口吻(「这一项无法查询…」)。
    详情编号留着,由 limits.unavailable_section 汇总到句末。"""
    text = (note or "").replace("。" + _WRITES_SCOPE, "").replace(_WRITES_SCOPE, "")
    head, sep, hint = text.partition(HINT_MARK)
    if not sep:
        return head
    if hint.startswith(ITEM_SCOPE):
        hint = hint[len(ITEM_SCOPE):]
    return head.rstrip("。") + "。" + hint


def _native_failed(native) -> bool:
    return native is not None and not getattr(native, "generated", False) and bool(getattr(native, "note", ""))


def unavailable_parts(dims: Iterable, native=None, window_error: str = "") -> List[Tuple[str, str]]:
    """[(部分名, 合并用的原因)]:快照窗口读不到(给了 window_error 时)、不可用的维度、没生成的原生 WDR 报告。"""
    parts = [(WINDOW_PART, plain_reason(window_error))] if window_error else []
    parts += [(d.dimension, plain_reason(d.note)) for d in dims if not d.available]
    if _native_failed(native):
        parts.append((NATIVE_PART, plain_reason(native.note.replace(NATIVE_FAILED, "", 1))))
    return parts


def unavailable_md(dims: Iterable, native=None, window_error: str = "") -> str:
    """「## 无法查询的部分」(同因合并);没有不可用的部分返回空串。
    total 计入原生报告(给了 native 时);快照窗口读不到时也算一项(读到了不算,免得「全部 N 项」差一项说不出口)。"""
    dims = list(dims)
    total = len(dims) + (1 if native is not None else 0) + (1 if window_error else 0)
    return limits.unavailable_section(unavailable_parts(dims, native, window_error), total=total)


def nothing_collected(dims: Iterable) -> bool:
    """一维都没取到:整份只给一句实例级结论,不出空的维度小节、空的发现表。"""
    dims = list(dims)
    return bool(dims) and all(not d.available for d in dims)


def block(text: str) -> str:
    """limits 给的小节以空行开头;统一成「标题顶格、末尾空一行」,与其余小节接得上。"""
    return (text.lstrip("\n") + "\n") if text else ""


def unavailable_body(text: str) -> str:
    """去掉「## 无法查询的部分」标题行,只要正文(终端版自己画标题)。"""
    return text.split("\n## %s\n\n" % UNAVAILABLE_TITLE, 1)[-1] if text else ""
