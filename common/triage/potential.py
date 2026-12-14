"""首诊判缺证、但台账里有带对象的实测异常时,给潜在根因骨架(status=potential),不再一律给「还不能确定」。
所问时段里换了计划又单次变慢的语句(window_sql,v1.7.0)也是一个落点,所读表的统计实测作支撑,missing 写明还要核实计划为什么变。

只认首诊自己实测出的异常(winprobe.ANOMALY_METRICS,例如所问时段活跃会话激增,带头号应用);同一段时间里
没有对象的实测(快照对回滚激增、动态内存峰值顶到上限)作为支撑一并引用。确证不了的条件写进 missing。

v1.6.2:首诊停止原因原先一律写「本次采样不足以将报告的现象与数据库对象建立因果联系」,和下方 potential 模板对不上,
模型照停止原因写成「查不出」。现在有落点时停止原因写明只能给潜在根因、缺口看模板 missing(gap_reason);引用的实测排在
摘要证据最前(cited),摘要按引用条数加预算(summary.stdout_budget),裁剪时不先丢。支撑里有「动态内存峰值顶到上限」(峰值没有时间)时,missing 写明缺的是
那几分钟的动态内存走势、各会话内存和按应用的连接数走势(白名单只有此刻的值和启动以来的峰值,没有这几样的历史)。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

from . import window_sql, winprobe

MAX_ROOTS = 3
# 所问时段里换了计划又单次变慢的语句(window_sql,v1.7.0):候选要等取计划那一步按既有规则给,先按潜在根因预填
PLAN_SHIFT_TITLE = "语句 %s 在所问时段换了执行计划、单次耗时变长"
PLAN_SHIFT_MISSING = ("计划为什么变还没核实：照抄执行上方 plan-branch 取这条语句此刻的计划，"
                      "再核对它读的表的统计收集时刻与行数、相关参数和索引有没有变")
# 所读表最近一次收集统计早于换计划、统计行数少于实时行数(window_sql.is_stale,都是实测):标题明说统计信息已滞后、
# 写出这两点,挂收集统计信息。标题里的数字须出自所引实测(证据门按「潜在根因的标题是假设,数字与对象仍须出自所引实测」核对):
# 照抄统计实测里的原数,不写两数相减的差额(台账里没有这个数,证据门会整句删掉标题)
STALE_TITLE = "；它读的 %s 统计信息已滞后：最近一次收集早于它换计划，统计行数（reltuples）%d 少于实时行数（n_live_tup）%d"
# 不处理会不会再犯:只说实测推得出的(统计不变,下次执行的估算不变),写进 missing(写作素材里「还差」那一段会进正文)
RECUR = "不重新收集统计的话，它下次执行仍会按同样的估算选计划"
STALE_MISSING = ("计划是不是按过期统计估的行数选的还没核实：对照这条语句此刻的估算计划（plan-branch）里 %s 的估算行数与实际行数；"
                 + RECUR)
# 处置的正文、理由、验证都只用证据门认得的写法(做法 + 对象;理由照抄统计实测的原句;验证是复查实测里的读数),
# 否则写作素材会把它们当未证实的表述删掉
# 取不到所读表的统计(如不给库名、按 postgres 登录)时:执行历史里新计划的估算偏差(实测,window_sql.misestimate)。
# 统计新鲜度没有实测,标题只说「疑似」(潜在根因的标题本就是待确证的假设);处置理由照抄估算偏差原句,不带「疑似」
MISEST_TITLE = window_sql.MISEST_CLAUSE + "，疑似统计信息滞后"
MISEST_MISSING = ("计划是不是按过期统计估的行数选的还没核实：%s 的最近一次收集统计时刻与统计行数还没取到（要在这张表所在的业务库里取）；"
                  + RECUR)
# 拐点定位为这条语句记了执行用户(window_sql.USER_SOURCE,按语句号取的,归属是直接的)时接在标题末尾
USER_TITLE = "；它的执行用户 %s"
ANALYZE_TEXT = "由 DBA 对 %s 收集统计信息（ANALYZE %s）。"
# 根治:同一张表以后有大批量数据变化时显式收集统计。下调表级 autovacuum_analyze_scale_factor 不写:证据门要求所引实测或
# 适用的知识库条目里出现这个参数(gate3.action_scope),台账里没有读它的实测,写了整条处置会被退回
ROOTFIX_TEXT = "由 DBA 在 %s 有大批量数据变化后显式收集它的统计信息（ANALYZE %s）。"
ANALYZE_VERIFY = "复查 %s 的统计行数（reltuples）与实时行数（n_live_tup）"
_TITLES = {winprobe.METRIC_ACTIVE_SURGE: "应用 %s 在所问时段活跃会话激增", window_sql.METRIC: PLAN_SHIFT_TITLE}
_SEED_METRICS = frozenset(winprobe.ANOMALY_METRICS)
_SUPPORT_METRICS = frozenset(winprobe.SUPPORT_METRICS)
_SQL_ID = re.compile(r"unique_sql_id\)?[:：]\s*(-?\d+)")
MISSING = "各会话当时的资源用量没有历史可查；需应用侧核对那几分钟的发布、重启、连接池或流量记录"
MEMORY_MISSING = ("动态内存峰值是实例启动以来的最大值、没有时间；那几分钟按应用的连接数走势、动态内存走势和各会话内存"
                  "都没有历史可查；需应用侧核对那几分钟的发布、重启、连接池配置或流量记录")
GAP = "首诊实测只能指向潜在根因：所问时段有带对象的实测异常（%s），确证不了它就是所报现象的原因，还缺的证据见下方模板的 missing"


def _measured(ev) -> bool:
    return ev.kind == "measured" and ev.confirmed


def anomalies(evidence: Sequence[Any]) -> List[Any]:
    """带对象的实测异常(可作潜在根因的落点),按台账顺序,最多 3 条。换计划的实测(首诊或拐点定位记的)排在最前。"""
    shifts = window_sql.shift_items(evidence)[:1]
    rest = [ev for ev in evidence if ev.metric in _SEED_METRICS and _measured(ev) and ev.objects]
    return [*shifts, *rest][:MAX_ROOTS]


def _support(evidence: Sequence[Any]) -> List[Any]:
    """支撑:内存峰值、回滚激增;换计划时再加所读表的统计实测、所问时段的活跃会话(它点名了涨的是哪个应用)
    与这条语句的执行用户。"""
    shifts = window_sql.shift_items(evidence)
    sid = str(shifts[0].objects[0]) if shifts else None
    return [ev for ev in evidence if _measured(ev) and (
        ev.metric in _SUPPORT_METRICS or window_sql.is_stats(ev)
        or (sid is not None and ev.source == winprobe.TASK_ACTIVE and ev.objects)
        or (sid is not None and window_sql.is_user_of(ev, sid)))]


def _shift_plans(evidence: Sequence[Any], sid: str) -> List[Any]:
    """plan-branch 为同一条语句记的计划证据(摘要里带它的 unique_sql_id)。"""
    return [ev for ev in evidence if ev.source == "sqltune.plan" and ev.metric == "observed_plan" and _measured(ev)
            and any(m == sid for m in _SQL_ID.findall(ev.summary or ""))]


def _stale(evidence: Sequence[Any]) -> Optional[Any]:
    return next((ev for ev in evidence if window_sql.is_stale(ev)), None)


def missing_for(evidence: Sequence[Any]) -> str:
    """还缺的证据:换计划的按计划类写(所读表统计早于换计划时点名那张表);支撑里有已证实的动态内存峰值顶到上限时
    按内存类写,否则用通用写法。"""
    shifts = [ev for ev in anomalies(evidence) if window_sql.is_shift(ev)]
    if shifts:
        stale, mis = _stale(evidence), window_sql.misestimate_of(shifts[0])
        if stale is not None:
            return STALE_MISSING % stale.objects[0]
        return MISEST_MISSING % mis[0] if mis else PLAN_SHIFT_MISSING
    memory = any(ev.metric == winprobe.METRIC_PEAK_NEAR for ev in _support(evidence))
    return MEMORY_MISSING if memory else MISSING


def _title(ev, evidence: Sequence[Any] = ()) -> str:
    if not window_sql.is_shift(ev):
        return _TITLES.get(ev.metric, "%s") % ev.objects[0]
    stale, mis = _stale(evidence), window_sql.misestimate_of(ev)
    rows = window_sql.stats_rows(stale) if stale is not None else (None, None)
    extra = STALE_TITLE % (stale.objects[0], rows[0], rows[1]) if None not in rows else (MISEST_TITLE % mis if mis else "")
    user = window_sql.user_of(evidence, ev.objects[0])
    return PLAN_SHIFT_TITLE % ev.objects[0] + extra + (USER_TITLE % window_sql.user_name(user) if user is not None else "")


def _analyze(evidence: Sequence[Any], seed: Any) -> List[Dict[str, Any]]:
    """换计划、所读表统计早于换计划(或取不到表统计、新计划里那张表严重少估)时:对那张表收集统计信息(止血),
    以后大批量数据变化后显式收集(根治);都是 P2,DBA 人工执行、待审批。"""
    if not window_sql.is_shift(seed):
        return []
    stale, mis = _stale(evidence), window_sql.misestimate_of(seed)
    if stale is not None:
        table = str(stale.objects[0])
        why = str(stale.summary or "").split("：", 1)[-1].split("；")[0]  # 「最近一次收集统计 …，早于它换计划的 … 那一小时」
        verify, ids = ANALYZE_VERIFY % table, [stale.id, seed.id]
    elif mis:
        # 验证一栏留空:证据门对这种情形的复查写法都不认,写了会被当未证实的预测删掉
        table, why, verify, ids = mis[0], window_sql.MISEST_CLAUSE.lstrip("；") % mis, "", [seed.id]
    else:
        return []
    base = {"root_cause_id": "RC1", "priority": "P2", "owner": "dba", "kind": "收集统计信息", "executor": "DBA",
            "approval": "需要且待审批", "manual": True, "target": table, "verify": verify, "why": why, "evidence_ids": ids}
    acts = ({**base, "text": ANALYZE_TEXT % (table, table), "role": "止血"},
            {**base, "text": ROOTFIX_TEXT % (table, table), "role": "根治"})
    return [{k: v for k, v in act.items() if v != ""} for act in acts]


def cited(evidence: Sequence[Any]) -> List[str]:
    """potential 模板会引用的证据编号(落点在前、支撑在后);没有落点时为空。"""
    seeds = anomalies(evidence)
    return [ev.id for ev in [*seeds, *_support(evidence)]] if seeds else []


def gap_reason(evidence: Sequence[Any]) -> str:
    """首诊判缺证时的停止原因:有落点就写明只能给潜在根因、缺口看模板 missing;没有落点返回空串(调用方用原写法)。
    缺口本身不写进停止原因:摘要只有 2 KB,停止原因写长了,模板引用的那几条实测会被裁掉。"""
    seeds = anomalies(evidence)
    if not seeds:
        return ""
    return GAP % "；".join(_title(ev, evidence) for ev in seeds)


def template(evidence: Sequence[Any], kb_tpl: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """有落点时返回 potential 判断骨架,否则 None(调用方照旧给 inconclusive)。"""
    seeds = anomalies(evidence)
    if not seeds:
        return None
    support = [ev.id for ev in _support(evidence)]
    missing = missing_for(evidence)
    roots = []
    for i, ev in enumerate(seeds, 1):
        plans = [p.id for p in _shift_plans(evidence, str(ev.objects[0]))] if window_sql.is_shift(ev) else []
        roots.append({
            "id": "RC%d" % i, "title": _title(ev, evidence), "primary_object": ev.objects[0], "impact": "",
            "app_view": "", "db_mechanism": "", "evidence_ids": [ev.id, *support, *plans], "missing": missing,
        })
    return {"status": "potential", "root_causes": roots, "kb_adoption": kb_tpl, "actions": _analyze(evidence, seeds[0])}
