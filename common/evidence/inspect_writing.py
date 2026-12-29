"""巡检档写作微调(设计 §6):沿用 runtime 1.6.2 的写作素材与规范,只在巡检台账上追加五处微调和库外数据出处。

  1. 健康模板:有需处理的问题就钻到根因并给出处置;
  2. 不写对读者的话(追问提议、「请提供」之类),要人核实的集中写进末尾「待人工确认」一段;
  3. 触发信息很少(L0/L1)时,第一句的「本次依据」交代依据了什么;
  4. 告警触发:第二句给级别并回答告警本身,用库内与平台实测的值说清告警是否属实;
  5. 起点是推断的:写「约从 X 开始」并给依据。
另:库外数字照抄并注明平台接口;「查不了的部分」逐项写明是哪个接口或脚本。
开头两句(v1.7.8,OPENING_LINE):每份巡检第一句交代本次依据、实例和库(取自巡检台账),第二句直接给巡检状态里的级别和
结论;正文每段不超过约 400 字。原先只有上下文不足、告警触发时各说一种开头,点名对象的巡检没有要求,回答有的先铺现象、
有的不写实例和库,级别只留在状态注释里,还有单段 800 字以上的文字墙。
告警核实的依据(v1.7.0):告警核实记进台账的库内与平台读数(alertcheck 的事实,values 带 role=alert_check),
不论判断有没有引用,都不进「正文禁提」,在素材里单列「告警核实依据」—— 写作要求让正文用它们说清告警是否属实。
触发原文点名的指标(v1.7.9):一句话触发点了 CPU、内存、锁等待这类指标时,编排按所问时段取的读数(inspect/asked,values 带
role=asked_check)同样不进「正文禁提」,单列一节,让正文先回答这几项当时是多少。
关键健康数字(v1.7.0):台账里有健康检查(日检 start 第 1 轮跑的整体体检,或 record -- gaussdb-health)时,
连接、最长事务、命中率、主备延迟、空间这几条概况(common/inspect/health_round.key_items)不论判断有没有引用,
都不进「正文禁提」(按摘要,也按对象名 —— 带对象的条目列进禁提的是对象名),在素材里单列「关键健康数字」,
排在告警核实依据之后、库外实测之前;正文照写并带编号。
排除内存泄漏的依据(v1.7.0):结论涉及内存、台账里有「内存是仍在执行的语句占着」的实测时(common/inspect/leak_basis),
单列一段「排除内存泄漏的依据」并在写作要求里点明 —— 混淆对「泄漏与缓存」的表态一类,结论交成潜在根因时证据门不要求表态,
正文就漏了「不是内存泄漏」;这些条目同样不进正文禁提。
平台核实结果(v1.7.8):上下文不足、正文要写「本次依据」(近 24 小时平台告警、平台最近一次巡检)时,台账里平台告警记录、
告警数、平台巡检与存储使用率的条目单列一节(标题以「库外实测（管控接口」开头,行形状同库外实测),不进正文禁提 ——
原来它们全在禁提里,正文只写了依据名、没写结果。触发点名了具体对象的巡检不出这一节。
排除内存泄漏依据与告警核实依据条目的对象(v1.7.8):和关键健康数字的对象一样不进禁提(原来内存上下文名
HashBatchContext 被禁提,正文只能写「该内存上下文」);动态内存使用率有前后两次读数时,写作要求让正文按记录先后写变化。
复发风险(v1.7.0):提交的根因(潜在或确证)是「换计划 + 所读表统计滞后 / 估算严重偏差」(按台账里的换计划实测认)或统计失真
候选(按 candidate_id)时,写作要求固定带一句「统计、参数和数据分布不变时，下次执行仍可能选到同类计划」并要求写进正文 ——
这句原来只在预填块的 missing 里,模型自己写判断时素材里就没有,正文漏了「会再犯」;照抄预填(missing 已带)时不重复。
换计划根因的应用与统计滞后(v1.7.0):根因是换计划的语句时,台账里有它的应用 / 账号(拐点定位按语句号取的执行用户、所问时段
活跃会话点名的应用)就要求正文写出,照实测原意写(执行用户是这条语句的,活跃会话的应用是同时段的);所读表统计滞后时要求原样
写出「<表> 统计信息已滞后」,只有估算偏差时写「疑似统计信息滞后」—— 模型自己改写标题时会丢掉应用和「滞后」二字。
备份策略是谁改的(v1.7.0):告警口径对不上、程序把主机 CPU 归因到备份、归因记录带「备份策略最近一次修改」时,要求正文照抄
操作时间、操作人与操作名,处置写成先向操作人核实、再改回原窗口或限速,今天这次备份自行结束、不必中途取消。
回答反复漏写的要点(v1.7.0):换计划根因要写执行次数没变、相同条件下有复发风险(执行历史逐日次数);体检读数单独陈述,
不自己和根因关联;备份失败的原因指向归档时处置顺序固定(先恢复归档、再补全量备份、再复核可恢复时间段);单次变慢而调用
次数没变时写明。这几行的值都从台账取。
"""
from __future__ import annotations

