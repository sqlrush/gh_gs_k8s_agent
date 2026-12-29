"""巡检对外文本。只生成一次，接口从已发布的完整报告取同一个后缀。

那一行结论优先用收尾时从判断和台账取好的材料拼(state.json 的 digest:所问指标当时的读数、对象与读数、处置,
见 common/inspect/digest);没有这份材料(收尾没走到、取材出错)时才按问题标题和主题写。

网关(inspectgw)也用这个模块,只核对写好的两行(checked),它的加载路径里没有技能目录:公共代码 common/ 只在写结论时
才加载(_text),写结论的落盘守护进程启动时已经把技能目录加进路径。"""
from __future__ import annotations

import json
import re
from types import ModuleType
from typing import Any, Mapping

RULE = "#" * 17
LIMIT = 120
KEYS = ("folder", "status", "top_severity", "alert_verdict", "needs_human", "unchecked", "elapsed_s", "fallback")
MARK = "<!-- inspect-status "
# 正文里接在句尾的状态注释(模型写的)也去掉,对外报告只留分界线后那一条
INLINE_STATUS = re.compile(r"[ \t]*<!--\s*inspect-status\b[^\n]*?-->")
CODE_TITLES = {
    "ARCHIVE_LAG": "日志归档滞后", "WAL_SLOT_INACTIVE": "复制槽未活跃，存在日志积压风险",
    "STORAGE_LARGE": "需复核大对象与索引容量", "WAIT_LWLOCK_HEAVY": "轻量锁等待较多",
    "SYNC_COMMIT_NO_STANDBY": "同步提交缺少可用同步备", "ACTIVE_SQL_HOT": "活跃会话集中在同一语句",
    "MEM_CONTEXT_DOMINANT": "内存用量集中在同一内存上下文",
}
ACTIONS = (
    (r"归档滞后|归档落后|备份连续失败", "日志归档与备份", "核实归档进度、最近成功备份时间及可恢复时间窗"),
    (r"索引容量|索引合计|全部索引|索引总量", "索引总占用与复核阈值", "按同一张表核对全部索引字节数和容量阈值"),
    (r"复制槽", "复制槽状态及日志保留量", "核对下游消费状态和日志保留量，未经确认不要删槽"),
    (r"work_mem|排序落盘|临时文件溢出", "排序内存与临时文件", "核对参数变更前后的溢出量、耗时和并发内存预算"),
    (r"自动备份", "备份任务与资源用量", "比对备份进度、主机曲线和业务时延"),
    (r"同步备|同步确认|SyncRep", "同步复制与提交等待", "核对同步备可用性、提交等待和写入吞吐量"),
    (r"空闲事务|idle in transaction", "空闲事务与锁等待", "核对持锁会话及事务起点，联系业务方确认提交或回滚"),
    (r"阻塞|锁等", "锁等待", "先查阻塞链起点，核对持锁事务和受影响请求"),
    (r"work_mem|落盘|溢出", "排序内存与临时文件", "核对参数变更前后的溢出量、耗时和并发内存预算"),
    (r"执行计划|Nested Loop|统计信息", "执行计划与统计信息", "下批作业前核对统计更新时间、执行计划和单次耗时"),
    (r"复制|备库", "主备复制状态", "比对主备位点、回放延迟和当前写入量"),
    (r"磁盘|空间|容量", "存储容量", "核对可用空间、增长速度和预计耗尽时间"),
    (r"连接", "连接占用", "核对连接来源、连接池上限和空闲事务"),
    (r"内存", "内存占用", "核对高占用会话、运行时长及可用内存趋势"),
    (r"CPU|处理器", "CPU 负载", "比对主机 CPU 曲线和同一时段的高耗时 SQL"),
    (r"备份", "备份进度", "复核最近成功备份时间、进度及恢复窗口"),
)


DEFAULT_ACTION = "对照完整报告核实异常对象和影响时段"
TITLE_CHARS = 56
LOGIN_FAILED = "本次巡检没有登录上数据库，未取到任何读数。请核实实例地址、业务库名和巡检账号的连接授权后重新发起。"