import pathlib
import re
from typing import Any, List, Mapping, Optional, Sequence

from .inspect_gate import cited_ids

MAX_PLATFORM_LINES = 6
MAX_UNCHECKED_NAMED = 8
NO_READER_LINE = ("巡检正文不附追问提议（本条优先于通用写作规范），不写「请提供」「请确认后告诉我」「需要我……吗」这类对读者的话；"
                  "要现场人工核实的事，集中写进末尾「待人工确认」一段，条目见下方巡检状态。")
DRILL_LINE = "有需要处理的问题，就钻到根因并给出处置（动作 + 对象 + 命令），不只罗列现象。"
OPENING_LINE = ("开头两句：第一句交代本次依据、实例和库（如「本次依据……，对实例 %s（库 %s）查看了……」），"
                "第二句直接给巡检状态里的级别（P0 / P1 / P2；没有需要处理的问题就直接说没有）和结论，再展开。"
                "正文每段不超过约 400 字，超过的按现象、原因、处置拆开。")
SPARSE_LINE = ("触发内容很少：第一句的「本次依据」写明这次依据了什么（例行全量体检、近 24 小时平台告警、"
               "平台最近一次巡检），第二句再给级别和结论。")
ALERT_LINE = ("本次由告警触发：第一句交代依据的告警、实例和库，第二句给级别并回答告警本身——核实结论是「%s」，"
              "用库内实测和平台实测的值各一个说清告警是否属实%s，再写原因与处置。")
ONSET_LINE = "起点是推断的：写「%s」这样的说法并带上依据，不写成确定的发生时刻。"
SPLIT_ONSET = "起点对不上"            # common/inspect/onset.py 库内与平台拐点不一致时的依据
SPLIT_ONSET_LINE = "库内和平台的起点对不上：两个时刻都写上，并说明先出现变化的那一侧更可能是起因。"
PLATFORM_LINE = "引用管控接口的数字照抄原值，并注明出自哪个平台接口（如「TPOPS 告警结果列表（api.tpops.alarm.records）」）。"
UNCHECKED_LINE = "正文写一段「查不了的部分」，逐项写明：%s。"
PAIRS_LINE = "数据解读补充里对混淆对的表态（是哪一边、另一边为什么排除）照写进正文。"
VERDICT_TEXT = {"confirmed": "属实", "recovered": "曾经发生、此刻已恢复", "not_reproduced": "本次没有复现",
                "metric_mismatch": "告警指标与实测口径对不上"}


# 告警核实依据的出处(v1.7.8):库内脚本与插件算出来的对齐结果写给读者看的名字,不写脚本名
# (与 common/inspect/alert_probe.py 的探针脚本一一对应,单测核对;没登记的写「库内实测」)
SOURCE_NAMES = {
    "env.os_runtime": "主机运行信息", "health.live_counters": "库内实时计数", "memanalyze.instance": "库内内存明细",
    "health.conn_states": "库内会话状态", "health.overview": "库内概览", "health.replication": "库内复制状态",
    "lockwait.chain": "库内锁等待链", "diag.stmt_hist_series": "库内语句执行历史",
    "inspect.external_load": "库外负载对齐",
}
LOCAL_SOURCE = "库内实测"


def _api_label(source: str) -> str:
    """平台接口的出处:「中文名（接口名）」;没有中文名的只写一次接口名,不写成「接口名（接口名）」。"""
    api = source.split(":", 1)[1] if source.startswith("api:") else source
    if api in SOURCE_NAMES:
        return SOURCE_NAMES[api]
    try:
        from ..mgmt.apis import source as human
    except ImportError:
        return api
    name = human(api)
    return api if not name or name == api else "%s（%s）" % (name, api)


ALERT_HEAD = "### 告警核实依据（库内与平台实测：开头回答告警是否属实时，数字照抄并注明来源）"
ASKED_HEAD = "### 触发原文点名的指标（实测：正文先回答这几项当时是多少，数字照抄并注明来源，再说原因）"
HEALTH_HEAD = "### 关键健康数字（健康检查实测，正文照写并带编号）"
LEAK_HEAD = "### 排除内存泄漏的依据（内存落在仍在执行的语句 / 会话上，语句结束随之释放：是这条语句在用，不是泄漏）"
LEAK_LINE = "结论涉及内存：正文要明确写出「不是内存泄漏」，并用「排除内存泄漏的依据」里的实测说明依据（带编号）。"
USAGE_LINE = ("动态内存使用率有前后两次读数：先 [%s] %s，后 [%s] %s（按记录先后；没有取数时刻的那次不写成某个时刻的读数）："
              "正文按先后写出这个变化（如「从 %s 到 %s」）。")
PLATFORM_CHECK_TITLE = "平台核实结果"
PLATFORM_CHECK_HEAD = "### 库外实测（管控接口，%s：交代本次依据时把结果一并写出，数字照抄并注明接口）" % PLATFORM_CHECK_TITLE
PLATFORM_CHECK_LINE = "「本次依据」里提到的平台告警、平台巡检与存储，按「%s」一节写出结果（带编号），不只列依据的名字。" \
    % PLATFORM_CHECK_TITLE
# 平台核实结果一节收的接口(登记名;以「.」结尾的按前缀认)
PLATFORM_CHECK_APIS = ("api.tpops.alarm.records", "api.tpops.alarm.counts", "api.gaussdb.instance.volume_usage",
                       "api.gaussdb.inspection.")
RECUR_LINE = "根因是语句换了执行计划、所读表统计滞后或估算严重偏差：正文要写明复发风险「%s」。"
PLAN_ROOT_LINE = "根因是语句 %s 换了执行计划：正文要%s。"
APP_PART = "写明它涉及的应用 / 账号，照实测原意写（%s）"
LAG_PART = "原样写出「%s 统计信息已滞后」"
SUSPECT_PART = "写出「%s 疑似统计信息滞后」（统计新鲜度没有实测，只有估算偏差）"
COUNT_PART = "写明执行次数没变（[%s] 执行历史：此前 %d 天每天 %s 那一小时每天 %s 次，时段内 %d 次）"
TOMORROW_PART = "写明所查历史中每天 %s 那一小时都有执行（[%s] 执行历史），若统计及负载条件不变且任务再次执行，下次同一时段有复发风险，用同批量执行的计划与单次耗时复核"
# 口径与证据门「待解释的现象」一节一致(asked.symptom_lines):检查时刻在问题发作、回落之后的读数只代表此刻
HEALTH_LINE = ("体检读数是检查那一刻的状态：检查在问题发作、回落之后的，只代表此刻，不能当成发作期的读数；单独陈述、照抄原值，"
               "它们与根因的关联只有素材里标明已证实时才写，不要把体检读数（等锁数、慢 SQL 排名、LWLock、活跃会话等）"
               "写成与根因一致、吻合或同一原因。")
BACKUP_LINE = "告警口径对不上、归因到备份：正文要写明备份策略是谁、什么时候改的，照抄实测「%s」（[%s]）；%s。"
BACKUP_FIX = ("处置写成：先向 %s 核实为何把备份窗口改到现在的 %s，再改回原窗口（%s）或开启备份限速，由人工在管控平台操作，"
              "数据库侧不需要动作；今天这次备份会自行结束%s，不必中途取消")
OLD_WINDOW = "改策略前最后一次自动备份 %s 开始，[%s]"
NO_OLD_WINDOW = "原窗口台账里取不到，照实说明"
LAST_RUN = "（改策略后同窗口上一次用时 %d 分钟，[%s]）"
ARCHIVE_LINE = ("备份失败的原因指向归档（%s），归档也有异常（%s）：归档失败是因、备份失败是果，处置按这个顺序写、都由人工执行："
                "先恢复归档（清理或扩容归档目标空间，让归档追平）→ 再补做一次全量备份（必做）→ 复核可恢复时间段连续、缺口闭合。")
CALLS_LINE = "根因是语句 %s 单次变慢：正文要写明调用次数没变（[%s] 调用 %s / %s 次），是单次变慢、不是调用变多。"
CALLS_SLACK = 0.05
# 拐点实测(common/inspect/onset._describe)末尾的「时段末（HH:MM）读数」:冲高和此刻对照
NOW_LINE = "冲高要和此刻对照：正文写出此刻（时段末）的读数，照抄实测：%s。"
_NOW = re.compile(r"((?:节点 \S+ 的)?[^:：\s]+?)由约 .*?，时段末（(\d\d:\d\d)）(\S+)$")
# 内存挤占:「断开会话」不能写进预填处置(证据门要求结束会话单列且已取得审批),由写作要求让正文写成一句人话;
# 参数名不点名(清单外参数不作建议,见 common/guc_policy.py)
MEM_LINE = ("根因是仍在执行的语句占着大量动态内存（会话 pid=%s（[%s]））：处置写成连贯的一句话，不照搬执行人、审批、复查这类"
            "字段名——止血是确认可以中断后由应用侧取消这条查询，1 分钟内会话仍不退出，再由 DBA 断开该会话（需人工执行、走审批）；"
            "防复发写给即席查询设内存上限（资源池）、复核改写这条查询，或放到备库执行、走上线审核。")