def _text() -> ModuleType:
    from common.inspect import digest_text
    return digest_text


def _topic(*materials: str) -> tuple[str, str]:
    """(主题, 该主题的下一步):按先后在几段文字里找第一个认得的主题,认不出返回空串。"""
    for material in materials:
        matches = [(m.start(), order, topic, check) for order, (pattern, topic, check) in enumerate(ACTIONS)
                   if (m := re.search(pattern, material, re.I))]
        if matches:
            return min(matches)[2:]
    return "", ""


def _well_formed(summary: str) -> bool:
    return bool(summary.strip() and len(summary) <= LIMIT and summary.endswith("。") and summary.count("。") <= 2
                and not any(c in summary for c in "\r\n<>#\x00"))


def _from_digest(status: Mapping[str, Any], state: Mapping[str, Any]) -> str:
    """用收尾时的取材拼;没有取材、或拼出来的不合格式时返回空串,由调用方按标题写。"""
    material = state.get("digest")
    if not isinstance(material, Mapping):
        return ""
    leads = material.get("lead")
    lead = leads[0] if isinstance(leads, list) and leads and isinstance(leads[0], str) else ""
    line = _text().compose(material, status, _topic(lead)[1] or DEFAULT_ACTION)
    return line if _well_formed(line) else ""


def _headline(state: Mapping[str, Any], level: str) -> tuple[str, int]:
    for field, key in (("graded", "level"), ("findings", "severity")):
        items = state.get(field)
        if not isinstance(items, list):
            continue
        selected = [x for x in items if isinstance(x, dict) and x.get(key) == level and (x.get("title") or x.get("code"))]
        if selected:
            first = max(selected, key=lambda x: ("正在发生" in str(x.get("basis")), bool(x.get("evidence_ids"))))
            title = str(first.get("title") or CODE_TITLES.get(first.get("code"), ""))
            return title, len(selected) - 1
    return "", 0