BACKUP_LIST = "api:api.gaussdb.backup.list"
BACKUP_POLICY = "api:api.gaussdb.backup.policy"
SQL_DELTA = "triage.sql_delta"
# 归因记录摘要里的写法见 common/inspect/load_attribution._policy_tail
_POLICY_CHANGE = re.compile(r"备份策略最近一次修改：(.+?)（平台操作日志）")
_OPERATOR = re.compile(r"操作人 (\S+?) 执行")
_WINDOW = re.compile(r"全量备份窗口为 (\S+?)（")
_ARCHIVE_FINDING = re.compile(r"ARCHIVE_LAG|归档状态（abnormal）|归档失败")
# 语句增量实测的写法见 common/triage/pack.py(triage.sql_delta)
_CALLS = re.compile(r"调用 (\d+) / (\d+) 次，单次 ([\d.]+) ms / ([\d.]+) ms")


def alert_items(ledger: Any) -> List[Any]:
    """告警核实记进台账的读数(库内活跃会话、平台告警记录、平台监控曲线……):alertcheck 在 values 里打了标记。"""
    from ..inspect.alertcheck import FACT_ROLE
    return _role_items(ledger, FACT_ROLE)


def asked_items(ledger: Any) -> List[Any]:
    """触发原文点名的指标在所问时段的读数(编排按原文取的,values 带 role=asked_check)。"""
    from ..inspect.asked import ROLE
    return _role_items(ledger, ROLE)


def _role_items(ledger: Any, role: str) -> List[Any]:
    if not getattr(ledger, "is_inspect", False):
        return []
    return [it for it in ledger.items if it.kind == "measured" and it.confirmed and isinstance(it.value, Mapping)
            and it.value.get("role") == role]


def health_items(ledger: Any) -> List[Any]:
    """关键健康数字的条目(按连接、最长事务、命中率、主备延迟、空间的固定顺序);不是巡检台账或没有体检为空。"""
    if not getattr(ledger, "is_inspect", False):
        return []
    from ..inspect.health_round import key_items
    return key_items(ledger)


def _health_objects(ledger: Any) -> set:
    return _objects_of(health_items(ledger))


def _objects_of(items: Sequence[Any]) -> set:
    return {str(o).strip() for it in items for o in (it.objects or ()) if str(o).strip()}


def _platform_api(item: Any) -> bool:
    api = str(getattr(item, "source", "") or "").partition("api:")[2]
    return bool(api) and any(api == name or (name.endswith(".") and api.startswith(name)) for name in PLATFORM_CHECK_APIS)


def platform_check_items(ledger: Any) -> List[Any]:
    """平台核实结果的条目(台账顺序):上下文不足、正文要写「本次依据」的巡检才有;告警核实已列的不重复。"""
    if not getattr(ledger, "is_inspect", False) or not ledger.inspect.get("sparse"):
        return []
    shown = {it.id for it in alert_items(ledger)}
    return [it for it in ledger.items if it.kind == "measured" and it.confirmed and _platform_api(it)
            and it.id not in shown]


def _names_shown(line: str, objects: set) -> bool:
    """禁提行列的是对象名(一个或几个用「、」连起来),且都是关键健康数字条目的对象。"""
    body = line[2:] if line.startswith("- ") else line
    parts = [p.strip() for p in body.split("、") if p.strip()]
    return bool(objects) and bool(parts) and all(p in objects for p in parts)


def leak_items(ledger: Any, judgment: Any = None) -> List[Any]:
    """排除内存泄漏的依据条目;不是巡检台账、没给结论、结论不涉及内存或没有这类实测为空。
    移出禁提的范围与素材里列出的一致(renderer 把过门后的结论传给 keep_excluded):结论与内存无关时这些读数不列、
    照旧禁提,不会「既不列、也不禁」。"""
    if not getattr(ledger, "is_inspect", False) or judgment is None:
        return []
    from ..inspect import leak_basis
    return leak_basis.basis(ledger.items, cited_ids(judgment), judgment)


def keep_excluded(ledger: Any, excluded: Sequence[str], judgment: Any = None) -> List[str]:
    """「正文禁提」里去掉告警核实的依据、关键健康数字、排除内存泄漏的依据与平台核实结果(它们是正文要写的数),
    以及前三类条目的对象名。judgment 是过门后的结论:排除内存泄漏的依据只在结论涉及内存时才算(与素材里列出的一致)。"""
    alerts = alert_items(ledger) + asked_items(ledger)
    health, leak = health_items(ledger), leak_items(ledger, judgment)
    banned = {"- " + it.summary for it in alerts + health + leak + platform_check_items(ledger)}
    objects = _objects_of(alerts + health + leak)
    return [line for line in excluded if line not in banned and not _names_shown(line, objects)]


SQL_SOURCE = LOCAL_SOURCE        # 没登记中文名的库内脚本(出处名见 SOURCE_NAMES)


def _source_label(source: str) -> str:
    if source.startswith("api:"):
        return _api_label(source)
    return SOURCE_NAMES.get(source.split(":", 1)[-1], LOCAL_SOURCE)


def fact_lines(ledger: Any, judgment: Any) -> List[str]:
    """告警核实的依据(不论有没有引用)、关键健康数字(有体检时)与本次结论引用到的库外实测:带出处,写作时照抄。
    都没有就不出(禁提无关项)。"""
    alerts = alert_items(ledger)
    lines = ["", ALERT_HEAD] + ["- [%s] %s：%s" % (it.id, _source_label(it.source), it.summary) for it in alerts] \
        if alerts else []
    asked = asked_items(ledger)
    if asked:
        lines += ["", ASKED_HEAD] + ["- [%s] %s：%s" % (it.id, _source_label(it.source), it.summary) for it in asked]
    alerts = alerts + asked
    health = [it for it in health_items(ledger) if it.id not in {a.id for a in alerts}]
    if health:
        from ..inspect.health_round import KEY_DIMS
        labels = dict(KEY_DIMS)
        lines += ["", HEALTH_HEAD] + ["- [%s] %s：%s" % (it.id, labels.get(it.category, it.category), it.summary)
                                     for it in health]
    leak = [it for it in leak_items(ledger, judgment) if it.id not in {a.id for a in alerts}]
    if leak:
        lines += ["", LEAK_HEAD] + ["- [%s] %s" % (it.id, it.summary) for it in leak]
    platform = platform_check_items(ledger)
    if platform:
        lines += ["", PLATFORM_CHECK_HEAD] + ["- [%s] %s：%s" % (it.id, _api_label(it.source), it.summary)
                                              for it in platform]
    by_id = ledger.by_id()
    shown = {it.id for it in alerts} | {it.id for it in health} | {it.id for it in leak} | {it.id for it in platform}
    rows = [by_id[e] for e in cited_ids(judgment) if e in by_id and by_id[e].source.startswith("api:") and e not in shown]
    if rows:
        lines += ["", "### 库外实测（管控接口，数字照抄并注明接口）"]
        lines += ["- [%s] %s：%s" % (it.id, _api_label(it.source), it.summary) for it in rows[:MAX_PLATFORM_LINES]]
    return lines


def _unchecked(ledger: Any) -> Sequence[str]:
    """优先读工作目录里的 state.json(充分性检查可能新增了没查成的接口),读不到用台账标记里的。
    收尾后 state.json 的未核实项里还有上一次结论推理上还差的证据(reasoning_gaps):那不是查不了的部分,剔掉
    (v1.7.7 C:收尾后再 render,不能把潜在根因的 missing 写进「查不了的部分」)。"""
    work = str(ledger.inspect.get("work") or "")
    if work:
        try:
            from ..inspect import call_gaps, workdir
            state = workdir.load_state(pathlib.Path(work))
            if state.get("unchecked") is not None:
                reasoning = set(state.get(call_gaps.REASONING_KEY) or ())
                return tuple(u for u in state.get("unchecked") or () if u not in reasoning)
        except (OSError, ValueError):
            pass
    return tuple(ledger.inspect.get("unchecked") or ())


def _bare(name: Any) -> str:
    return str(name).split(".")[-1].lower()


def _stale_reads(shift: Any, items: Sequence[Any]) -> List[Any]:
    """这条换计划实测所读表里统计滞后的那几条实测(表名按不带模式名比,拐点定位的不一定带模式名)。"""
    from ..triage import window_sql
    tables = {_bare(t) for t in tuple(shift.objects)[1:]}
    return [it for it in items if window_sql.is_stale(it) and _bare(it.objects[0]) in tables]


def _linked_shift(root: Any, ledger: Any) -> Optional[Any]:
    """根因对应的换计划实测:引了它、主对象就是那条语句或它所读的表,或引了它所读表的滞后统计;没有为 None。"""
    from ..triage import window_sql
    ids = {*root.evidence_ids, *root.confirm_check.all_ids()}
    obj = str(root.primary_object or "")
    return next((shift for shift in window_sql.shift_items(ledger.items)
                 if shift.id in ids or obj == str(shift.objects[0])
                 or (obj and _bare(obj) in {_bare(t) for t in tuple(shift.objects)[1:]})
                 or any(s.id in ids for s in _stale_reads(shift, ledger.items))), None)


def _plan_stats_root(root: Any, ledger: Any) -> bool:
    """根因对应「换计划 + 所读表统计滞后 / 估算严重偏差」或统计失真候选。"""
    from ..triage import stats_skew, window_sql
    item = ledger.by_id().get(root.candidate_id) if root.candidate_id else None
    if item is not None and item.source == stats_skew.SOURCE:
        return True
    shift = _linked_shift(root, ledger)
    return shift is not None and bool(_stale_reads(shift, ledger.items) or window_sql.misestimate_of(shift))