def summarize(detail: str, status: Mapping[str, Any], state: Mapping[str, Any]) -> str:
    kind, level, verdict = (status[k] for k in ("status", "top_severity", "alert_verdict"))
    gap = bool(status["unchecked"] or status["needs_human"])
    if kind == "busy":
        return "当前巡检任务繁忙，本次未完成。请稍后重新发起巡检。"
    if kind == "rejected":
        return "本次巡检请求未受理。请核对实例标识、巡检范围及时间窗口后重新提交。"
    said = _from_digest(status, state)
    if said:
        return said
    if kind == "failed" and "login" in status["unchecked"]:
        return LOGIN_FAILED
    if kind == "failed" or (status["fallback"] and kind == "healthy"):
        why = "超时" if re.search("超过时限|超时|到达时限", detail) else "未完成"
        return "本次巡检%s，现有证据不足以确认实例状态。请核实采集通道并重新巡检。" % why
    if kind == "healthy" and verdict == "n/a":
        return ("已检查范围内未发现异常。请补核未完成项后再确认整体状态。" if gap else
                "本次巡检未发现需处理的异常，按原计划继续巡检。")
    prefix = level + "｜" if level != "none" else ""
    headline, others = _headline(state, level)
    # 没有可复用的短标题时，只用主题选择下一步，绝不摘取正文、SQL、工具输出。
    fact = _text().shorten(_text().tidy(headline), TITLE_CHARS) if re.search(r"[\u4e00-\u9fff]", headline) else ""
    lead = detail[:650].replace("*", "").replace(chr(96), "")
    focus, action = _topic(headline, lead)
    focus, action = focus or "主要异常", action or DEFAULT_ACTION
    if not fact:
        fact = "需复核" + focus
        if "排序内存" in focus and re.search("溢出|落盘", lead):
            fact = "需复核排序参数变化与临时文件溢出的关系"
        elif focus == "索引总占用与复核阈值":
            size = re.search(r"索引合计占用 ([0-9,]{1,24}) 字节，超过", lead)
            if size:
                fact = "索引合计占用 %s 字节，超过复核阈值" % size[1]
        elif "执行计划" in focus and re.fullmatch(r"\d{5,20}", headline):
            fact = "需复核语句 %s 的执行计划和统计信息" % headline
    if "高频" in lead and "CPU" in lead.upper() and not headline:
        action = "比对告警时段的主机 CPU 和高频写入量"
    if re.search(r"同步备", headline) and re.search(r"故障|掉线|缺失|不可用", headline) and re.search(
            r"提交|COMMIT|SyncRep", headline, re.I) and verdict == "confirmed" and level == "P0":
        blocked = re.search(r"(\d+) 个活跃会话集中在 COMMIT", headline)
        sign = "，%s 个活跃会话集中在提交阶段" % blocked[1] if blocked else ""
        fact, action = "同步备异常，写入提交受阻" + sign, "通知值班团队优先恢复同步备，再复核提交等待和写入吞吐量"
    elif re.search("CPU", headline or detail, re.I) and re.search(r"高频.{0,6}写入", headline or detail) and (
            "api.tpops.monitor.metrics" in status["unchecked"] or re.search(r"(缺少|未取得|没有)主机.{0,5}曲线", detail)):
        fact = "高频写入是排查线索，缺少主机曲线，告警根因待核实"
        action = "先比对主机 CPU 峰值和批量写入时刻，再复查目标业务库的高耗时 SQL"
    if verdict in ("recovered", "not_reproduced", "metric_mismatch"):
        label = {"recovered": "告警已恢复", "not_reproduced": "本次未复现告警",
                 "metric_mismatch": "告警指标口径不一致"}[verdict]
        fact = label + "，仍需复核" + focus
        if verdict == "recovered" and "CPU" in lead.upper() and re.search("执行计划|统计信息|换了计划", lead + headline):
            fact = "CPU 告警已恢复，仍需排查计划变化带来的复发风险"
            action = "下批作业前核对统计更新时间和执行计划"
    elif verdict == "confirmed":
        fact = "告警已确认，" + fact
    if others:
        fact += "，另有%d项同级发现" % others
    if status["fallback"]:
        fact = "巡检未完整结束，" + fact
    elif gap and "缺少" not in fact:
        fact += "，部分信息待核实"
    urgency = "立即" if level == "P0" else ""
    result = "%s%s。请%s%s。" % (prefix, fact, urgency, action)
    return result if len(result) <= LIMIT else "%s%s。请%s复核完整报告。" % (prefix, fact, urgency)


def render(detail: str, status: Mapping[str, Any], state: Mapping[str, Any]) -> str:
    lines = [INLINE_STATUS.sub("", line) for line in detail.replace("\r\n", "\n").split("\n")
             if line.strip() != RULE and not line.lstrip().startswith("<!-- inspect-status")]
    body = "\n".join(lines).rstrip("\n")
    summary = summarize(body, status, state)
    comment = MARK + json.dumps(dict(status), ensure_ascii=False, separators=(",", ":")) + " -->"
    return body + "\n\n" + RULE + "\n" + summary + "\n" + comment


def checked(text: str, folder: str = "") -> dict:
    """对外结果只能包含两行，拒绝多余字段、旧全文和损坏的状态。"""
    summary, line = text.split("\n")
    if (not _well_formed(summary) or not line.startswith(MARK) or not line.endswith(" -->")):
        raise ValueError("巡检总结格式异常")
    obj = json.loads(line[len(MARK):-4])
    if (not isinstance(obj, dict) or tuple(obj) != KEYS or not isinstance(obj["folder"], str)
            or (folder and obj["folder"] != folder) or type(obj["needs_human"]) is not int
            or type(obj["elapsed_s"]) is not int or not isinstance(obj["fallback"], bool)
            or not isinstance(obj["unchecked"], list) or not all(isinstance(k, str) for k in obj["unchecked"])
            or obj["status"] not in ("issues", "healthy", "busy", "failed", "rejected")
            or obj["top_severity"] not in ("P0", "P1", "P2", "none")
            or obj["alert_verdict"] not in ("n/a", "confirmed", "recovered", "metric_mismatch", "not_reproduced")
            or MARK + json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + " -->" != line):
        raise ValueError("巡检状态格式异常")
    return obj