def recur_line(ledger: Any, judgment: Any) -> str:
    """复发风险那条写作要求;不是这类根因、或根因的 missing 已照抄了这句(预填块)时为空串。"""
    if getattr(judgment, "status", "") not in ("potential", "confirmed"):
        return ""
    from ..triage import potential
    roots = [rc for rc in judgment.root_causes if _plan_stats_root(rc, ledger)]
    if not roots or all(potential.RECUR in (rc.missing or "") for rc in roots):
        return ""
    return RECUR_LINE % potential.RECUR


def _who(items: Sequence[Any], sid: str) -> List[str]:
    """这条语句涉及的应用 / 账号的实测原意:按语句号取的执行用户;所问时段活跃会话点名的应用(同时段的,不是按语句的)。"""
    from ..triage import window_sql, winprobe
    user = window_sql.user_of(items, sid)
    out = ["语句 %s 的执行用户 %s（[%s]）" % (sid, window_sql.user_name(user), user.id)] if user is not None else []
    active = next((it for it in items if it.source == winprobe.TASK_ACTIVE and it.kind == "measured" and it.confirmed
                   and it.objects and not str(it.objects[0]).startswith("（")), None)   # 「（无应用名）」不算
    return out + (["所问时段活跃会话主要是 %s（[%s]）" % (active.objects[0], active.id)] if active is not None else [])


def plan_root_line(ledger: Any, judgment: Any) -> str:
    """换计划根因要写出的应用 / 账号与统计滞后说法;不是这类根因、或两样都没有实测时为空串。"""
    if getattr(judgment, "status", "") not in ("potential", "confirmed"):
        return ""
    from ..triage import window_sql
    shift = next((s for s in (_linked_shift(rc, ledger) for rc in judgment.root_causes) if s is not None), None)
    if shift is None:
        return ""
    sid, stale, mis = str(shift.objects[0]), _stale_reads(shift, ledger.items), window_sql.misestimate_of(shift)
    who, daily = _who(ledger.items, sid), window_sql.daily_of(shift)
    parts = ([APP_PART % "；".join(who)] if who else []) + (
        [LAG_PART % stale[0].objects[0]] if stale else [SUSPECT_PART % mis[0]] if mis else [])
    if daily and daily[0]:
        parts.append(COUNT_PART % (shift.id, daily[1], daily[2], daily[3], daily[4]))
    if daily and (stale or mis):
        parts.append(TOMORROW_PART % (daily[2], shift.id))
    return PLAN_ROOT_LINE % (sid, "，并".join(parts)) if parts else ""


def backup_change_line(ledger: Any) -> str:
    """告警口径对不上、归因到备份、归因记录带备份策略的修改记录时,要正文照抄的那一行;否则空串。"""
    from ..inspect import load_attribution
    if str(ledger.inspect.get("alert_verdict") or "") != load_attribution.MISMATCH:
        return ""
    for it in ledger.items:
        event = it.value.get("event") if it.source == load_attribution.SOURCE and isinstance(it.value, Mapping) else None
        found = _POLICY_CHANGE.search(it.summary or "") if isinstance(event, Mapping) and event.get("kind") == "backup" \
            else None
        if found:
            return BACKUP_LINE % (found.group(1), it.id, _backup_fix(ledger, it, found.group(1)))
    return ""


def _rows(ledger: Any, source: str) -> List[Any]:
    """管控接口条目值里的行(带条目本身),按台账顺序。"""
    return [(it, row) for it in ledger.items if it.source == source and isinstance(it.value, Mapping)
            for row in (it.value.get("rows") or ()) if isinstance(row, Mapping)]


def _backup_fix(ledger: Any, attribution: Any, change: str) -> str:
    """处置写法:操作人、现窗口、原窗口(改策略前最后一次自动备份的开始时刻)、今天这次的预计(改策略后上一次的用时)。"""
    who = _OPERATOR.search(change)
    window = next((str(r.get("backup_window")) for _, r in _rows(ledger, BACKUP_POLICY) if r.get("backup_window")), "")
    window = window or (_WINDOW.search(attribution.summary or "") or [None, "（台账里的现窗口）"])[1]
    at, backups = change[:19], _rows(ledger, BACKUP_LIST)
    old = max(((str(r.get("begin_time")), it.id) for it, r in backups
               if str(r.get("type")) == "auto" and str(r.get("begin_time") or "") < at), default=None)
    done = max(((str(r.get("begin_time")), r.get("duration_s"), it.id) for it, r in backups
                if str(r.get("status")) == "COMPLETED" and str(r.get("begin_time") or "") > at
                and isinstance(r.get("duration_s"), (int, float))), default=None)
    return BACKUP_FIX % (who.group(1) if who else "操作人", window, OLD_WINDOW % old if old else NO_OLD_WINDOW,
                         LAST_RUN % (round(done[1] / 60), done[2]) if done else "")


def archive_order_line(ledger: Any) -> str:
    """备份失败的原因指向归档、台账里又有归档异常的发现时,固定处置顺序;否则空串。"""
    failed = next(((it, r) for it, r in _rows(ledger, BACKUP_LIST)
                   if str(r.get("status")) == "FAILED" and "归档" in str(r.get("detail_message") or "")), None)
    finding = next((it for it in ledger.items if it.source != BACKUP_LIST and _ARCHIVE_FINDING.search(it.summary or "")),
                   None)
    if failed is None or finding is None:
        return ""
    return ARCHIVE_LINE % ("[%s] %s" % (failed[0].id, failed[1].get("detail_message")), "[%s]" % finding.id)


def calls_line(ledger: Any, judgment: Any) -> str:
    """根因引了语句增量实测、单次变慢(window_sql.RATIO 倍以上)而调用次数没变时,要正文写明;否则空串。"""
    if getattr(judgment, "status", "") not in ("potential", "confirmed"):
        return ""
    from ..triage import window_sql
    ids = {e for rc in judgment.root_causes for e in (*rc.evidence_ids, *rc.confirm_check.all_ids())}
    objects = {str(rc.primary_object) for rc in judgment.root_causes if rc.primary_object}
    for it in ledger.items:
        cited = it.objects and (it.id in ids or str(it.objects[0]) in objects)
        m = _CALLS.search(it.summary or "") if it.source == SQL_DELTA and cited else None
        if not m:
            continue
        cur, base, cur_ms, base_ms = int(m[1]), int(m[2]), float(m[3]), float(m[4])
        if base > 0 and abs(cur - base) <= CALLS_SLACK * base and base_ms > 0 and cur_ms >= window_sql.RATIO * base_ms:
            return CALLS_LINE % (it.objects[0], it.id, m[1], m[2])
    return ""


def memory_hog_line(ledger: Any, judgment: Any) -> str:
    """根因引了「仍在执行的语句占着大量动态内存」的实测(或以它为候选)时,处置写法那一行;否则空串。"""
    if getattr(judgment, "status", "") not in ("potential", "confirmed"):
        return ""
    from ..triage import running_mem
    ids = {e for rc in judgment.root_causes for e in (rc.candidate_id, *rc.evidence_ids, *rc.confirm_check.all_ids()) if e}
    hog = next((it for it in ledger.items if it.id in ids and it.source == running_mem.SOURCE
                and it.metric == running_mem.METRIC and it.objects), None)
    return MEM_LINE % (hog.objects[0], hog.id) if hog is not None else ""


def now_line(ledger: Any) -> str:
    """定出了拐点(台账标记 onset 是「约从…」)、拐点实测带时段末读数时,要正文写出此刻读数;否则空串。"""
    if not str(ledger.inspect.get("onset") or "").startswith(("约从", "库内约从")):
        return ""
    found = [(it.id, m) for it in ledger.items if "拐点" in str(it.summary or "")[:8]
             for m in [_NOW.search(str(it.summary or ""))] if m]
    parts = ["[%s] %s时段末（%s）%s" % (eid, m.group(1), m.group(2), m.group(3)) for eid, m in found]
    return NOW_LINE % "；".join(parts) if parts else ""


def _has_health(ledger: Any) -> bool:
    return bool(health_items(ledger)) or any(
        str(it.source).startswith(("record:gaussdb-health", "sql:health.")) for it in ledger.items)


_FOCUS = (
    (r"锁等待|阻塞链|gaussdb-lockwait",
     "逐级列出根会话、已查到的账号、排队 DDL、后续各类业务及去重等待人数。缺边不连线。区别排队申请与已持有锁，说明排队为何波及后来的请求。"
     "取消排队操作前确认业务影响，终止会话前核实回滚代价。"),
    (r"Replication / Standby|同步备|同步提交|standby_status",
     "先写故障主机与首次告警时刻，按节点区分主库业务吞吐、备库回放和同步提交等待。缺同步配置不得确认同步阻塞。列出常态吞吐、告警阈值、故障值和当前值，分清主库和各备库证据，"
     "核实替代副本资格和恢复后的同步确认。若同步备不可用，优先恢复故障副本，保留在途交易并核对提交结果。"
     "如讨论降级，须说明 RPO、数据丢失风险和审批条件。"),
    (r"L[23] (?:内存上下文|会话)|running_mem|动态内存|排序落盘|work_mem",
     "注明应用与会话、内存上下文原名、查询启动和各次采样时刻。模板修改、任务成功、业务会话生效分开写。保留原单位，MiB 除以 1024 才是 GiB。独立快照才能说明增长，"
     "同一时钟下用采样时间减已运行时长推算启动，量化单会话占实例的比例。较晚启动的语句不能解释此前峰值。区分窗口均值、变更前后各时段、估算与实测落盘。"),
    (r"执行计划变化|换计划|统计信息滞后|计划变更|计划变化|估算行数|plan_shift",
     "按装载提交、统计采集、计划变化、冲高起止和持续时长核对。点明应用、执行账号、分片并发与单次耗时，区分现场估算和历史实际计划，"
     "说明采集触发条件、复发前提和下一批的验证读数，没取到计划时保留未知。核对装载和上次统计时间，若确已滞后，由 DBA 经审批后人工执行 ANALYZE 收集统计信息，复测相同绑定的计划和耗时。"),
)


def focus_lines(ledger: Any, visible: Optional[set] = None) -> List[str]:
    """仅引用正文材料中已允许的实测。按可比时刻标出核对依据，缺时刻的排在后面。"""
    if not getattr(ledger, "is_inspect", False):
        return []
    samples = [it for it in ledger.items if it.confirmed and it.kind == "measured"
               and re.fullmatch(r"E[0-9]+", it.id) and (visible is None or it.id in visible)]
    out = []
    for pattern, hint in _FOCUS:
        hits = [it for it in samples if re.search(pattern, f"{it.source} {it.category} {it.metric} {it.summary}", re.I)]
        if hits:
            ordered = sorted(hits, key=lambda it: (not it.ts, it.ts))
            shown = ordered if len(ordered) <= 3 else [ordered[0], ordered[1], ordered[-1]]
            out.append("- 对照" + "、".join("[" + it.id + "]" for it in shown) + "。" + hint)
    return out


def _usage_text(item: Any) -> str:
    value = getattr(item, "value", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "%s%%" % value
    return str(value or "").strip()


def _usage_line(leak: Sequence[Any]) -> List[str]:
    """排除内存泄漏的依据里动态内存使用率有前后两次读数时的写作要求(按记录先后)。"""
    from ..inspect.leak_basis import is_usage
    usage = [it for it in leak if is_usage(it)]
    if len(usage) < 2 or not all(_usage_text(it) for it in usage):
        return []
    first, last = usage[0], usage[-1]
    a, b = _usage_text(first), _usage_text(last)
    return [USAGE_LINE % (first.id, a, last.id, b, a, b)]


def opening_line(mark: Mapping[str, Any]) -> str:
    """开头两句的写作要求:实例与库取自巡检台账,没有时写成 X / Y。"""
    return OPENING_LINE % (str(mark.get("instance") or "").strip() or "X", str(mark.get("db") or "").strip() or "Y")


def instructions(ledger: Any, judgment: Any) -> List[str]:
    mark = ledger.inspect
    out = [NO_READER_LINE, opening_line(mark)]
    if getattr(ledger, "is_inspect", False):
        from ..inspect.fact_sequence import history_hint
        for shift in history_hint(ledger):
            out.append("逐项交代执行历史里的估算偏差、条件性复发风险与复核动作。" + shift.text + shift.next_step)
    if getattr(judgment, "status", "") in ("healthy", "issues_found", "inconclusive"):
        out.append(DRILL_LINE)
    if mark.get("sparse"):
        out.append(SPARSE_LINE)
    verdict = str(mark.get("alert_verdict") or "n/a")
    if verdict in VERDICT_TEXT:
        basis = str(mark.get("alert_basis") or "")
        out.append(ALERT_LINE % (VERDICT_TEXT[verdict], "（%s）" % basis if basis else ""))
    onset = str(mark.get("onset") or "")
    if onset.startswith(("约从", "库内约从")):
        out.append(ONSET_LINE % onset)
    if SPLIT_ONSET in onset:
        out.append(SPLIT_ONSET_LINE)
    out.append(PLATFORM_LINE)
    names = [str(u) for u in _unchecked(ledger) if str(u).strip()]
    if names:
        shown = "、".join(names[:MAX_UNCHECKED_NAMED]) + ("等 %d 项" % len(names) if len(names) > MAX_UNCHECKED_NAMED
                                                         else "")
        out.append(UNCHECKED_LINE % shown)
    if getattr(judgment, "data_interpretation", ""):
        out.append(PAIRS_LINE)
    leak = leak_items(ledger, judgment)
    if leak:
        out.append(LEAK_LINE)
        out += _usage_line(leak)
    if platform_check_items(ledger):
        out.append(PLATFORM_CHECK_LINE)
    extra = (HEALTH_LINE if _has_health(ledger) else "", now_line(ledger), plan_root_line(ledger, judgment),
             recur_line(ledger, judgment),
             calls_line(ledger, judgment), memory_hog_line(ledger, judgment), backup_change_line(ledger),
             archive_order_line(ledger))
    return out + [line for line in extra if line]
